"""
Account Payable — the Calculate engine (v3.0.0).

Pure functions: no Oracle, no Postgres, no clock. The service loads every
input once, calls `calculate()`, and either writes the result as a
snapshot (status 'success') or reports the conflicts (status 'conflict').

The model
---------
- A **bill** is a Charge doc with a positive charge amount.
- A **payment** is a receipt (receipt_type 0) with a negative Charge. It
  applies its saved assignment rows (the drafts), in the order they were
  saved. A Retail Pro REF_SALE_SID on a payment applies first (none exist
  today; kept so the engine does not silently ignore one).
- Since 3.3.0 returned items leave their bill before the engine runs
  (`fold_returns`): the bill's amount is what the customer kept, and an
  exchange's new items are a bill of their own. What reaches the engine
  as a return is only leftover credit with no bill.
- A **return** (receipt_type 1) is a credit on the bill named by its
  REF_SALE_SID. It reduces what is owed and NEVER releases commission. A
  return that finds its bill already paid, or that has no known bill,
  becomes customer credit.
- **Voids** apply after every payment and return, per bill, oldest first.
- **Remake**-tagged payments are skipped entirely.

Everything is walked in one chronological pass over all customers
(posting time, then doc number). Since 3.4.0 a payment may only pay bills
posted on or before its own date (user rule, 2026-12-18): a mapping to a
later bill is a conflict.

Conflicts block the run
-----------------------
A mapped amount that is not fully applied, a mapping to a bill that is not
in the ledger or posted after the payment, a void larger than what is
left, or a blocked REF link.
Any one of them sets status 'conflict'; the caller writes nothing.

Release maths (unchanged from CR #66, plus returns)
---------------------------------------------------
Only cash/card payment applications release, and only when dated after the
bill's sale month (3.8.0): commission withholds what a bill still owes at the
end of its sale month, so a payment inside that month was never withheld.
The rate is the bill's own (its sale month's, written by commission when that
month is calculated); a missing rate releases 0 until it is. Per bill item:
    contribution = revenue_basis × effective_rate × factor
- effective_rate = custom ?? auto (an auto `payable_bill_rates` row is
  required, it carries the category).
- revenue_basis = revenue_with_vat / 1.1, except hand_carry (with VAT).
  Suitcase (TVL, TIT) pays a flat 500,000 × qty × factor instead.
- factor, proportional mode = covered / item revenue × charge share, where
  charge share = net_charge / the bill's net item revenue (3.8.0: only the
  part of a sale put on account was withheld), and `covered`
  comes from `item_coverage` (3.6.0): the row spreads over the items still
  outstanding after the bill's priority rows. With no priority row on the
  bill this is amount_applied / net_charge, net_charge = original − returned.
- factor, priority mode (items listed) = amount_assigned / item revenue.
- Returned lines are netted out of the bill's items (matched by UPC and
  employee), so a paid-off bill releases exactly the kept items.
"""
import re
from collections import defaultdict
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

CASH_CARD = 'cash_card'
GIFT_CERTIFICATE = 'gift_certificate'

SUITCASE_VENDORS = frozenset(['TVL', 'TIT'])
SUITCASE_FLAT_AMOUNT = 500_000
VAT_DIVISOR = 1.1

RECEIPT_TYPE_RETURN = 1

# Conflict kinds.
CONFLICT_NOT_APPLIED = 'not_applied'
CONFLICT_UNKNOWN_BILL = 'unknown_bill'
CONFLICT_VOID_EXCEEDS = 'void_exceeds_remaining'
CONFLICT_VOID_UNKNOWN_BILL = 'void_unknown_bill'
CONFLICT_REF_BLOCKED = 'ref_blocked'
CONFLICT_BILL_AFTER_PAYMENT = 'bill_after_payment'


# ---------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------

def _s(v: Any) -> Optional[str]:
    return None if v is None else str(v)


def _doc_no_key(doc_no: Any) -> Tuple[int, str]:
    s = '' if doc_no is None else str(doc_no)
    return (int(s), s) if s.isdigit() else (0, s)


def _event_key(row: Dict[str, Any]) -> Tuple[str, Tuple[int, str]]:
    """Posting time (full timestamp when Oracle gives one), then doc_no."""
    posted = row.get('post_date')
    posted_s = str(posted) if posted is not None else (row.get('post_date_str') or '')
    return (posted_s, _doc_no_key(row.get('doc_no')))


# ---------------------------------------------------------------------
# Returns and exchanges against a bill (3.3.0)
# ---------------------------------------------------------------------

def _row_from_doc(d: Dict[str, Any], charge: int, **extra: Any) -> Dict[str, Any]:
    return {
        'customer_sid':   _s(d.get('customer_sid')),
        'customer_name':  d.get('customer_name'),
        'doc_sid':        str(d['doc_sid']),
        'doc_no':         _s(d.get('doc_no')),
        'doc_store_code': d.get('doc_store_code'),
        'charge_amount':  int(charge),
        'post_date':      d.get('post_date'),
        'ref_sale_sid':   None,
        'receipt_type':   0,
        'sale_total_amt': 0,
        'notes_lostdoc':  d.get('notes_lostdoc'),
        'post_date_str':  d.get('post_date_str'),
        'post_month':     d.get('post_month'),
        'account_funded': 0,
        **extra,
    }


