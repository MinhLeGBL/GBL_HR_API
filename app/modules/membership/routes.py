"""
Membership API — Management > Membership (section MEMBERSHIP).

Every route is gated by the MEMBERSHIP permission section, not merely hidden in
the sidebar. The tool never writes to Retail Pro. Users approve or reject the
alerts, one email tells IT everything to change in POS, and the next sync
confirms it.
"""
from flask import Blueprint, g, jsonify, request

from app.core.auth.middleware import section_required
from .service import MembershipService

membership_bp = Blueprint('membership', __name__, url_prefix='/api/v1/membership')
membership_service = MembershipService()
SECTION = 'MEMBERSHIP'


def _user() -> str:
    return getattr(g, 'email', None) or f'user:{getattr(g, "sid", "?")}'


_ERROR_STATUS = {'NOT_FOUND': 404, 'QUEUE_CHANGED': 409, 'SEND_FAILED': 502,
                 'MAIL_NOT_READY': 409, 'NO_BACKFILL': 409, 'SYNC_FAILED': 502,
                 'EVALUATE_FAILED': 500, 'SYNC_REFUSED': 502}


def _respond(result, ok=200):
    if result.get('success'):
        return jsonify(result), ok
    return jsonify(result), _ERROR_STATUS.get(result.get('code'), 400)


def _guard(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as e:  # Oracle / DB failures
        return jsonify({'success': False, 'error': str(e)}), 500


# ---------------------------------------------------------------- status
@membership_bp.route('/status', methods=['GET'])
@section_required(SECTION)
def status():
    return _guard(lambda: _respond(membership_service.get_status()))


@membership_bp.route('/sync', methods=['POST'])
@section_required(SECTION)
def sync_now():
    """Sync tiers from Retail Pro, then re-check the policy."""
    return _guard(lambda: _respond(membership_service.run_daily(triggered_by=_user())))


@membership_bp.route('/changes', methods=['GET'])
@section_required(SECTION)
def changes():
    days = max(1, min(request.args.get('days', default=30, type=int), 366))
    return _guard(lambda: _respond(membership_service.list_changes(days)))


# ---------------------------------------------------------------- alerts
@membership_bp.route('/alerts', methods=['GET'])
@section_required(SECTION)
def alerts():
    return _guard(lambda: _respond(membership_service.list_alerts(
        request.args.get('status', 'active'), request.args.get('kind') or None)))


@membership_bp.route('/alerts/count', methods=['GET'])
@section_required(SECTION)
def alerts_count():
    return _guard(lambda: _respond(membership_service.count_alerts()))


@membership_bp.route('/alerts/<int:alert_id>', methods=['PATCH'])
@section_required(SECTION)
def update_alert(alert_id):
    data = request.get_json(silent=True) or {}
    return _guard(lambda: _respond(membership_service.update_alert(
        alert_id, data.get('status'), data.get('note'), _user())))


@membership_bp.route('/alerts/decision', methods=['POST'])
@section_required(SECTION)
def decide_alerts():
    """{ids: [...], decision: approve | reject | undo, note, tier}
    tier (reject only): RENEW (default) or the tier to move to instead."""
    data = request.get_json(silent=True) or {}
    ids = data.get('ids')
    if not isinstance(ids, list) or not all(isinstance(i, (int, str)) and str(i).isdigit() for i in ids):
        return jsonify({'success': False, 'error': 'ids must be a list of alert ids'}), 400
    return _guard(lambda: _respond(membership_service.decide(
        ids, data.get('decision'), data.get('note'), _user(), tier=data.get('tier'))))


# ---------------------------------------------------------------- IT email
@membership_bp.route('/it-email', methods=['GET'])
@section_required(SECTION)
def it_email_preview():
    """What the next IT email would list, and to whom."""
    return _guard(lambda: _respond(membership_service.it_email_preview()))


@membership_bp.route('/it-email/send', methods=['POST'])
@section_required(SECTION)
def it_email_send():
    return _guard(lambda: _respond(membership_service.send_it_email(_user())))


@membership_bp.route('/it-email/history', methods=['GET'])
@section_required(SECTION)
def it_email_history():
    return _guard(lambda: _respond(membership_service.list_it_emails()))


# ---------------------------------------------------------------- customers
@membership_bp.route('/customers', methods=['GET'])
@section_required(SECTION)
def search_customers():
    a = request.args
    return _guard(lambda: _respond(membership_service.search_customers(
        a.get('q', ''), a.get('tier') or None,
        a.get('page', default=1, type=int), a.get('page_size', default=50, type=int))))


@membership_bp.route('/customers/<int:customer_sid>', methods=['GET'])
@section_required(SECTION)
def customer_detail(customer_sid):
    return _guard(lambda: _respond(membership_service.get_customer(customer_sid)))


@membership_bp.route('/customers/<int:customer_sid>/history', methods=['POST'])
@section_required(SECTION)
def add_correction(customer_sid):
    data = request.get_json(silent=True) or {}
    return _guard(lambda: _respond(membership_service.add_correction(customer_sid, data, _user()), 201))


@membership_bp.route('/customers/<int:customer_sid>/review-date', methods=['PUT'])
@section_required(SECTION)
def set_review_date(customer_sid):
    """{review_date: YYYY-MM-DD (after today), note?} — then re-checks this customer."""
    data = request.get_json(silent=True) or {}
    return _guard(lambda: _respond(membership_service.set_review_date(customer_sid, data, _user())))


@membership_bp.route('/customers/<int:customer_sid>/exceptions', methods=['POST'])
@section_required(SECTION)
def add_exception(customer_sid):
    data = request.get_json(silent=True) or {}
    return _guard(lambda: _respond(membership_service.add_exception(customer_sid, data, _user()), 201))


@membership_bp.route('/exceptions/<int:exception_id>/revoke', methods=['POST'])
@section_required(SECTION)
def revoke_exception(exception_id):
    return _guard(lambda: _respond(membership_service.revoke_exception(exception_id, _user())))


# ---------------------------------------------------------------- settings
@membership_bp.route('/settings', methods=['GET'])
@section_required(SECTION)
def get_settings():
    return _guard(lambda: _respond(membership_service.get_settings()))


@membership_bp.route('/settings', methods=['PUT'])
@section_required(SECTION)
def update_settings():
    data = request.get_json(silent=True) or {}
    return _guard(lambda: _respond(membership_service.update_settings(data, _user())))
