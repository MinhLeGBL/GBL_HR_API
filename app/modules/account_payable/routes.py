"""
Account Payable HTTP routes — v3.0.0 (drafts + Calculate).

Endpoints under `/api/v1/account-payable/*`.

Reads (token):
  GET  /calc/status
  GET  /overview/customers
  GET  /overview/employees
  GET  /overview/employees/<code>/bills
  GET  /customers/<customer_sid>/statement
  GET  /bills/<bill_sid>
  GET  /bills/<bill_sid>/items              live lines, for the item picker
       ?payment_doc_sid=  (3.5.0) leave that payment's draft out of paid_elsewhere
  GET  /payments?state=unmapped|draft|calculated|remake|conflict

Draft writes (manager):
  POST   /reconcile                         save a payment's mapping
  POST   /payments/<sid>/unmatch            clear it
  POST   /payments/<sid>/tag-remake
  POST   /payments/<sid>/untag-remake
  POST   /bills/<sid>/void
  DELETE /bills/<sid>/voids/<void_id>
  PATCH  /bills/<sid>/items/<upc>/rate      (kept; read-only in the UI)

Calculate (manager):
  POST /calculate     200 | 409 {conflicts} | 409 busy | 500

The contract is in `GBL_MASTER_FRONTEND/src/features/account-payable/types.ts`.
"""
from flask import Blueprint, g, jsonify, request

from app.core.auth import token_required, manager_required
from .service import AccountPayableService

account_payable_bp = Blueprint(
    'account_payable', __name__, url_prefix='/api/v1/account-payable',
)

_service = AccountPayableService()


def _current_user_sid() -> int:
    """The authenticated user's SID (set by token_required)."""
    return getattr(g, 'user_sid', None)


def _current_user_identifier() -> str:
    """Display identifier for audit fields: email, else `sid:<n>`, else 'unknown'."""
    email = getattr(g, 'email', None)
    if email:
        return str(email)
    sid = getattr(g, 'sid', None)
    if sid is not None:
        return f'sid:{sid}'
    return 'unknown'


def _respond(result, ok: int = 200):
    """Map a ServiceResult to an HTTP status."""
    if result.get('success'):
        return jsonify(result), ok
    if result.get('not_found'):
        return jsonify(result), 404
    if result.get('conflict') or result.get('busy'):
        return jsonify(result), 409
    if result.get('server_error'):
        return jsonify(result), 500
    return jsonify(result), 400


def _read(result):
    return jsonify(result), 200 if result.get('success') else (
        404 if result.get('not_found') else 500)


# ─────────────────────────────────────────────────────────────────────
# Reads
# ─────────────────────────────────────────────────────────────────────

@account_payable_bp.route('/calc/status', methods=['GET'])
@token_required
def calc_status():
    """Last run, pending draft changes, new ledger docs, last failed run."""
    return _read(_service.get_calc_status())


@account_payable_bp.route('/overview/customers', methods=['GET'])
@token_required
def customer_overview():
    return _read(_service.get_customer_overview())


@account_payable_bp.route('/overview/employees', methods=['GET'])
@token_required
def employee_overview():
    return _read(_service.get_employee_overview())


@account_payable_bp.route('/overview/employees/<employee_code>/bills', methods=['GET'])
@token_required
def employee_bills(employee_code: str):
    return _read(_service.get_employee_bills(employee_code))


@account_payable_bp.route('/customers/<customer_sid>/statement', methods=['GET'])
@token_required
def customer_statement(customer_sid: str):
    if not customer_sid.isdigit():
        return jsonify({'success': False, 'error': 'customer_sid must be numeric'}), 400
    return _read(_service.get_customer_statement(customer_sid))


@account_payable_bp.route('/bills/<bill_sid>', methods=['GET'])
@token_required
def bill_detail(bill_sid: str):
    if not bill_sid.isdigit():
        return jsonify({'success': False, 'error': 'bill_sid must be a numeric string'}), 400
    return _read(_service.get_bill_detail(bill_sid))


@account_payable_bp.route('/bills/<bill_sid>/items', methods=['GET'])
@token_required
def bill_items(bill_sid: str):
    """A bill's lines (live Oracle) for the item picker."""
    if not bill_sid.isdigit():
        return jsonify({'success': False, 'error': 'bill_sid must be a numeric string'}), 400
    payment_doc_sid = request.args.get('payment_doc_sid') or None
    return _read(_service.get_bill_items(bill_sid, payment_doc_sid))