def fold_returns(
    ledger_rows: List[Dict[str, Any]], ref_docs: List[Dict[str, Any]],
    kept_returns: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """Rebuild the ledger so returned items leave their bill (user decision
    2026-12-18): a return/exchange doc whose REF_SALE_SID is a bill

    1. takes its returned items' value (`returned_value`) off that bill's
       amount — capped at the bill's charge (on a bill partly paid at sale,
       the rest of the value is real money back to the customer). The bill
       keeps `retail_pro_charge` and `item_returns` [{doc, value, amount}];
    2. becomes its own bill for the items the customer took (`sold_value`)
       that were not paid on the doc (`other_tenders`) or by real return
       value — so an exchange is two bills: the original with only the kept
       items, and the exchange with only the new ones. It replaces the doc's
       own Retail Pro row (a return credit or a small net Charge);
    3. real return value left over and not put in the account stays a
       customer credit (a return row with no bill).

    Retail Pro may have put the net of an exchange in the customer's account
    (Payment on Account) and later paid the bill from the account for its
    full original amount. The part of that deposit that came from the debt
    reduction is not real money; per customer in date order, a payment
    funded from the account (`account_funded`) first uses it up and loses
    that part (`retail_pro_charge`, `return_credit` = {amount, returns}).
    A payment made only of it ends at charge 0 (the engine skips it).

    3.7.0: a return doc in `kept_returns` (marked by hand as returned after
    its bill was paid) takes nothing off the bill — the items stay, and
    whatever the doc put in the account is real money, never stripped.

    Returns the new list (customer, then posting order); inputs unchanged.
    """
    kept = {str(s) for s in (kept_returns or ())}
    rows = [dict(r) for r in ledger_rows]
    by_sid = {str(r['doc_sid']): r for r in rows}
    bills = {sid: r for sid, r in by_sid.items() if int(r.get('charge_amount') or 0) > 0}
    drop: Set[str] = set()
    added: List[Dict[str, Any]] = []
    credits: List[Dict[str, Any]] = []   # deposits that came from the debt

    for d in sorted(ref_docs, key=_event_key):
        sid = str(d['doc_sid'])
        bill = bills.get(str(d.get('ref_sale_sid')))
        if bill is None or sid == str(bill['doc_sid']):
            continue
        returned = max(0, int(d.get('returned_value') or 0))
        sold = max(0, int(d.get('sold_value') or 0))
        account = int(d.get('account_net') or 0)
        paid_on_doc = int(d.get('other_tenders') or 0) + max(0, account)
        deposit = max(0, -account)

        cap = int(bill['charge_amount'])
        reduction = 0 if sid in kept else min(returned, max(0, cap))
        if reduction > 0:
            bill.setdefault('retail_pro_charge', cap)
            bill['charge_amount'] = cap - reduction
            bill.setdefault('item_returns', []).append({
                'doc_sid': sid, 'doc_no': _s(d.get('doc_no')),
                'date': d.get('post_date_str'), 'value': returned, 'amount': reduction,
            })
        leftover = returned - reduction
        new_bill = max(0, sold - paid_on_doc - leftover)
        real_credit = max(0, leftover + paid_on_doc - sold)
        from_debt = max(0, deposit - real_credit)
        credit_on_charge = max(0, real_credit - deposit)

        own = by_sid.get(sid)
        if own is not None:
            drop.add(sid)
        if new_bill > 0:
            row = _row_from_doc(
                d, new_bill,
                retail_pro_charge=int(d.get('charge_net') or 0),
                exchange_of={'bill_sid': str(bill['doc_sid']), 'doc_no': _s(bill.get('doc_no'))},
            )
            if own is not None:
                row['sale_total_amt'] = int(own.get('sale_total_amt') or 0)
            added.append(row)
            bills[sid] = row
        if credit_on_charge > 0:
            added.append(_row_from_doc(d, -credit_on_charge, receipt_type=RECEIPT_TYPE_RETURN))
        if from_debt > 0:
            credits.append({
                'customer': str(d.get('customer_sid') or ''), 'key': _event_key(d), 'left': from_debt,
                'info': {'doc_sid': sid, 'doc_no': _s(d.get('doc_no')),
                         'date': d.get('post_date_str'), 'bill_sid': str(bill['doc_sid'])},
            })

    out = [r for r in rows if str(r['doc_sid']) not in drop] + added
    out.sort(key=lambda r: (str(r.get('customer_sid') or ''), _event_key(r)))

    waiting: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for c in sorted(credits, key=lambda c: c['key']):
        waiting[c['customer']].append(c)
    for r in out:
        charge = int(r.get('charge_amount') or 0)
        funded = int(r.get('account_funded') or 0)
        if charge >= 0 or funded <= 0 or int(r.get('receipt_type') or 0) == RECEIPT_TYPE_RETURN:
            continue
        key = _event_key(r)
        need = min(funded, -charge)
        used = []
        for c in waiting[str(r.get('customer_sid') or '')]:
            if need <= 0 or c['key'] > key:
                break
            take = min(c['left'], need)
            if take <= 0:
                continue
            c['left'] -= take
            need -= take
            used.append({**c['info'], 'amount': take})
        if used:
            total = sum(u['amount'] for u in used)
            r['retail_pro_charge'] = charge
            r['charge_amount'] = charge + total
            r['return_credit'] = {'amount': total, 'returns': used}
    return out


def return_refs(ref_docs: Iterable[Dict[str, Any]]) -> Dict[str, str]:
    """return/exchange doc_sid → bill_sid for docs with returned lines."""
    return {
        str(d['doc_sid']): str(d['ref_sale_sid']) for d in ref_docs
        if int(d.get('return_lines') or 0) > 0 and d.get('ref_sale_sid')
    }


def return_credit_by_payment(ledger_rows: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """{payment doc_sid: {retail_pro_amount, amount, return_credit}} for
    payments that carried a return credit (folded ledger rows)."""
    out: Dict[str, Dict[str, Any]] = {}
    for r in ledger_rows:
        if r.get('return_credit'):
            out[str(r['doc_sid'])] = {
                'retail_pro_amount': -int(r['retail_pro_charge']),
                'amount':            -int(r['charge_amount']),
                'return_credit':     r['return_credit'],
            }
    return out


def bill_after_payment(bill_date: Optional[str], payment_date: Optional[str]) -> bool:
    """True when the bill was posted on a later day than the payment
    (3.4.0: a payment only pays bills posted on or before its own day)."""
    return bool(bill_date and payment_date and str(bill_date)[:10] > str(payment_date)[:10])


def age_days(created_iso: Optional[str], today: date) -> int:
    if not created_iso:
        return 0
    try:
        created = date.fromisoformat(created_iso[:10])
    except ValueError:
        return 0
    return max(0, (today - created).days)


def bill_status(original: int, remaining: int) -> str:
    if remaining <= 0:
        return 'fully_paid'
    if remaining >= original:
        return 'open'
    return 'partial'


# ---------------------------------------------------------------------
# Items: net returned lines out of the bill's lines
# ---------------------------------------------------------------------

def net_bill_items(
    bill_items: Iterable[Dict[str, Any]],
    return_items: Iterable[Dict[str, Any]],
    return_to_bill: Dict[str, str],
) -> Dict[str, List[Dict[str, Any]]]:
    """Group bill lines by bill and subtract the returned lines.

    `return_items` rows come from the return docs (item_type 2) and carry
    NEGATIVE qty and revenue_with_vat; `bill_sid` on them is the return
    doc's own SID, mapped to the original bill via `return_to_bill`.
    A return line is matched to a bill line with the same UPC and
    employee code (falling back to UPC only). Each output line gains
    `gross_revenue`, `net_revenue`, `gross_qty`, `net_qty`.
    """
    by_bill: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for it in bill_items:
        line = dict(it)
        rev = int(round(float(line.get('revenue_with_vat') or 0)))
        qty = int(line.get('qty') or 0)
        line['gross_revenue'] = rev
        line['net_revenue'] = rev
        line['gross_qty'] = qty
        line['net_qty'] = qty
        by_bill[str(line['bill_sid'])].append(line)

    for rt in return_items:
        bill_sid = return_to_bill.get(str(rt['bill_sid']))
        if bill_sid is None or bill_sid not in by_bill:
            continue
        back_rev = -int(round(float(rt.get('revenue_with_vat') or 0)))  # positive
        back_qty = -int(rt.get('qty') or 0)
        if back_rev <= 0 and back_qty <= 0:
            continue
        lines = by_bill[bill_sid]
        upc = rt.get('upc')
        emp = rt.get('employee_code')
        candidates = [ln for ln in lines if ln.get('upc') == upc and ln.get('employee_code') == emp]
        if not candidates:
            candidates = [ln for ln in lines if ln.get('upc') == upc]
        for ln in candidates:
            if back_rev <= 0 and back_qty <= 0:
                break
            take_rev = min(ln['net_revenue'], back_rev)
            take_qty = min(ln['net_qty'], back_qty)
            ln['net_revenue'] -= max(0, take_rev)
            ln['net_qty'] -= max(0, take_qty)
            back_rev -= max(0, take_rev)
            back_qty -= max(0, take_qty)
    return dict(by_bill)


def item_coverage(
    revenues: Dict[str, int], net_charge: int, rows: List[Dict[str, Any]],
) -> List[Dict[str, float]]:
    """How much of each item every payment row on ONE bill covers (3.6.0).

    `revenues` is {upc: item revenue}; `rows` are the bill's payment rows,
    each {'amount': int, 'items': [{'upc', 'amount_assigned'}] or None}.
    Returns one {upc: covered} per row, in the order given.

    Priority rows (items listed) go first and cover exactly what they
    assign. Proportional ("default") rows then spread over the items still
    outstanding only, in proportion to what is outstanding on each, so an
    item another payment already paid in full gets nothing. A row's
    reach in revenue terms is amount × total revenue / net charge, which
    is the old revenue × amount / net charge whenever no priority row
    touched the bill (and proportional rows stay order-independent).
    """
    revs = {str(u): max(0, int(v or 0)) for u, v in revenues.items()}
    outstanding: Dict[str, float] = dict(revs)
    out: List[Dict[str, float]] = [{} for _ in rows]
    for idx, r in enumerate(rows):
        if not r.get('items'):
            continue
        cov: Dict[str, float] = {}
        for it in r['items']:
            upc = str(it['upc'])
            amt = float(it.get('amount_assigned') or 0)
            if amt <= 0:
                continue
            cov[upc] = cov.get(upc, 0.0) + amt
            if upc in outstanding:
                outstanding[upc] = max(0.0, outstanding[upc] - amt)
        out[idx] = cov
    total_rev = sum(revs.values())
    if net_charge <= 0 or total_rev <= 0:
        return out
    for idx, r in enumerate(rows):
        if r.get('items'):
            continue
        open_total = sum(outstanding.values())
        if open_total <= 0:
            continue
        reach = float(r.get('amount') or 0) * total_rev / float(net_charge)
        f = min(1.0, max(0.0, reach / open_total))
        cov = {}
        for upc, left in outstanding.items():
            if left > 0:
                cov[upc] = left * f
        for upc, c in cov.items():
            outstanding[upc] -= c
        out[idx] = cov
    return out


# ---------------------------------------------------------------------
# Per-item commission rate
# ---------------------------------------------------------------------

def item_rate(
    bill_sid: str, line: Dict[str, Any],
    auto_rates: Dict[Tuple[str, str], Dict[str, Any]],
    custom_rates: Dict[Tuple[str, str], float],
) -> Optional[Tuple[str, Optional[float], bool]]:
    """(category, rate, is_suitcase) for one line, or None when the line
    has no auto rate row (legacy — contributes 0, counted as missing).
    For suitcase lines `rate` is None (flat amount instead)."""
    if line.get('vendor_code') in SUITCASE_VENDORS:
        return ('suitcase', None, True)
    upc = line.get('upc')
    auto = auto_rates.get((bill_sid, upc)) if upc else None
    if not auto:
        return None
    custom = custom_rates.get((bill_sid, upc)) if upc else None
    rate = custom if custom is not None else (auto.get('effective_rate') or 0.0)
    rtype = auto.get('revenue_type')
    fp = auto.get('fp_or_md')
    category = f'{rtype}_{fp}' if fp else rtype
    return (category, float(rate), False)


def _commission(
    line: Dict[str, Any], category: str, rate: Optional[float],
    is_suitcase: bool, factor: float, revenue: int, qty: int,
) -> float:
    if is_suitcase:
        return SUITCASE_FLAT_AMOUNT * qty * factor
    basis = float(revenue) if category == 'hand_carry' else float(revenue) / VAT_DIVISOR
    return basis * float(rate or 0.0) * factor


# ---------------------------------------------------------------------
# Notes → bill numbers (used by suggestions)
# ---------------------------------------------------------------------

_DOC_NO_RE = re.compile(r'\d{3,6}')

# Numbers in a cashier note that are not bill numbers, blanked out before
# the search: amounts with thousand groups ("17.325.000", "200,000,000"),
# dates ("12/5", "29/12/2024") and bank accounts ("VCB 3952", "MB 9999").
_NOT_A_BILL_RE = re.compile(
    r'(?<![\d.,])\d{1,3}(?:[.,]\d{3}){2,}(?!\d)'
    r'|(?<!\d)\d{1,2}/\d{1,2}(?:/\d{2,4})?(?![\d/])'
    r'|\b(?:VCB|MB|ACB|TCB|BIDV|VTB|VIB|TPB|VPB|SCB|HDB|STK|TK)[\s:#.\-]*\d+',
    re.IGNORECASE,
)


def _blank_non_bill_numbers(text: str) -> str:
    return _NOT_A_BILL_RE.sub(lambda m: ' ' * len(m.group(0)), text)


# A store code written right before or after a bill number: "RWT 1001",
# "RWT-1001", "1001/RWT", "RWT#1001". Only codes that really are stores count.
_STORE_BEFORE_RE = re.compile(r'([A-Za-z]{2,6})[\s#:/.\-]*$')
_STORE_AFTER_RE = re.compile(r'^[\s#:/.\-]*([A-Za-z]{2,6})(?![A-Za-z])')


def bill_refs_in_note(note: Optional[str], store_codes: Optional[Set[str]] = None) -> List[Tuple[str, Optional[str]]]:
    """(bill number, store code or None) for each bill number in the note, in
    order, de-duplicated. A store code counts when it is written directly
    before the number (preferred) or directly after it, and is a known code."""
    if not note:
        return []
    text = _blank_non_bill_numbers(str(note))
    codes = {c.upper() for c in (store_codes or set()) if c}
    out: List[Tuple[str, Optional[str]]] = []
    for m in _DOC_NO_RE.finditer(text):
        store = None
        before = _STORE_BEFORE_RE.search(text[:m.start()])
        after = _STORE_AFTER_RE.search(text[m.end():])
        if before and before.group(1).upper() in codes:
            store = before.group(1).upper()
        elif after and after.group(1).upper() in codes:
            store = after.group(1).upper()
        ref = (m.group(0), store)
        if ref not in out:
            out.append(ref)
    return out


def doc_numbers_in_note(note: Optional[str]) -> List[str]:
    """Bill numbers a cashier wrote in the note, in order, de-duplicated."""
    if not note:
        return []
    out: List[str] = []
    for m in _DOC_NO_RE.findall(_blank_non_bill_numbers(str(note))):
        if m not in out:
            out.append(m)
    return out


# ---------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------

def calculate(
    *,
    ledger_rows: List[Dict[str, Any]],
    drafts: Dict[str, List[Dict[str, Any]]],
    voids: Dict[str, List[Dict[str, Any]]],
    remakes: Iterable[str],
    bill_items: List[Dict[str, Any]],
    return_items: List[Dict[str, Any]],
    auto_rates: Dict[Tuple[str, str], Dict[str, Any]],
    custom_rates: Dict[Tuple[str, str], float],
    today: date,
    stop_on_conflict: bool = True,
    extra_return_refs: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Run the full Account Payable calculation.

    Args:
        ledger_rows: ORACLE_ALL_CHARGE_LEDGER rows (lower-case keys).
        drafts: payment_doc_sid → saved rows, in save order:
            {bill_sid, amount_applied, tender_category,
             items: [{upc, amount_assigned}] | None}
        voids: bill_sid → [{void_id, amount, reason, voided_at, voided_by}]
        remakes: payment_doc_sids tagged as remake.
        bill_items: ORACLE_BILL_ITEMS_BY_SID rows (item_type 1) for bills.
        return_items: the same query (item_type 2) for return docs.
        auto_rates / custom_rates: as `compute_released_for_month` used.
        today: for ages.
        extra_return_refs: return/exchange doc_sid → bill_sid for every doc
            with returned item lines (`return_refs`) — their lines are
            netted from the bill so commission follows only kept items.
        stop_on_conflict: True (Calculate) returns only the conflicts when
            there are any. False (commission's pre-first-run fallback)
            skips what does not fit and computes the rest.

    Returns a dict — see the module docstring and `_empty_result`.
    """
    remake_set = {str(s) for s in remakes}
    conflicts: List[Dict[str, Any]] = []

    # ── 1. Bills and events ─────────────────────────────────────────
    bills: Dict[str, Dict[str, Any]] = {}
    events: List[Dict[str, Any]] = []
    for raw in ledger_rows:
        row = dict(raw)
        doc_sid = str(row['doc_sid'])
        amount = int(row.get('charge_amount') or 0)
        if amount == 0:
            continue
        base = {
            'doc_sid':       doc_sid,
            'doc_no':        _s(row.get('doc_no')),
            'store':         row.get('doc_store_code'),
            'customer_sid':  _s(row.get('customer_sid')),
            'customer_name': row.get('customer_name'),
            'date':          row.get('post_date_str'),
            'post_month':    row.get('post_month'),
            '_key':          _event_key(row),
        }
        if amount > 0:
            bills[doc_sid] = {
                **base,
                'original':       amount,
                'paid':           0,
                'returned':       0,
                'voided':         0,
                'remaining':      amount,
                'sale_total_amt': int(row.get('sale_total_amt') or 0),
                'retail_pro_original': int(row['retail_pro_charge']) if 'retail_pro_charge' in row else amount,
                'item_returns':   list(row.get('item_returns') or []),
                'exchange_of':    row.get('exchange_of'),
            }
        else:
            is_return = int(row.get('receipt_type') or 0) == RECEIPT_TYPE_RETURN
            events.append({
                **base,
                'kind':      'return' if is_return else 'payment',
                'amount':    -amount,
                'remaining': -amount,
                'ref':       _s(row.get('ref_sale_sid')),
                'notes':     row.get('notes_lostdoc'),
            })
    events.sort(key=lambda e: e['_key'])

    applications: List[Dict[str, Any]] = []
    credit_by_customer: Dict[str, int] = defaultdict(int)

    def _apply(ev: Dict[str, Any], bill: Dict[str, Any], amount: int,
               kind: str, source: str, tender: str,
               items: Optional[List[Dict[str, Any]]] = None) -> None:
        bill['remaining'] -= amount
        ev['remaining'] -= amount
        if kind == 'return':
            bill['returned'] += amount
        else:
            bill['paid'] += amount
        applications.append({
            'kind':            kind,
            'source':          source,
            'doc_sid':         ev['doc_sid'],
            'doc_no':          ev['doc_no'],
            'date':            ev['date'],
            'bill_sid':        bill['doc_sid'],
            'tender_category': tender,
            'amount':          int(amount),
            'items':           items,
        })

    def _conflict(kind: str, ev: Optional[Dict[str, Any]], bill_sid: Optional[str],
                  wanted: int, applied: int, reason: str, **extra: Any) -> None:
        bill = bills.get(bill_sid) if bill_sid else None
        conflicts.append({
            'kind':            kind,
            'payment_doc_sid': ev['doc_sid'] if ev else None,
            'payment_doc_no':  ev['doc_no'] if ev else None,
            'payment_date':    ev['date'] if ev else None,
            'customer_name':   (ev or bill or {}).get('customer_name'),
            'bill_sid':        bill_sid,
            'doc_no':          bill['doc_no'] if bill else None,
            'wanted':          int(wanted),
            'applied':         int(applied),
            'reason':          reason,
            **extra,
        })

    # ── 2. One chronological pass ───────────────────────────────────
    payment_results: List[Dict[str, Any]] = []
    for ev in events:
        if ev['kind'] == 'return':
            bill = bills.get(ev['ref']) if ev['ref'] else None
            if bill is not None:
                take = min(bill['remaining'], ev['remaining'])
                if take > 0:
                    _apply(ev, bill, take, 'return', 'return', CASH_CARD)
            if ev['remaining'] > 0:
                credit_by_customer[ev['customer_sid'] or ''] += ev['remaining']
            payment_results.append(_payment_result(ev, remake=False))
            continue

        # Payment.
        if ev['doc_sid'] in remake_set:
            payment_results.append(_payment_result(ev, remake=True))
            continue

        if ev['ref'] and ev['ref'] in bills:
            bill = bills[ev['ref']]
            wanted = min(ev['remaining'], bill['original'])
            take = max(0, min(bill['remaining'], ev['remaining']))
            if take > 0:
                _apply(ev, bill, take, 'payment', 'ref_sale_sid', CASH_CARD)
            if wanted - take > 0:
                _conflict(
                    CONFLICT_REF_BLOCKED, ev, bill['doc_sid'], wanted, take,
                    'Retail Pro auto-linked this payment to a bill that '
                    'earlier payments had already paid.',
                )

        for row in drafts.get(ev['doc_sid']) or []:
            b_sid = str(row['bill_sid'])
            want = int(row.get('amount_applied') or 0)
            if want <= 0:
                continue
            tender = row.get('tender_category') or CASH_CARD
            bill = bills.get(b_sid)
            if bill is None:
                _conflict(
                    CONFLICT_UNKNOWN_BILL, ev, b_sid, want, 0,
                    'The assigned bill is not in the charge ledger.',
                )
                continue
            if bill_after_payment(bill['date'], ev['date']):
                _conflict(
                    CONFLICT_BILL_AFTER_PAYMENT, ev, b_sid, want, 0,
                    f'The bill was posted on {bill["date"]}, after this payment '
                    f'({ev["date"]}). A payment can only pay bills posted before it.',
                )
                continue
            take = max(0, min(bill['remaining'], ev['remaining'], want))
            if take > 0:
                _apply(ev, bill, take, 'payment', 'manual', tender, row.get('items'))
            if take < want:
                if bill['remaining'] <= 0:
                    reason = ('Payments or returns dated before this payment '
                              'already cover the rest of the bill.')
                else:
                    reason = 'The payment has no amount left for this row.'
                _conflict(CONFLICT_NOT_APPLIED, ev, b_sid, want, take, reason)
        payment_results.append(_payment_result(ev, remake=False))

    # ── 3. Voids, after every payment and return ────────────────────
    for b_sid, rows in voids.items():
        bill = bills.get(str(b_sid))
        for v in sorted(rows, key=lambda r: int(r.get('void_id') or 0)):
            amt = int(v.get('amount') or 0)
            if bill is None:
                _conflict(CONFLICT_VOID_UNKNOWN_BILL, None, str(b_sid), amt, 0,
                          'The voided bill is not in the charge ledger.',
                          void_id=_s(v.get('void_id')))
                continue
            if amt > bill['remaining']:
                _conflict(CONFLICT_VOID_EXCEEDS, None, bill['doc_sid'], amt,
                          0, f'Only {bill["remaining"]:,} is left on the bill '
                             'after payments and returns.',
                          void_id=_s(v.get('void_id')))
                continue
            bill['remaining'] -= amt
            bill['voided'] += amt
            applications.append({
                'kind':            'void',
                'source':          'void',
                'doc_sid':         _s(v.get('void_id')),
                'doc_no':          None,
                'date':            (v.get('voided_at') or '')[:10] or None,
                'bill_sid':        bill['doc_sid'],
                'tender_category': None,
                'amount':          amt,
                'items':           None,
                'reason':          v.get('reason'),
                'by':              v.get('voided_by'),
            })

    if conflicts and stop_on_conflict:
        return {
            'status':    'conflict',
            'conflicts': conflicts,
            'summary':   {'conflicts': len(conflicts)},
        }

    # ── 4. Bills ────────────────────────────────────────────────────
    last_pay_by_bill: Dict[str, str] = {}
    for a in applications:
        if a['kind'] in ('payment', 'return') and a['date']:
            prev = last_pay_by_bill.get(a['bill_sid'])
            if prev is None or a['date'] > prev:
                last_pay_by_bill[a['bill_sid']] = a['date']
    bills_out: Dict[str, Dict[str, Any]] = {}
    for sid, b in bills.items():
        bills_out[sid] = {
            'bill_sid':          sid,
            'doc_no':            b['doc_no'],
            'store':             b['store'],
            'customer_sid':      b['customer_sid'],
            'customer_name':     b['customer_name'],
            'created_date':      b['date'],
            'post_month':        b['post_month'],
            'original':          b['original'],
            'paid':              b['paid'],
            'returned':          b['returned'],
            'voided':            b['voided'],
            'remaining':         max(0, b['remaining']),
            'status':            bill_status(b['original'], max(0, b['remaining'])),
            'last_payment_date': last_pay_by_bill.get(sid),
            'sale_total_amt':    b['sale_total_amt'],
            'retail_pro_original': b['retail_pro_original'],
            'item_returns':      b['item_returns'],
            'exchange_of':       b['exchange_of'],
        }

    # ── 5. Items, release, employees ────────────────────────────────
    return_to_bill = {
        str(doc): str(ref) for doc, ref in (extra_return_refs or {}).items()
        if str(ref) in bills
    }
    return_to_bill.update({
        ev['doc_sid']: ev['ref'] for ev in events
        if ev['kind'] == 'return' and ev['ref'] in bills
    })
    items_by_bill = net_bill_items(bill_items, return_items, return_to_bill)

    # 3.6.0: per-item coverage of every payment row (any tender — gift
    # certificates pay items too), so a default row skips items that a
    # priority row already paid in full.
    upc_rev: Dict[str, Dict[str, int]] = {}
    for sid, lines in items_by_bill.items():
        acc: Dict[str, int] = {}
        for ln in lines:
            acc[str(ln.get('upc'))] = acc.get(str(ln.get('upc')), 0) + max(0, ln['net_revenue'])
        upc_rev[sid] = acc
    apps_by_bill: Dict[str, List[int]] = defaultdict(list)
    for i, a in enumerate(applications):
        if a['kind'] == 'payment':
            apps_by_bill[a['bill_sid']].append(i)
    coverage: Dict[int, Dict[str, float]] = {}
    for sid, idxs in apps_by_bill.items():
        b = bills[sid]
        covs = item_coverage(
            upc_rev.get(sid, {}), b['original'] - b['returned'],
            [{'amount': applications[i]['amount'], 'items': applications[i].get('items')}
             for i in idxs],
        )
        coverage.update(zip(idxs, covs))

    # 3.8.0: the charge's share of the bill. Commission withholds only the
    # part of a sale put on account, so paying the whole charge releases
    # that share of the items' commission — not all of it.
    charge_share: Dict[str, float] = {}
    for sid, b in bills.items():
        total_net = sum(upc_rev.get(sid, {}).values())
        net_charge = b['original'] - b['returned']
        charge_share[sid] = (min(1.0, net_charge / float(total_net))
                             if total_net > 0 and net_charge > 0 else 0.0)

    release: Dict[Tuple[str, str, str], float] = defaultdict(float)
    missing_release_lines = 0
    for a_idx, a in enumerate(applications):
        if a['kind'] != 'payment' or a['tender_category'] != CASH_CARD:
            continue
        b = bills[a['bill_sid']]
        net_charge = b['original'] - b['returned']
        month = (a['date'] or '')[:7]
        # 3.8.0: commission withholds only what a bill still owes at the end
        # of its sale month, so a payment inside that month releases nothing.
        if month and month == b.get('post_month'):
            continue
        priority = {
            str(r['upc']): int(r.get('amount_assigned') or 0)
            for r in (a.get('items') or [])
        }
        for line in items_by_bill.get(a['bill_sid'], []):
            emp = line.get('employee_code')
            if not emp:
                continue
            if priority:
                assigned = priority.get(str(line.get('upc')), 0)
                if assigned <= 0 or line['gross_revenue'] <= 0:
                    continue
                factor = assigned / float(line['gross_revenue'])
                revenue, qty = line['gross_revenue'], line['gross_qty']
            else:
                rev_upc = upc_rev.get(a['bill_sid'], {}).get(str(line.get('upc')), 0)
                if net_charge <= 0 or line['net_revenue'] <= 0 or rev_upc <= 0:
                    continue
                covered = coverage.get(a_idx, {}).get(str(line.get('upc')), 0.0)
                if covered <= 0:
                    continue
                factor = covered / float(rev_upc) * charge_share[a['bill_sid']]
                revenue, qty = line['net_revenue'], line['net_qty']
            rated = item_rate(a['bill_sid'], line, auto_rates, custom_rates)
            if rated is None:
                missing_release_lines += 1
                continue
            category, rate, is_suitcase = rated
            amount = _commission(line, category, rate, is_suitcase, factor, revenue, qty)
            if amount:
                release[(emp, month, category)] += amount

    release_rows = [
        {'employee_code': emp, 'month': month, 'category': cat, 'amount': int(round(v))}
        for (emp, month, cat), v in sorted(release.items())
        if int(round(v)) != 0
    ]

    employees: Dict[str, Dict[str, Any]] = {}
    employee_bills: List[Dict[str, Any]] = []
    for sid, b in bills_out.items():
        if b['remaining'] <= 0:
            continue
        lines = items_by_bill.get(sid, [])
        total_net = sum(max(0, ln['net_revenue']) for ln in lines)
        # 3.8.0: held back = commission x what is still owed / the bill's
        # net revenue (was / the charge, which over-held split-tender bills).
        unpaid_fraction = min(1.0, b['remaining'] / float(total_net)) if total_net > 0 else 0.0
        per_emp: Dict[str, Dict[str, Any]] = {}
        for ln in lines:
            emp = ln.get('employee_code')
            if not emp or ln['net_revenue'] <= 0:
                continue
            slot = per_emp.setdefault(emp, {
                'share': 0.0, 'held': 0.0, 'missing': 0,
                'name': ln.get('employee_name') or '',
                'store': ln.get('employee_store_code') or '',
            })
            if total_net > 0:
                slot['share'] += b['remaining'] * ln['net_revenue'] / float(total_net)
            rated = item_rate(sid, ln, auto_rates, custom_rates)
            if rated is None:
                slot['missing'] += 1
                continue
            category, rate, is_suitcase = rated
            slot['held'] += _commission(
                ln, category, rate, is_suitcase, unpaid_fraction,
                ln['net_revenue'], ln['net_qty'],
            )
        for emp, slot in per_emp.items():
            share = int(round(slot['share']))
            held = int(round(slot['held']))
            employee_bills.append({
                'employee_code': emp,
                'bill_sid':      sid,
                'unpaid_share':  share,
                'held_back':     held,
                'missing_rate':  slot['missing'],
            })
            e = employees.setdefault(emp, {
                'employee_code':        emp,
                'full_name':            slot['name'],
                'store_code':           slot['store'],
                'unpaid_sales_share':   0,
                'held_back_commission': 0,
                'open_bills':           0,
                'oldest_age_days':      0,
                'items_missing_rate':   0,
            })
            e['unpaid_sales_share'] += share
            e['held_back_commission'] += held
            e['open_bills'] += 1
            e['items_missing_rate'] += slot['missing']
            e['oldest_age_days'] = max(e['oldest_age_days'], age_days(b['created_date'], today))

    # ── 6. Customers ────────────────────────────────────────────────
    customers: Dict[str, Dict[str, Any]] = {}

    def _cust(sid: Optional[str], name: Optional[str]) -> Dict[str, Any]:
        key = sid or ''
        c = customers.get(key)
        if c is None:
            c = customers[key] = {
                'customer_sid': sid, 'customer_name': name,
                'owed': 0, 'open_bills': 0, 'oldest_age_days': 0,
                'last_payment_date': None, 'credit': 0, 'unassigned': 0,
                'bills': 0,
            }
        elif name and not c['customer_name']:
            c['customer_name'] = name
        return c

    for b in bills_out.values():
        c = _cust(b['customer_sid'], b['customer_name'])
        c['bills'] += 1
        if b['remaining'] > 0:
            c['owed'] += b['remaining']
            c['open_bills'] += 1
            c['oldest_age_days'] = max(c['oldest_age_days'], age_days(b['created_date'], today))
    for p in payment_results:
        c = _cust(p['customer_sid'], p['customer_name'])
        if p['date'] and (c['last_payment_date'] is None or p['date'] > c['last_payment_date']):
            c['last_payment_date'] = p['date']
        if p['kind'] == 'payment' and not p['remake']:
            c['unassigned'] += p['unassigned']
    for key, amt in credit_by_customer.items():
        if key in customers:
            customers[key]['credit'] += amt

    customers_out = sorted(customers.values(), key=lambda c: (-c['owed'], c['customer_name'] or ''))
    employees_out = sorted(employees.values(), key=lambda e: -e['unpaid_sales_share'])

    summary = {
        'total_owed':          sum(b['remaining'] for b in bills_out.values()),
        'open_bills':          sum(1 for b in bills_out.values() if b['remaining'] > 0),
        'customers_owing':     sum(1 for c in customers_out if c['owed'] > 0),
        'unassigned_payments': sum(c['unassigned'] for c in customers_out),
        'customer_credit':     sum(c['credit'] for c in customers_out),
        'held_back_commission': sum(e['held_back_commission'] for e in employees_out),
        'missing_release_lines': missing_release_lines,
        'conflicts':           len(conflicts),
    }
    return {
        'status':         'success',
        'conflicts':      conflicts,
        'bills':          bills_out,
        'applications':   applications,
        'payments':       payment_results,
        'release':        release_rows,
        'employees':      employees_out,
        'employee_bills': employee_bills,
        'customers':      customers_out,
        'summary':        summary,
    }


def _payment_result(ev: Dict[str, Any], remake: bool) -> Dict[str, Any]:
    applied = 0 if remake else ev['amount'] - ev['remaining']
    return {
        'doc_sid':       ev['doc_sid'],
        'doc_no':        ev['doc_no'],
        'kind':          ev['kind'],
        'customer_sid':  ev['customer_sid'],
        'customer_name': ev['customer_name'],
        'date':          ev['date'],
        'amount':        ev['amount'],
        'applied':       applied,
        'unassigned':    0 if remake else max(0, ev['remaining']),
        'remake':        remake,
    }


def released_for_month(
    release_rows: Iterable[Dict[str, Any]], year: int, month: int,
) -> Dict[str, Dict[str, int]]:
    """Project release rows into commission's `{employee: {category: int}}`."""
    target = f'{year:04d}-{month:02d}'
    out: Dict[str, Dict[str, int]] = {}
    for r in release_rows:
        if r['month'] != target or not r['amount']:
            continue
        by_cat = out.setdefault(r['employee_code'], {})
        by_cat[r['category']] = by_cat.get(r['category'], 0) + int(r['amount'])
    return out


def _pick_named_bill(
    same_no: List[Dict[str, Any]], hinted_store: Optional[str], payment_store: Optional[str],
) -> Optional[Dict[str, Any]]:
    """One bill for a number from the note, or None when it stays ambiguous."""
    def at(store: Optional[str]) -> List[Dict[str, Any]]:
        return [b for b in same_no if (b.get('store_code') or '').upper() == store]
    if hinted_store:
        hit = at(hinted_store)
        if len(hit) == 1:
            return hit[0]
    if len(same_no) == 1:
        return same_no[0]
    if payment_store:
        hit = at(payment_store)
        if len(hit) == 1:
            return hit[0]
    return None


def suggest_allocation(
    *,
    note: Optional[str],
    open_bills: List[Dict[str, Any]],
    budgets: List[Tuple[str, int]],
    payment_store: Optional[str] = None,
    store_codes: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    """Suggest bills for an unmapped payment.

    Bill numbers repeat across stores, so a number in the note picks a bill
    by, in order: the store written next to it in the note; else the only
    bill with that number; else the one at the payment's store. Still more
    than one → none is "named in note" (they fall back to oldest-first and
    the user picks). `open_bills` rows carry `store_code`.

    `open_bills`: the customer's bills, each {bill_sid, doc_no,
    created_date, available} where `available` is the estimated amount
    still open (internal only, never shown). Bills named in the note come
    first, in note order; then the rest oldest first. `budgets` is the
    payment's [(tender_category, amount), ...] — cash/card first, then the
    gift-certificate slice.
    """
    by_no: Dict[str, List[Dict[str, Any]]] = {}
    for b in open_bills:
        if b.get('doc_no') is not None:
            by_no.setdefault(str(b['doc_no']), []).append(b)
    pay_store = (payment_store or '').upper() or None
    ordered: List[Tuple[Dict[str, Any], str]] = []
    seen = set()
    for no, hinted in bill_refs_in_note(note, store_codes):
        b = _pick_named_bill(by_no.get(no, []), hinted, pay_store)
        if b is not None and b['bill_sid'] not in seen:
            ordered.append((b, 'note'))
            seen.add(b['bill_sid'])
    for b in sorted(open_bills, key=lambda x: (x.get('created_date') or '', _doc_no_key(x.get('doc_no')))):
        if b['bill_sid'] not in seen:
            ordered.append((b, 'oldest'))
            seen.add(b['bill_sid'])

    available = {b['bill_sid']: max(0, int(b.get('available') or 0)) for b, _ in ordered}
    out: List[Dict[str, Any]] = []
    for tender, budget in budgets:
        left = int(budget)
        for b, reason in ordered:
            if left <= 0:
                break
            take = min(left, available[b['bill_sid']])
            if take <= 0:
                continue
            available[b['bill_sid']] -= take
            left -= take
            out.append({
                'bill_sid':        b['bill_sid'],
                'doc_no':          b['doc_no'],
                'amount':          take,
                'tender_category': tender,
                'reason':          reason,
            })
    return out
