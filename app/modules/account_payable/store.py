"""
Postgres access for account_payable v3.0.0 — drafts, change log, runs and
snapshots.

Plain functions over a psycopg2 cursor: the service owns connections and
transactions, so one transaction can span several of these calls (a
draft write + its change-log row; a run row + all its snapshot rows).
"""
import json
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

# Advisory-lock keys (hashtext() of these strings).
LOCK_CALCULATE = 'ap:calculate'

# Snapshots of this many most recent runs are kept; older runs are pruned.
KEEP_RUNS = 30


# ---------------------------------------------------------------------
# Locks
# ---------------------------------------------------------------------

def lock_payment(cur, payment_doc_sid: str) -> None:
    """Serialize draft writes on one payment (released at commit)."""
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('ap:' || %s))", (str(payment_doc_sid),))


def lock_bill(cur, bill_sid: str) -> None:
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('ap:bill:' || %s))", (str(bill_sid),))


def try_lock_calculate(cur) -> bool:
    """Session-level lock held for the whole Calculate run. False when
    another run holds it."""
    cur.execute('SELECT pg_try_advisory_lock(hashtext(%s))', (LOCK_CALCULATE,))
    row = cur.fetchone()
    return bool(row and row[0])


def unlock_calculate(cur) -> None:
    cur.execute('SELECT pg_advisory_unlock(hashtext(%s))', (LOCK_CALCULATE,))


# ---------------------------------------------------------------------
# Change log
# ---------------------------------------------------------------------

def log_change(
    cur, *, kind: str, by: Optional[str], payment_doc_sid: Optional[str] = None,
    bill_sid: Optional[str] = None, summary: Optional[str] = None,
) -> None:
    cur.execute('''
        INSERT INTO payable_change_log (by_user, kind, payment_doc_sid, bill_sid, summary)
        VALUES (%s, %s, %s, %s, %s)
    ''', (by, kind, payment_doc_sid, bill_sid, summary))


def max_log_id(cur) -> int:
    cur.execute('SELECT COALESCE(MAX(id), 0) FROM payable_change_log')
    return int(cur.fetchone()[0])


def pending_change_count(cur, cutoff_id: int) -> int:
    cur.execute('SELECT COUNT(*) FROM payable_change_log WHERE id > %s', (int(cutoff_id),))
    return int(cur.fetchone()[0])


def payments_changed_since(cur, cutoff_id: int) -> Set[str]:
    cur.execute('''
        SELECT DISTINCT payment_doc_sid FROM payable_change_log
        WHERE id > %s AND payment_doc_sid IS NOT NULL
    ''', (int(cutoff_id),))
    return {r[0] for r in cur.fetchall()}


def bills_changed_since(cur, cutoff_id: int) -> Set[str]:
    cur.execute('''
        SELECT DISTINCT bill_sid FROM payable_change_log
        WHERE id > %s AND bill_sid IS NOT NULL AND payment_doc_sid IS NULL
    ''', (int(cutoff_id),))
    return {r[0] for r in cur.fetchall()}


# ---------------------------------------------------------------------
# Drafts
# ---------------------------------------------------------------------