@account_payable_bp.route('/payments', methods=['GET'])
@token_required
def payments():
    """Assign tab. Optional ?state=unmapped|draft|calculated|remake|conflict."""
    state = request.args.get('state')
    if state and state not in AccountPayableService.ASSIGN_STATES:
        return jsonify({
            'success': False,
            'error': f"state must be one of {', '.join(AccountPayableService.ASSIGN_STATES)} (got {state!r})",
        }), 400
    result = _service.get_payments(state=state)
    return jsonify(result), 200 if result.get('success') else 500


# ─────────────────────────────────────────────────────────────────────
# Calculate
# ─────────────────────────────────────────────────────────────────────

@account_payable_bp.route('/calculate', methods=['POST'])
@manager_required
def calculate():
    """Replay every payment, return and void in date order and write a
    new snapshot. 409 with `data.conflicts` when an assignment does not
    fit (nothing is written); 409 `busy` when another run is going."""
    result = _service.calculate(run_by=_current_user_identifier())
    if result.get('success'):
        return jsonify(result), 200
    if result.get('conflict') or result.get('busy'):
        return jsonify(result), 409
    return jsonify(result), 500


# ─────────────────────────────────────────────────────────────────────
# Draft writes
# ─────────────────────────────────────────────────────────────────────

@account_payable_bp.route('/reconcile', methods=['POST'])
@manager_required
def reconcile():
    """Save a payment's mapping as a draft.

    Request: { payment_doc_sid, allocations: [{ bill_sid, amount,
               tender_category?, items? }], allow_other_customer? }
    """
    body = request.get_json(silent=True) or {}
    payment_doc_sid = body.get('payment_doc_sid')
    if not payment_doc_sid:
        return jsonify({'success': False, 'error': 'payment_doc_sid is required'}), 400
    result = _service.reconcile(
        payment_doc_sid=str(payment_doc_sid),
        allocations=body.get('allocations') or [],
        created_by_user_sid=_current_user_sid(),
        by=_current_user_identifier(),
        allow_other_customer=bool(body.get('allow_other_customer')),
    )
    return _respond(result)


@account_payable_bp.route('/payments/<payment_doc_sid>/unmatch', methods=['POST'])
@manager_required
def unmatch_payment(payment_doc_sid: str):
    return _respond(_service.unmatch(str(payment_doc_sid), by=_current_user_identifier()))


@account_payable_bp.route('/payments/<payment_doc_sid>/tag-remake', methods=['POST'])
@manager_required
def tag_payment_remake(payment_doc_sid: str):
    return _respond(_service.tag_remake(
        payment_doc_sid=str(payment_doc_sid), tagged_by=_current_user_identifier(),
    ))


@account_payable_bp.route('/payments/<payment_doc_sid>/untag-remake', methods=['POST'])
@manager_required
def untag_payment_remake(payment_doc_sid: str):
    return _respond(_service.untag_remake(
        payment_doc_sid=str(payment_doc_sid), untagged_by=_current_user_identifier(),
    ))


@account_payable_bp.route('/bills/<bill_sid>/void', methods=['POST'])
@manager_required
def void_bill_remaining(bill_sid: str):
    """Request: { amount: int, reason?: string }. Draft — applied at Calculate."""
    body = request.get_json(silent=True) or {}
    return _respond(_service.void_remaining(
        bill_sid=str(bill_sid), amount=body.get('amount'),
        reason=body.get('reason'), voided_by=_current_user_identifier(),
    ))


@account_payable_bp.route('/bills/<bill_sid>/voids/<void_id>', methods=['DELETE'])
@manager_required
def delete_bill_void(bill_sid: str, void_id: str):
    return _respond(_service.delete_void(
        bill_sid=str(bill_sid), void_id=str(void_id), by=_current_user_identifier(),
    ))


@account_payable_bp.route('/bills/<bill_sid>/items/<upc>/rate', methods=['PATCH'])
@manager_required
def set_item_custom_rate(bill_sid: str, upc: str):
    """Set or clear a per-item custom release rate (with legacy propagation)."""
    body = request.get_json(silent=True) or {}
    if 'custom_release_rate' not in body:
        return jsonify({
            'success': False,
            'error': 'custom_release_rate is required (number or null)',
        }), 400
    return _respond(_service.set_item_custom_rate(
        bill_sid=bill_sid, upc=upc, custom_release_rate=body['custom_release_rate'],
        set_by_user_sid=_current_user_sid(), by=_current_user_identifier(),
    ))