def load_drafts(
    cur, payment_doc_sids: Optional[List[str]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """payment_doc_sid → rows in save order:
    {bill_sid, amount_applied, tender_category, items: [{upc, amount_assigned}] | None}."""
    where, params = '', ()
    if payment_doc_sids is not None:
        where, params = 'WHERE r.payment_doc_sid = ANY(%s)', (list(payment_doc_sids),)
    cur.execute(f'''
        SELECT r.id, r.payment_doc_sid, r.bill_sid, r.amount_applied, r.tender_category,
               i.upc, i.order_index, i.amount_assigned
        FROM payable_reconciliations r
        LEFT JOIN payable_reconciliation_items i ON i.reconciliation_id = r.id
        {where}
        ORDER BY r.payment_doc_sid, r.id, i.order_index
    ''', params)
    out: Dict[str, List[Dict[str, Any]]] = {}
    by_id: Dict[int, Dict[str, Any]] = {}
    for r in cur.fetchall():
        rec_id = r[0]
        row = by_id.get(rec_id)
        if row is None:
            row = by_id[rec_id] = {
                'bill_sid':        r[2],
                'amount_applied':  int(r[3]),
                'tender_category': r[4] or 'cash_card',
                'items':           None,
            }
            out.setdefault(r[1], []).append(row)
        if r[5] is not None:
            if row['items'] is None:
                row['items'] = []
            row['items'].append({'upc': r[5], 'amount_assigned': int(r[7])})
    return out


def replace_drafts(
    cur, payment_doc_sid: str,
    rows: List[Tuple[str, int, str, Optional[List[Tuple[str, int]]]]],
    created_by: Optional[int],
) -> None:
    """Replace a payment's draft rows. `rows`: (bill_sid, amount,
    tender_category, [(upc, amount_assigned)] | None). Item rows go with
    their parent via ON DELETE CASCADE."""
    cur.execute('DELETE FROM payable_reconciliations WHERE payment_doc_sid = %s',
                (str(payment_doc_sid),))
    for bill_sid, amount, tender, items in rows:
        cur.execute('''
            INSERT INTO payable_reconciliations
                (payment_doc_sid, bill_sid, amount_applied, tender_category, created_by)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING id
        ''', (str(payment_doc_sid), bill_sid, int(amount), tender, created_by))
        rec_id = cur.fetchone()[0]
        for order_index, (upc, assigned) in enumerate(items or []):
            cur.execute('''
                INSERT INTO payable_reconciliation_items
                    (reconciliation_id, upc, order_index, amount_assigned)
                VALUES (%s, %s, %s, %s)
            ''', (rec_id, upc, order_index, int(assigned)))


def delete_drafts(cur, payment_doc_sid: str) -> int:
    cur.execute('DELETE FROM payable_reconciliations WHERE payment_doc_sid = %s',
                (str(payment_doc_sid),))
    return cur.rowcount


def load_voids(cur, bill_sid: Optional[str] = None) -> Dict[str, List[Dict[str, Any]]]:
    """bill_sid → voids, oldest first."""
    where, params = '', ()
    if bill_sid is not None:
        where, params = 'WHERE bill_sid = %s', (str(bill_sid),)
    cur.execute(f'''
        SELECT void_id, bill_sid, amount, reason,
               TO_CHAR(voided_at, 'YYYY-MM-DD') AS voided_at, voided_by
        FROM payable_bill_voids
        {where}
        ORDER BY void_id
    ''', params)
    out: Dict[str, List[Dict[str, Any]]] = {}
    for r in cur.fetchall():
        out.setdefault(r[1], []).append({
            'void_id':   str(r[0]),
            'amount':    int(r[2]),
            'reason':    r[3],
            'voided_at': r[4],
            'voided_by': r[5],
        })
    return out


def insert_void(cur, bill_sid: str, amount: int, reason: Optional[str], by: str) -> str:
    cur.execute('''
        INSERT INTO payable_bill_voids (bill_sid, amount, reason, voided_by)
        VALUES (%s, %s, %s, %s)
        RETURNING void_id
    ''', (str(bill_sid), int(amount), reason, by))
    return str(cur.fetchone()[0])


def delete_void(cur, bill_sid: str, void_id: str) -> int:
    cur.execute('DELETE FROM payable_bill_voids WHERE bill_sid = %s AND void_id = %s',
                (str(bill_sid), int(void_id)))
    return cur.rowcount


def load_remakes(cur) -> Dict[str, Dict[str, Any]]:
    """Active remake tags: payment_doc_sid → {tagged_at, tagged_by}."""
    cur.execute('''
        SELECT payment_doc_sid, TO_CHAR(tagged_at, 'YYYY-MM-DD'), tagged_by
        FROM payable_payment_remakes
        WHERE untagged_at IS NULL
    ''')
    return {r[0]: {'tagged_at': r[1], 'tagged_by': r[2]} for r in cur.fetchall()}


def load_return_overrides(cur) -> Set[str]:
    """3.7.0: return doc SIDs marked "returned after the bill was paid"."""
    cur.execute('SELECT return_doc_sid FROM payable_return_overrides')
    return {str(r[0]) for r in cur.fetchall()}


def tag_remake(cur, payment_doc_sid: str, by: str) -> None:
    cur.execute('INSERT INTO payable_payment_remakes (payment_doc_sid, tagged_by) VALUES (%s, %s)',
                (str(payment_doc_sid), by))


def untag_remake(cur, payment_doc_sid: str, by: str) -> int:
    cur.execute('''
        UPDATE payable_payment_remakes
        SET untagged_at = NOW(), untagged_by = %s
        WHERE payment_doc_sid = %s AND untagged_at IS NULL
    ''', (by, str(payment_doc_sid)))
    return cur.rowcount


# ---------------------------------------------------------------------
# Rates
# ---------------------------------------------------------------------

def load_auto_rates(cur, bill_sids: Iterable[str]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    sids = list(bill_sids)
    if not sids:
        return {}
    cur.execute('''
        SELECT bill_sid, upc, revenue_type, fp_or_md, effective_rate
        FROM payable_bill_rates
        WHERE bill_sid = ANY(%s)
    ''', (sids,))
    return {
        (r[0], r[1]): {
            'revenue_type':   r[2],
            'fp_or_md':       r[3],
            'effective_rate': float(r[4]) if r[4] is not None else None,
        }
        for r in cur.fetchall()
    }


def load_custom_rates(cur, bill_sids: Iterable[str]) -> Dict[Tuple[str, str], float]:
    sids = list(bill_sids)
    if not sids:
        return {}
    cur.execute('''
        SELECT bill_sid, upc, custom_release_rate
        FROM payable_item_custom_rates
        WHERE bill_sid = ANY(%s)
    ''', (sids,))
    return {(r[0], r[1]): float(r[2]) for r in cur.fetchall()}


# ---------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------

_RUN_COLS = 'id, run_at, run_by, status, log_cutoff_id, ledger_max_post_date, summary'


def _run_row(r) -> Dict[str, Any]:
    return {
        'id':                   int(r[0]),
        'run_at':               r[1].isoformat() if hasattr(r[1], 'isoformat') else r[1],
        'run_by':               r[2],
        'status':               r[3],
        'log_cutoff_id':        int(r[4] or 0),
        'ledger_max_post_date': r[5],
        'summary':              r[6] if isinstance(r[6], dict) else json.loads(r[6] or '{}'),
    }


def latest_run(cur, status: str = 'success') -> Optional[Dict[str, Any]]:
    cur.execute(f'''
        SELECT {_RUN_COLS} FROM payable_calc_runs
        WHERE status = %s ORDER BY id DESC LIMIT 1
    ''', (status,))
    r = cur.fetchone()
    return _run_row(r) if r else None


def insert_run(
    cur, *, run_by: Optional[str], status: str, log_cutoff_id: int,
    ledger_max_post_date: Any, summary: Dict[str, Any],
) -> Dict[str, Any]:
    cur.execute(f'''
        INSERT INTO payable_calc_runs
            (run_by, status, log_cutoff_id, ledger_max_post_date, summary)
        VALUES (%s, %s, %s, %s, %s::jsonb)
        RETURNING {_RUN_COLS}
    ''', (run_by, status, int(log_cutoff_id), ledger_max_post_date,
          json.dumps(summary, default=str)))
    return _run_row(cur.fetchone())


def prune_runs(cur, keep: int = KEEP_RUNS) -> None:
    """Drop runs beyond the `keep` most recent (snapshots cascade)."""
    cur.execute('''
        DELETE FROM payable_calc_runs
        WHERE id NOT IN (SELECT id FROM payable_calc_runs ORDER BY id DESC LIMIT %s)
    ''', (int(keep),))


def write_snapshot(cur, run_id: int, result: Dict[str, Any]) -> None:
    """Write a successful engine result under `run_id`."""
    cur.executemany('''
        INSERT INTO payable_snap_bills
            (run_id, bill_sid, doc_no, store_code, customer_sid, customer_name,
             created_date, post_month, original, paid, returned, voided,
             remaining, status, last_payment_date, sale_total_amt,
             retail_pro_original, item_returns, exchange_of)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s::jsonb, %s::jsonb)
    ''', [
        (run_id, b['bill_sid'], b['doc_no'], b['store'], b['customer_sid'],
         b['customer_name'], b['created_date'], b['post_month'], b['original'],
         b['paid'], b['returned'], b['voided'], b['remaining'], b['status'],
         b['last_payment_date'], b['sale_total_amt'],
         b.get('retail_pro_original', b['original']),
         json.dumps(b['item_returns']) if b.get('item_returns') else None,
         json.dumps(b['exchange_of']) if b.get('exchange_of') else None)
        for b in result['bills'].values()
    ])
    cur.executemany('''
        INSERT INTO payable_snap_applications
            (run_id, seq, kind, source, doc_sid, doc_no, applied_date, bill_sid,
             tender_category, amount, items, note)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
    ''', [
        (run_id, i, a['kind'], a['source'], a['doc_sid'], a['doc_no'], a['date'],
         a['bill_sid'], a['tender_category'], a['amount'],
         json.dumps(a['items']) if a.get('items') else None,
         json.dumps({'reason': a.get('reason'), 'by': a.get('by')})
         if a['kind'] == 'void' else None)
        for i, a in enumerate(result['applications'])
    ])
    cur.executemany('''
        INSERT INTO payable_snap_payments
            (run_id, doc_sid, doc_no, kind, customer_sid, customer_name, doc_date,
             amount, applied, unassigned, remake)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ''', [
        (run_id, p['doc_sid'], p['doc_no'], p['kind'], p['customer_sid'],
         p['customer_name'], p['date'], p['amount'], p['applied'], p['unassigned'],
         p['remake'])
        for p in result['payments']
    ])
    cur.executemany('''
        INSERT INTO payable_snap_release (run_id, employee_code, month, category, amount)
        VALUES (%s, %s, %s, %s, %s)
    ''', [
        (run_id, r['employee_code'], r['month'], r['category'], r['amount'])
        for r in result['release']
    ])
    cur.executemany('''
        INSERT INTO payable_snap_employees
            (run_id, employee_code, full_name, store_code, unpaid_sales_share,
             held_back_commission, open_bills, oldest_age_days, items_missing_rate)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
    ''', [
        (run_id, e['employee_code'], e['full_name'], e['store_code'],
         e['unpaid_sales_share'], e['held_back_commission'], e['open_bills'],
         e['oldest_age_days'], e['items_missing_rate'])
        for e in result['employees']
    ])
    cur.executemany('''
        INSERT INTO payable_snap_employee_bills
            (run_id, employee_code, bill_sid, unpaid_share, held_back, missing_rate)
        VALUES (%s, %s, %s, %s, %s, %s)
    ''', [
        (run_id, e['employee_code'], e['bill_sid'], e['unpaid_share'],
         e['held_back'], e['missing_rate'])
        for e in result['employee_bills']
    ])
    cur.executemany('''
        INSERT INTO payable_snap_customers
            (run_id, customer_sid, customer_name, owed, bills, open_bills,
             oldest_age_days, last_payment_date, credit, unassigned)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ''', [
        (run_id, c['customer_sid'] or '', c['customer_name'], c['owed'], c['bills'],
         c['open_bills'], c['oldest_age_days'], c['last_payment_date'], c['credit'],
         c['unassigned'])
        for c in result['customers']
    ])


# ---------------------------------------------------------------------
# Snapshot reads
# ---------------------------------------------------------------------

def _iso(v: Any) -> Optional[str]:
    if v is None:
        return None
    return v.isoformat() if hasattr(v, 'isoformat') else str(v)


_BILL_COLS = ('bill_sid, doc_no, store_code, customer_sid, customer_name, created_date, '
              'post_month, original, paid, returned, voided, remaining, status, '
              'last_payment_date, sale_total_amt, retail_pro_original, item_returns, '
              'exchange_of')


def _bill(r) -> Dict[str, Any]:
    return {
        'bill_sid': r[0], 'doc_no': r[1], 'store_code': r[2], 'customer_sid': r[3],
        'customer_name': r[4], 'created_date': _iso(r[5]), 'post_month': r[6],
        'original': int(r[7]), 'paid': int(r[8]), 'returned': int(r[9]),
        'voided': int(r[10]), 'remaining': int(r[11]), 'status': r[12],
        'last_payment_date': _iso(r[13]), 'sale_total_amt': int(r[14] or 0),
        'retail_pro_original': int(r[15]) if r[15] is not None else int(r[7]),
        'item_returns': _json(r[16]) or [],
        'exchange_of': _json(r[17]),
    }


def _json(v: Any) -> Any:
    return json.loads(v) if isinstance(v, str) else v


def snap_bills(
    cur, run_id: int, *, customer_sid: Optional[str] = None,
    bill_sids: Optional[List[str]] = None, open_only: bool = False,
) -> List[Dict[str, Any]]:
    clauses, params = ['run_id = %s'], [run_id]
    if customer_sid is not None:
        clauses.append('customer_sid = %s')
        params.append(customer_sid)
    if bill_sids is not None:
        clauses.append('bill_sid = ANY(%s)')
        params.append(list(bill_sids))
    if open_only:
        clauses.append('remaining > 0')
    cur.execute(f'''
        SELECT {_BILL_COLS} FROM payable_snap_bills
        WHERE {' AND '.join(clauses)}
        ORDER BY created_date, doc_no
    ''', tuple(params))
    return [_bill(r) for r in cur.fetchall()]


def snap_applications(cur, run_id: int, bill_sids: List[str]) -> List[Dict[str, Any]]:
    if not bill_sids:
        return []
    cur.execute('''
        SELECT seq, kind, source, doc_sid, doc_no, applied_date, bill_sid,
               tender_category, amount, items, note
        FROM payable_snap_applications
        WHERE run_id = %s AND bill_sid = ANY(%s)
        ORDER BY seq
    ''', (run_id, list(bill_sids)))
    out = []
    for r in cur.fetchall():
        note = r[10]
        if isinstance(note, str):
            note = json.loads(note)
        items = r[9]
        if isinstance(items, str):
            items = json.loads(items)
        out.append({
            'seq': int(r[0]), 'kind': r[1], 'source': r[2], 'doc_sid': r[3],
            'doc_no': r[4], 'date': _iso(r[5]), 'bill_sid': r[6],
            'tender_category': r[7], 'amount': int(r[8]), 'items': items,
            'reason': (note or {}).get('reason'), 'by': (note or {}).get('by'),
        })
    return out


def snap_payments(
    cur, run_id: int, *, customer_sid: Optional[str] = None,
    doc_sids: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    clauses, params = ['run_id = %s'], [run_id]
    if customer_sid is not None:
        clauses.append('customer_sid = %s')
        params.append(customer_sid)
    if doc_sids is not None:
        clauses.append('doc_sid = ANY(%s)')
        params.append(list(doc_sids))
    cur.execute(f'''
        SELECT doc_sid, doc_no, kind, customer_sid, customer_name, doc_date,
               amount, applied, unassigned, remake
        FROM payable_snap_payments
        WHERE {' AND '.join(clauses)}
        ORDER BY doc_date, doc_no
    ''', tuple(params))
    return [{
        'doc_sid': r[0], 'doc_no': r[1], 'kind': r[2], 'customer_sid': r[3],
        'customer_name': r[4], 'date': _iso(r[5]), 'amount': int(r[6]),
        'applied': int(r[7]), 'unassigned': int(r[8]), 'remake': bool(r[9]),
    } for r in cur.fetchall()]


def snap_customers(cur, run_id: int) -> List[Dict[str, Any]]:
    cur.execute('''
        SELECT customer_sid, customer_name, owed, bills, open_bills, oldest_age_days,
               last_payment_date, credit, unassigned
        FROM payable_snap_customers
        WHERE run_id = %s
        ORDER BY owed DESC, customer_name
    ''', (run_id,))
    return [{
        'customer_sid': r[0] or None, 'customer_name': r[1], 'owed': int(r[2]),
        'bills': int(r[3]), 'open_bills': int(r[4]), 'oldest_age_days': int(r[5]),
        'last_payment_date': _iso(r[6]), 'credit': int(r[7]), 'unassigned': int(r[8]),
    } for r in cur.fetchall()]


def snap_employees(cur, run_id: int) -> List[Dict[str, Any]]:
    cur.execute('''
        SELECT employee_code, full_name, store_code, unpaid_sales_share,
               held_back_commission, open_bills, oldest_age_days, items_missing_rate
        FROM payable_snap_employees
        WHERE run_id = %s
        ORDER BY unpaid_sales_share DESC, employee_code
    ''', (run_id,))
    return [{
        'employee_code': r[0], 'full_name': r[1] or '', 'store_code': r[2] or '',
        'unpaid_sales_share': int(r[3]), 'held_back_commission': int(r[4]),
        'open_bills': int(r[5]), 'oldest_age_days': int(r[6]),
        'items_missing_rate': int(r[7]),
    } for r in cur.fetchall()]


def snap_employee_bills(cur, run_id: int, employee_code: str) -> List[Dict[str, Any]]:
    cur.execute('''
        SELECT bill_sid, unpaid_share, held_back, missing_rate
        FROM payable_snap_employee_bills
        WHERE run_id = %s AND employee_code = %s
    ''', (run_id, employee_code))
    return [{
        'bill_sid': r[0], 'unpaid_share': int(r[1]), 'held_back': int(r[2]),
        'missing_rate': int(r[3]),
    } for r in cur.fetchall()]


def snap_owed_at_month_end(cur, run_id: int, month: str, next_month_first: str) -> Dict[str, int]:
    """3.8.0: what each bill raised in `month` still owed at the end of that
    month — net charge less the payments dated before `next_month_first`
    (any tender). Later payments, and voids, are not taken off."""
    cur.execute('''
        SELECT b.bill_sid,
               b.original - b.returned - COALESCE(SUM(a.amount) FILTER (
                   WHERE a.kind = 'payment' AND a.applied_date < %s), 0)
        FROM payable_snap_bills b
        LEFT JOIN payable_snap_applications a
               ON a.run_id = b.run_id AND a.bill_sid = b.bill_sid
        WHERE b.run_id = %s AND b.post_month = %s
        GROUP BY b.bill_sid, b.original, b.returned
    ''', (next_month_first, run_id, month))
    return {str(r[0]): max(0, int(r[1])) for r in cur.fetchall()}


def snap_release(cur, run_id: int, month: str) -> List[Dict[str, Any]]:
    cur.execute('''
        SELECT employee_code, month, category, amount
        FROM payable_snap_release
        WHERE run_id = %s AND month = %s
    ''', (run_id, month))
    return [{'employee_code': r[0], 'month': r[1], 'category': r[2], 'amount': int(r[3])}
            for r in cur.fetchall()]
