"""
Account Payable Service — v3.0.0 (drafts + Calculate).

Workflow
--------
1. **Assign payments** (draft). The user maps payments to bills (with the
   per-item priority list and the cash/card vs gift-certificate split),
   tags remakes and voids part of a bill. Each write is a *draft*: it is
   saved at once, logged in `payable_change_log`, and checked on the
   payment side only. Nothing is calculated.
2. **Calculate**. One run loads the whole Oracle ledger and every draft,
   replays them in date order (`calculation.calculate`) and, when every
   mapping fits, writes a snapshot: bills, applications, payments,
   commission release, employees, customers. When any mapping does not
   fit, nothing is written except a 'conflict' run row listing why.
3. **Overview** reads (customers, employees, statements, bill detail) and
   commission's `compute_released_for_month` read the latest successful
   snapshot.

Returns are credits on their bill and release no commission. Gift-
certificate money clears bills but releases nothing (CR #72).
"""
import threading
import time
from contextlib import contextmanager
from datetime import date
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from app.core.database import get_postgres_connection
from . import calculation as calc
from . import store
from .snapshot import DbSnapshot, MemorySnapshot
from .repository import AccountPayableRepository, OracleLoadError


# Baseline (before the first Calculate) is recomputed from Oracle at most
# this often; it uses confirmed facts only, so no draft write invalidates it.
_BASELINE_TTL_SECONDS = 60
_baseline_lock = threading.Lock()
_baseline_cache: Dict[str, Any] = {'at': 0.0, 'snap': None}


def _today() -> date:
    """Indirection so tests can pin the clock."""
    return date.today()


class _DbUnavailable(RuntimeError):
    pass


class AccountPayableService:
    """Service for the account-payable tool."""

    _TENDER_CATEGORY_CASH_CARD = calc.CASH_CARD
    _TENDER_CATEGORY_GIFT_CERT = calc.GIFT_CERTIFICATE
    _ALLOWED_TENDER_CATEGORIES = (calc.CASH_CARD, calc.GIFT_CERTIFICATE)
    _NON_RELEASING_TENDER_NAMES = frozenset({'Gift Certificate'})

    ASSIGN_STATES = ('unmapped', 'draft', 'calculated', 'remake', 'conflict')

    def __init__(self, repository: Optional[AccountPayableRepository] = None):
        self.repository = repository or AccountPayableRepository()

    # ------------------------------------------------------------------
    # Connections
    # ------------------------------------------------------------------
    @contextmanager
    def _tx(self) -> Iterator[Any]:
        """One Postgres transaction: commit on success, roll back on error."""
        conn = get_postgres_connection()
        if conn is None:
            raise _DbUnavailable('Failed to connect to PostgreSQL')
        try:
            with conn.cursor() as cur:
                yield cur
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                conn.close()
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Schema init — idempotent
    # ------------------------------------------------------------------
    def init_database(self) -> Dict[str, Any]:
        """Create the AP tables + indexes. Idempotent.

        Draft tables: `payable_reconciliations` (+ `_items`),
        `payable_payment_remakes`, `payable_bill_voids`,
        `payable_item_custom_rates`. v3.0.0 adds `payable_change_log`,
        `payable_calc_runs` and the `payable_snap_*` snapshot tables.
        Called from `scripts/database/init_db.py`.
        """
        from .queries import AccountPayableQueries as Q

        conn = get_postgres_connection()
        if conn is None:
            return {'success': False, 'error': 'Failed to connect to PostgreSQL'}
        try:
            with conn.cursor() as cur:
                cur.execute(Q.CREATE_RECONCILIATIONS_TABLE)
                cur.execute(Q.CREATE_RECONCILIATIONS_BILL_INDEX)
                cur.execute(Q.CREATE_RECONCILIATIONS_PAYMENT_INDEX)
                # CR #72 migration for tables created before tender_category.
                cur.execute(Q.ADD_RECONCILIATIONS_TENDER_CATEGORY_COLUMN)
                cur.execute(Q.DROP_RECONCILIATIONS_OLD_UNIQUE)
                cur.execute(Q.ADD_RECONCILIATIONS_TENDER_UNIQUE)
                cur.execute(Q.CREATE_RECONCILIATION_ITEMS_TABLE)
                cur.execute(Q.CREATE_RECONCILIATION_ITEMS_UPC_INDEX)
                cur.execute(Q.CREATE_PAYMENT_REMAKES_TABLE)
                cur.execute(Q.CREATE_PAYMENT_REMAKES_ACTIVE_INDEX)
                cur.execute(Q.CREATE_RETURN_OVERRIDES_TABLE)
                cur.execute(Q.CREATE_CUSTOM_RATES_TABLE)
                cur.execute(Q.CREATE_BILL_VOIDS_TABLE)
                cur.execute(Q.CREATE_BILL_VOIDS_BILL_INDEX)
                for name in Q.V3_DDL:
                    cur.execute(getattr(Q, name))
                conn.commit()
            return {'success': True}
        except Exception as e:
            conn.rollback()
            return {'success': False, 'error': f'init failed: {e}'}
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Calc status
    # ------------------------------------------------------------------
    def _calc_info(self, cur, *, with_ledger_count: bool = True) -> Dict[str, Any]:
        """The `calc` block every read returns."""
        last = store.latest_run(cur, 'success')
        failed = store.latest_run(cur, 'conflict')
        if failed is not None and last is not None and failed['id'] < last['id']:
            failed = None
        cutoff = last['log_cutoff_id'] if last else 0
        info: Dict[str, Any] = {
            'run_id':                None,
            'run_at':                None,
            'run_by':                None,
            'summary':               None,
            'pending_changes':       store.pending_change_count(cur, cutoff),
            'new_ledger_docs_since': None,
            'last_failed':           None,
            # True while no Calculate has succeeded: the overview then shows
            # the baseline (bills as recorded, returns applied, no drafts).
            'baseline':              last is None,
        }
        if last:
            info.update({
                'run_id':  last['id'],
                'run_at':  last['run_at'],
                'run_by':  last['run_by'],
                'summary': last['summary'],
            })
            if with_ledger_count:
                info['new_ledger_docs_since'] = self.repository.count_ledger_docs_since(
                    last['ledger_max_post_date'],
                )
        if failed:
            info['last_failed'] = {
                'run_id':    failed['id'],
                'run_at':    failed['run_at'],
                'run_by':    failed['run_by'],
                'conflicts': (failed['summary'] or {}).get('conflicts', []),
            }
        return info

    def get_calc_status(self) -> Dict[str, Any]:
        try:
            with self._tx() as cur:
                return {'success': True, 'data': self._calc_info(cur)}
        except Exception as e:
            return {'success': False, 'error': f'calc status failed: {e}'}

    # ------------------------------------------------------------------
    # Calculate
    # ------------------------------------------------------------------
    def _load_inputs(self, cur, *, strict: bool) -> Dict[str, Any]:
        """Everything the engine needs. With `strict`, any Oracle failure
        raises `OracleLoadError`."""
        ledger = self.repository.fetch_ledger_events(
            strict=strict, kept_returns=store.load_return_overrides(cur))
        if strict and not ledger:
            raise OracleLoadError('ledger: no rows returned')
        bill_sids = [str(r['doc_sid']) for r in ledger if int(r.get('charge_amount') or 0) > 0]
        # 3.3.0: returned lines of every return/exchange against a bill leave
        # that bill's items (the fold already took their value off it).
        extra_return_refs = calc.return_refs(self.repository.get_ref_linked_docs(strict=strict))
        bill_items = self.repository.get_bill_items(bill_sids, item_type=1, strict=strict)
        return_items = self.repository.get_bill_items(
            list(extra_return_refs), item_type=2, strict=strict) if extra_return_refs else []
        posted = [r.get('post_date') for r in ledger if r.get('post_date') is not None]
        return {
            'extra_return_refs': extra_return_refs,
            'ledger_rows':  ledger,
            'drafts':       store.load_drafts(cur),
            'voids':        store.load_voids(cur),
            'remakes':      list(store.load_remakes(cur).keys()),
            'bill_items':   bill_items,
            'return_items': return_items,
            'auto_rates':   store.load_auto_rates(cur, bill_sids),
            'custom_rates': store.load_custom_rates(cur, bill_sids),
            'ledger_max_post_date': max(posted) if posted else None,
        }

    def _kept_returns(self) -> Set[str]:
        """3.7.0: return docs marked by hand as returned after their bill was
        paid (`payable_return_overrides`). Empty if the table is unreadable,
        i.e. every return leaves its bill — the default."""
        try:
            with self._tx() as cur:
                return store.load_return_overrides(cur)
        except Exception:
            return set()

    def calculate(self, run_by: Optional[str]) -> Dict[str, Any]:
        """Run Calculate. All or nothing.

        Returns:
        - success → `{success, data: {run_id, summary, calc}}`
        - conflicts → `{success: False, conflict: True, data: {run_id,
          conflicts}}` (route → 409). Only the 'conflict' run row is written.
        - another run in progress → `{success: False, busy: True}` (409).
        - load or DB failure → `{success: False, error}` (500).
        """
        lock_conn = get_postgres_connection()
        if lock_conn is None:
            return {'success': False, 'error': 'Failed to connect to PostgreSQL'}
        try:
            lock_conn.autocommit = True
        except Exception:
            pass
        try:
            with lock_conn.cursor() as lock_cur:
                if not store.try_lock_calculate(lock_cur):
                    return {
                        'success': False, 'busy': True,
                        'error': 'Another calculation is running. Try again in a moment.',
                    }
                try:
                    return self._calculate_locked(run_by)
                finally:
                    store.unlock_calculate(lock_cur)
        except Exception as e:
            return {'success': False, 'error': f'calculate failed: {e}'}
        finally:
            try:
                lock_conn.close()
            except Exception:
                pass

    def _calculate_locked(self, run_by: Optional[str]) -> Dict[str, Any]:
        # 1. Read drafts + the log cutoff in one transaction, so a draft
        #    saved during the run counts as a pending change afterwards.
        try:
            with self._tx() as cur:
                cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
                cutoff = store.max_log_id(cur)
                inputs = self._load_inputs(cur, strict=True)
        except OracleLoadError as e:
            return {'success': False, 'error': f'Could not load data from Oracle ({e}). Nothing was calculated.'}

        # 2. Run the engine.
        ledger_max = inputs.pop('ledger_max_post_date')
        result = calc.calculate(**inputs, today=_today())

        # 3. Write.
        with self._tx() as cur:
            if result['status'] == 'conflict':
                run = store.insert_run(
                    cur, run_by=run_by, status='conflict', log_cutoff_id=cutoff,
                    ledger_max_post_date=ledger_max,
                    summary={'conflicts': result['conflicts']},
                )
                return {
                    'success': False,
                    'conflict': True,
                    'error': (
                        f'{len(result["conflicts"])} assignment(s) do not fit. '
                        'Nothing was calculated; fix them and calculate again.'
                    ),
                    'data': {'run_id': run['id'], 'conflicts': result['conflicts']},
                }
            run = store.insert_run(
                cur, run_by=run_by, status='success', log_cutoff_id=cutoff,
                ledger_max_post_date=ledger_max, summary=result['summary'],
            )
            store.write_snapshot(cur, run['id'], result)
            store.prune_runs(cur)
            info = self._calc_info(cur, with_ledger_count=False)
        info['new_ledger_docs_since'] = 0
        return {
            'success': True,
            'data': {'run_id': run['id'], 'summary': result['summary'], 'calc': info},
        }

    # ------------------------------------------------------------------
    # Commission contract (CR #66)
    # ------------------------------------------------------------------
    def compute_released_for_month(self, year: int, month: int) -> Dict[str, Dict[str, int]]:
        """Released commission per (employee_code, category) for payments
        posted in the given month, from the latest Calculate run.

        Until a first run exists, falls back to a live in-memory
        calculation of the current drafts (conflicting rows skipped), so
        commission never drops to 0 between deploy and the first run.
        Best effort: any failure returns {} (commission keeps going).
        """
        target = f'{year:04d}-{month:02d}'
        try:
            with self._tx() as cur:
                run = store.latest_run(cur, 'success')
                if run is not None:
                    rows = store.snap_release(cur, run['id'], target)
                    return calc.released_for_month(rows, year, month)
                inputs = self._load_inputs(cur, strict=False)
            inputs.pop('ledger_max_post_date')
            if not inputs['ledger_rows']:
                return {}
            result = calc.calculate(**inputs, today=_today(), stop_on_conflict=False)
            return calc.released_for_month(result.get('release', []), year, month)
        except Exception as e:
            print(f'[WARN] AP compute_released_for_month failed: {e}')
            return {}

    def owed_at_month_end(self, year: int, month: int) -> Optional[Dict[str, int]]:
        """3.8.0 — for commission's withholding: {bill_sid: amount still owed
        at the end of the month} for the charge bills raised in that month,
        from the latest Calculate run and the payments assigned in it. A bill
        missing from the map had no run yet (nothing assigned): it still owes
        its full charge. None when there is no run or the read fails."""
        target = f'{year:04d}-{month:02d}'
        nxt = f'{year + 1:04d}-01-01' if month == 12 else f'{year:04d}-{month + 1:02d}-01'
        try:
            with self._tx() as cur:
                run = store.latest_run(cur, 'success')
                if run is None:
                    return None
                return store.snap_owed_at_month_end(cur, run['id'], target, nxt)
        except Exception as e:
            print(f'[WARN] AP owed_at_month_end failed: {e}')
            return None

    # ------------------------------------------------------------------
    # Overview reads (latest confirmed position)
    # ------------------------------------------------------------------
    def _snapshot(self, cur):
        """The last successful Calculate run, or — before any run — the
        baseline: every bill as recorded, returns applied through their REF
        link, and no drafts / voids / remakes (not confirmed yet)."""
        run = store.latest_run(cur, 'success')
        if run is not None:
            return DbSnapshot(cur, run['id'])
        with _baseline_lock:
            cached = _baseline_cache['snap']
            if cached is not None and time.monotonic() - _baseline_cache['at'] < _BASELINE_TTL_SECONDS:
                return cached
            inputs = self._load_inputs(cur, strict=False)
            inputs.pop('ledger_max_post_date')
            inputs.update(drafts={}, voids={}, remakes=[])
            result = calc.calculate(**inputs, today=_today(), stop_on_conflict=False)
            snap = MemorySnapshot(result)
            _baseline_cache.update(at=time.monotonic(), snap=snap)
            return snap

    def get_customer_overview(self) -> Dict[str, Any]:
        try:
            with self._tx() as cur:
                info = self._calc_info(cur)
                rows = self._snapshot(cur).customers()
            return {'success': True, 'data': {'customers': rows, 'calc': info}}
        except Exception as e:
            return {'success': False, 'error': f'customer overview failed: {e}'}

    def get_employee_overview(self) -> Dict[str, Any]:
        try:
            with self._tx() as cur:
                info = self._calc_info(cur)
                rows = self._snapshot(cur).employees()
            return {'success': True, 'data': {'employees': rows, 'calc': info}}
        except Exception as e:
            return {'success': False, 'error': f'employee overview failed: {e}'}

    def get_employee_bills(self, employee_code: str) -> Dict[str, Any]:
        """One employee's open bills from the latest run, with their items."""
        try:
            with self._tx() as cur:
                snap = self._snapshot(cur)
                slices = snap.employee_bills(employee_code)
                sids = [s['bill_sid'] for s in slices]
                bills = {b['bill_sid']: b for b in snap.bills(bill_sids=sids)}
                auto = store.load_auto_rates(cur, sids)
                custom = store.load_custom_rates(cur, sids)
        except Exception as e:
            return {'success': False, 'error': f'employee bills failed: {e}'}

        kept = self._kept_items(sids)[0] if sids else {}
        items = [it for lines in kept.values() for it in lines if it.get('employee_code') == employee_code]
        items_by_bill: Dict[str, List[Dict[str, Any]]] = {}
        for it in items:
            items_by_bill.setdefault(it['bill_sid'], []).append(it)
        today = _today()
        out = []
        for s in slices:
            b = bills.get(s['bill_sid'])
            if not b:
                continue
            out.append({
                'bill_sid':        b['bill_sid'],
                'doc_no':          b['doc_no'],
                'customer_sid':    b['customer_sid'],
                'customer_name':   b['customer_name'],
                'created_date':    b['created_date'],
                'age_days':        calc.age_days(b['created_date'], today),
                'original':        b['original'],
                'remaining':       b['remaining'],
                'employee_share':  s['unpaid_share'],
                'held_back':       s['held_back'],
                'missing_rate':    s['missing_rate'],
                'items': [
                    self._item_to_wire(it, auto.get((b['bill_sid'], it['upc'])),
                                       custom.get((b['bill_sid'], it['upc'])))
                    for it in items_by_bill.get(b['bill_sid'], [])
                ],
            })
        out.sort(key=lambda r: r['age_days'], reverse=True)
        return {'success': True, 'data': out}

    _STATEMENT_ORDER = {'bill': 0, 'payment': 1, 'return': 1, 'void': 2, 'unassigned': 3}

    def get_customer_statement(self, customer_sid: str) -> Dict[str, Any]:
        """The customer's timeline from the latest run: bills (+), payments,
        returns and voids (−) with a running balance, plus any payment
        amount left unassigned (informational, no balance effect)."""
        try:
            with self._tx() as cur:
                info = self._calc_info(cur, with_ledger_count=False)
                snap = self._snapshot(cur)
                customer = next(
                    (c for c in snap.customers() if c['customer_sid'] == customer_sid),
                    None,
                )
                if customer is None:
                    return {'success': False, 'not_found': True,
                            'error': f'Customer {customer_sid} is not in the last calculation'}
                bills = snap.bills(customer_sid=customer_sid)
                apps = snap.applications([b['bill_sid'] for b in bills])
                pays = snap.payments(customer_sid=customer_sid)
        except Exception as e:
            return {'success': False, 'error': f'statement failed: {e}'}

        doc_no_by_bill = {b['bill_sid']: b['doc_no'] for b in bills}
        entries: List[Dict[str, Any]] = []
        for b in bills:
            entries.append({
                'date': b['created_date'], 'type': 'bill', 'doc_sid': b['bill_sid'],
                'doc_no': b['doc_no'], 'bill_sid': b['bill_sid'], 'bill_doc_no': b['doc_no'],
                'amount': b['original'], 'tender_category': None, 'seq': -1,
                'remaining': b['remaining'], 'status': b['status'],
                # 3.3.0: Retail Pro's amount, the item returns taken off it,
                # and for an exchange the bill it came from.
                'retail_pro_amount': b.get('retail_pro_original', b['original']),
                'item_returns': b.get('item_returns') or [],
                'exchange_of': b.get('exchange_of'),
            })
        for a in apps:
            entries.append({
                'date': a['date'], 'type': a['kind'], 'doc_sid': a['doc_sid'],
                'doc_no': a['doc_no'], 'bill_sid': a['bill_sid'],
                'bill_doc_no': doc_no_by_bill.get(a['bill_sid']),
                'amount': -a['amount'], 'tender_category': a['tender_category'],
                'seq': a['seq'], 'reason': a.get('reason'), 'by': a.get('by'),
                'items': [i['upc'] for i in a['items']] if a.get('items') else None,
            })
        for p in pays:
            if p['kind'] == 'payment' and (p['unassigned'] > 0 or p['remake']):
                entries.append({
                    'date': p['date'], 'type': 'unassigned', 'doc_sid': p['doc_sid'],
                    'doc_no': p['doc_no'], 'bill_sid': None, 'bill_doc_no': None,
                    'amount': 0, 'unassigned': p['unassigned'], 'remake': p['remake'],
                    'payment_amount': p['amount'], 'tender_category': None, 'seq': 10**9,
                })
        entries.sort(key=lambda e: (e['date'] or '', self._STATEMENT_ORDER.get(e['type'], 9), e['seq']))
        balance = 0
        for e in entries:
            balance += e['amount']
            e['balance'] = balance
            e.pop('seq', None)
        return {'success': True, 'data': {'customer': customer, 'entries': entries, 'calc': info}}

    def get_bill_detail(self, bill_sid: str) -> Dict[str, Any]:
        """A bill from the latest run, with its applications, Oracle items
        (read-only rates; returned revenue netted per line) and every void
        on file (`pending` = saved after the run)."""
        try:
            with self._tx() as cur:
                snap = self._snapshot(cur)
                found = snap.bills(bill_sids=[bill_sid])
                if not found:
                    return {'success': False, 'not_found': True,
                            'error': f'Bill {bill_sid} is not in the last calculation'}
                bill = found[0]
                apps = snap.applications([bill_sid])
                voids = store.load_voids(cur, bill_sid).get(bill_sid, [])
                auto = store.load_auto_rates(cur, [bill_sid])
                custom = store.load_custom_rates(cur, [bill_sid])
        except Exception as e:
            return {'success': False, 'error': f'bill detail failed: {e}'}

        kept, returned = self._kept_items([bill_sid])
        applied_void_ids = {a['doc_sid'] for a in apps if a['kind'] == 'void'}
        today = _today()
        items_wire = [
            self._item_to_wire(it, auto.get((bill_sid, it['upc'])), custom.get((bill_sid, it['upc'])))
            for it in kept.get(bill_sid, [])
        ]
        returned_wire = [
            self._item_to_wire(it, auto.get((bill_sid, it['upc'])), custom.get((bill_sid, it['upc'])))
            for it in returned.get(bill_sid, [])
        ]
        items = kept.get(bill_sid, [])
        data = {
            **bill,
            'age_days':     calc.age_days(bill['created_date'], today),
            'applications': apps,
            'items':        items_wire,
            # 3.3.0: lines (or parts of lines) the customer returned — already
            # out of `items` and of the bill's amount (`item_returns`).
            'returned_items': returned_wire,
            'employee_codes': sorted({it.get('employee_code') for it in items if it.get('employee_code')}),
            'voids': [
                {**v, 'pending': v['void_id'] not in applied_void_ids}
                for v in sorted(voids, key=lambda v: int(v['void_id']), reverse=True)
            ],
            'run_id': snap.run_id,
        }
        return {'success': True, 'data': data}

    def _kept_items(
        self, bill_sids: List[str],
    ) -> Tuple[Dict[str, List[Dict[str, Any]]], Dict[str, List[Dict[str, Any]]]]:
        """(kept, returned) lines per bill (3.3.0). Returned item lines of
        every return/exchange against the bill are taken out: `kept` holds
        what the customer kept (qty / revenue_with_vat net of returns),
        `returned` what went back."""
        sids = [str(s) for s in bill_sids]
        items = self.repository.get_bill_items(sids)
        wanted = set(sids)
        refs = {doc: bill for doc, bill in calc.return_refs(self.repository.get_ref_linked_docs()).items()
                if bill in wanted}
        back = self.repository.get_bill_items(list(refs), item_type=2) if refs else []
        kept: Dict[str, List[Dict[str, Any]]] = {}
        returned: Dict[str, List[Dict[str, Any]]] = {}
        for sid, lines in calc.net_bill_items(items, back, refs).items():
            for ln in lines:
                if ln['net_qty'] > 0 or ln['net_revenue'] > 0:
                    kept.setdefault(sid, []).append(
                        {**ln, 'qty': ln['net_qty'], 'revenue_with_vat': ln['net_revenue']})
                gone_qty = ln['gross_qty'] - ln['net_qty']
                gone_rev = ln['gross_revenue'] - ln['net_revenue']
                if gone_qty > 0 or gone_rev > 0:
                    returned.setdefault(sid, []).append(
                        {**ln, 'qty': gone_qty, 'revenue_with_vat': gone_rev})
        return kept, returned

    def get_bill_items(
        self, bill_sid: str, payment_doc_sid: Optional[str] = None,
    ) -> Dict[str, Any]:
        """A bill's lines straight from Oracle, with read-only rates — for
        the item picker, which must work for bills posted after the last
        Calculate (not in the snapshot yet).

        3.5.0: each line also carries `paid_elsewhere` (what the drafts of
        every OTHER payment put on that item — `payment_doc_sid` is the one
        being edited, left out) and `outstanding` (revenue − paid_elsewhere),
        so a second payment for the same item sees only what is left."""
        if not str(bill_sid).isdigit():
            return {'success': False, 'error': 'bill_sid must be a numeric string'}
        if payment_doc_sid is not None and not str(payment_doc_sid).isdigit():
            return {'success': False, 'error': 'payment_doc_sid must be a numeric string'}
        items = self._kept_items([str(bill_sid)])[0].get(str(bill_sid), [])
        if not items:
            return {'success': False, 'not_found': True,
                    'error': f'Bill {bill_sid} has no kept lines in Oracle'}
        paid: Dict[str, int] = {}
        try:
            with self._tx() as cur:
                auto = store.load_auto_rates(cur, [str(bill_sid)])
                custom = store.load_custom_rates(cur, [str(bill_sid)])
                paid = self._item_paid_elsewhere(cur, str(bill_sid), items, payment_doc_sid)
        except Exception:
            auto, custom = {}, {}
        out = []
        for it in items:
            wire = self._item_to_wire(it, auto.get((str(bill_sid), it['upc'])),
                                      custom.get((str(bill_sid), it['upc'])))
            wire['paid_elsewhere'] = min(paid.get(it['upc'], 0), max(0, wire['revenue']))
            wire['outstanding'] = max(0, wire['revenue'] - wire['paid_elsewhere'])
            out.append(wire)
        return {'success': True, 'data': out}

    @staticmethod
    def _item_paid_elsewhere(
        cur, bill_sid: str, lines: List[Dict[str, Any]], exclude_payment: Optional[str],
    ) -> Dict[str, int]:
        """{upc: amount} the drafts of every payment except `exclude_payment`
        have put on each kept line of the bill.

        Same maths as Calculate (`calc.item_coverage`): a priority row counts
        its `amount_assigned` per item; a proportional row spreads over the
        items still outstanding after the priority rows (3.6.0 — an item
        already fully paid takes none of it). Net charge comes from the last
        run; a bill not in it yet uses the sum of its kept revenue."""
        revs: Dict[str, int] = {}
        for ln in lines:
            u = str(ln['upc'])
            revs[u] = revs.get(u, 0) + int(ln.get('revenue_with_vat') or 0)
        net_charge = sum(max(0, v) for v in revs.values())
        run = store.latest_run(cur, 'success')
        if run is not None:
            snap = store.snap_bills(cur, run['id'], bill_sids=[bill_sid])
            if snap:
                net_charge = int(snap[0]['original']) - int(snap[0].get('returned') or 0)
        rows: List[Dict[str, Any]] = []
        for pay, drafts in store.load_drafts(cur).items():
            if exclude_payment is not None and str(pay) == str(exclude_payment):
                continue
            for r in drafts:
                if str(r['bill_sid']) == bill_sid:
                    rows.append({'amount': int(r['amount_applied']), 'items': r.get('items')})
        out: Dict[str, float] = {}
        for cov in calc.item_coverage(revs, net_charge, rows):
            for upc, c in cov.items():
                out[upc] = out.get(upc, 0) + c
        return {u: int(round(v)) for u, v in out.items()}

    @staticmethod
    def _item_to_wire(item_row: Dict[str, Any], auto: Optional[Dict[str, Any]],
                      custom: Optional[float]) -> Dict[str, Any]:
        return {
            'upc':                 item_row['upc'],
            'description':         item_row.get('description'),
            'revenue_type':        auto['revenue_type'] if auto else None,
            'fp_or_md':            auto['fp_or_md'] if auto else None,
            'qty':                 int(item_row.get('qty') or 0),
            'revenue':             int(item_row.get('revenue_with_vat') or 0),
            'employee_code':       item_row.get('employee_code'),
            'employee_name':       item_row.get('employee_name'),
            'auto_release_rate':   auto['effective_rate'] if auto else None,
            'custom_release_rate': custom,
        }

    # ------------------------------------------------------------------
    # CR #72 — tender split of a payment doc
    # ------------------------------------------------------------------
    @classmethod
    def _is_commission_releasing_tender(cls, tender_name: Optional[str]) -> bool:
        return (tender_name or '') not in cls._NON_RELEASING_TENDER_NAMES

    @classmethod
    def _summarize_tender_breakdown(
        cls, legs: List[Dict[str, Any]],
    ) -> Tuple[List[Dict[str, Any]], int, int]:
        """`(tender_breakdown, cash_card_amount, gift_certificate_amount)`.

        The two amounts always sum to the doc's AR reduction (the magnitude
        of its net negative Charge). CR #76: on a sale-with-paydown doc the
        money-in also funds fresh goods, so the totals are capped to the AR
        reduction, attributed gift-first.
        """
        wire_legs: List[Dict[str, Any]] = []
        raw_cash = raw_gift = charge_sum = 0
        for leg in legs:
            name = leg.get('tender_name')
            amt = int(leg.get('amount') or 0)
            is_charge = (name or '') == 'Charge'
            is_releasing = False if is_charge else cls._is_commission_releasing_tender(name)
            wire_legs.append({
                'tender_sid':              leg.get('tender_sid'),
                'tender_name':             name,
                'amount':                  amt,
                'is_commission_releasing': is_releasing,
            })
            if is_charge:
                charge_sum += amt
                continue
            if amt <= 0:
                continue
            if is_releasing:
                raw_cash += amt
            else:
                raw_gift += amt
        ar_reduction = max(0, -charge_sum)
        gift_cert = min(raw_gift, ar_reduction)
        return wire_legs, ar_reduction - gift_cert, gift_cert

    # ------------------------------------------------------------------
    # Assign tab — payments (live)
    # ------------------------------------------------------------------
    def get_payments(self, state: Optional[str] = None) -> Dict[str, Any]:
        """The Assign tab: every Charge payment receipt with its draft
        mapping, `assign_state`, a suggestion when unmapped, and the list
        of bills that can be assigned (no remaining amounts — by design).

        Returns `{payments, bills, calc}`.
        """
        if state and state not in self.ASSIGN_STATES:
            return {'success': False,
                    'error': f'state must be one of {", ".join(self.ASSIGN_STATES)} (got {state!r})'}
        try:
            data = self._payments_view()
        except _DbUnavailable as e:
            return {'success': False, 'error': str(e)}
        except Exception as e:
            return {'success': False, 'error': f'payments failed: {e}'}
        if state:
            data['payments'] = [p for p in data['payments'] if p['assign_state'] == state]
        return {'success': True, 'data': data}

    def _payments_view(self, only: Optional[str] = None) -> Dict[str, Any]:
        # All payments are walked even for one row: an earlier unmapped
        # payment's suggestion changes what is left for later ones.
        meta = sorted(
            self.repository.get_charge_payments(),
            key=lambda p: (p.get('payment_date') or '', calc._doc_no_key(p.get('payment_doc_no'))),
        )
        ledger = self.repository.fetch_ledger_events(kept_returns=self._kept_returns())
        ledger_bills = {
            str(r['doc_sid']): r for r in ledger if int(r.get('charge_amount') or 0) > 0
        }
        # 3.2.0: a payment that moved a return credit from the account to the
        # debt is assignable only for its real money; one made entirely of
        # return credit has nothing to assign (the return already lowered
        # the bill) and leaves the list.
        carried = calc.return_credit_by_payment(ledger)
        for c in carried.values():
            for r in c['return_credit']['returns']:
                r['bill_doc_no'] = (ledger_bills.get(r['bill_sid']) or {}).get('doc_no')
        meta = [
            {**p, 'amount': carried[p['payment_doc_sid']]['amount'],
             'retail_pro_amount': carried[p['payment_doc_sid']]['retail_pro_amount'],
             'return_credit': carried[p['payment_doc_sid']]['return_credit']}
            if p['payment_doc_sid'] in carried else p
            for p in meta
        ]
        meta = [p for p in meta if p['amount'] > 0]
        with self._tx() as cur:
            info = self._calc_info(cur, with_ledger_count=False)
            drafts = store.load_drafts(cur)
            remakes = store.load_remakes(cur)
            voids = store.load_voids(cur)
            run_id = info['run_id']
            last_cutoff = 0
            snap_by_bill: Dict[str, Dict[str, Any]] = {}
            if run_id:
                last = store.latest_run(cur, 'success')
                last_cutoff = last['log_cutoff_id'] if last else 0
                snap_by_bill = {b['bill_sid']: b for b in store.snap_bills(cur, run_id)}
            changed = store.payments_changed_since(cur, last_cutoff)
            failed = info['last_failed']
            changed_since_fail: set = set()
            if failed:
                cur.execute('SELECT log_cutoff_id FROM payable_calc_runs WHERE id = %s',
                            (failed['run_id'],))
                row = cur.fetchone()
                changed_since_fail = store.payments_changed_since(cur, int(row[0]) if row else 0)
        tender_legs = self.repository.get_tender_breakdowns([p['payment_doc_sid'] for p in meta])

        conflicts_by_payment: Dict[str, List[Dict[str, Any]]] = {}
        for c in (failed or {}).get('conflicts', []) if failed else []:
            if c.get('payment_doc_sid'):
                conflicts_by_payment.setdefault(c['payment_doc_sid'], []).append(c)

        # Preview: the Calculate engine dry-run over every current draft,
        # void and remake, in date order. Balances only (no items/rates, so
        # no Oracle item reads); nothing is written. Assign shows bills as
        # they would stand after the drafts, and suggestions use the same.
        preview = calc.calculate(
            ledger_rows=ledger, drafts=drafts, voids=voids, remakes=list(remakes.keys()),
            bill_items=[], return_items=[], auto_rates={}, custom_rates={},
            today=_today(), stop_on_conflict=False,
        )
        preview_remaining = {sid: int(b['remaining']) for sid, b in preview['bills'].items()}
        preview_applied: Dict[Tuple[str, str, str], int] = {}
        for a in preview['applications']:
            if a['kind'] != 'payment':
                continue
            k = (str(a['doc_sid']), str(a['bill_sid']), a['tender_category'])
            preview_applied[k] = preview_applied.get(k, 0) + int(a['amount'])

        # Bills that can be assigned: anything still owing in the preview,
        # or named by a draft (so a draft's bill never vanishes from view).
        drafted_bills = {r['bill_sid'] for rows in drafts.values() for r in rows}
        bills_out: List[Dict[str, Any]] = []
        for sid, r in ledger_bills.items():
            snap = snap_by_bill.get(sid)
            if preview_remaining.get(sid, 0) <= 0 and sid not in drafted_bills:
                continue
            bills_out.append({
                'bill_sid':      sid,
                'doc_no':        r.get('doc_no'),
                'store_code':    r.get('doc_store_code'),
                'customer_sid':  r.get('customer_sid'),
                'customer_name': r.get('customer_name'),
                'created_date':  r.get('post_date_str'),
                'original':      int(r.get('charge_amount') or 0),
                'open':          snap is None or snap['remaining'] > 0,
                'preview_remaining': preview_remaining.get(sid, int(r.get('charge_amount') or 0)),
            })
        bills_out.sort(key=lambda b: (b['created_date'] or '', calc._doc_no_key(b['doc_no'])))

        def _available(b: Dict[str, Any], exclude_pay: str) -> int:
            """What is left on the bill after every draft but this payment's own."""
            own = sum(v for (pay, bill, _t), v in preview_applied.items()
                      if pay == exclude_pay and bill == b['bill_sid'])
            return b['preview_remaining'] + own

        bills_by_customer: Dict[str, List[Dict[str, Any]]] = {}
        for b in bills_out:
            if b['customer_sid']:
                bills_by_customer.setdefault(b['customer_sid'], []).append(b)
        # Store codes that may appear in cashier notes next to a bill number.
        store_codes = {b['store_code'] for b in bills_out if b.get('store_code')} | {
            p['doc_store_code'] for p in meta if p.get('doc_store_code')}
        doc_no_by_bill = {b['bill_sid']: b['doc_no'] for b in bills_out}
        for sid, b in snap_by_bill.items():
            doc_no_by_bill.setdefault(sid, b['doc_no'])

        # What earlier unmapped payments' notes already claim, by bill, so a
        # later payment naming the same bill is offered only the rest. Only
        # note-named amounts carry forward: an "oldest" fill is a guess and
        # must not starve a bill a later note names.
        claimed: Dict[str, int] = {}
        rows_out: List[Dict[str, Any]] = []
        for p in meta:
            sid = p['payment_doc_sid']
            legs, cash_amt, gift_amt = self._summarize_tender_breakdown(tender_legs.get(sid, []))
            if p.get('return_credit'):
                # The return credit came out of the account leg (counted as
                # cash/card); it is not money the payment can assign.
                cash_amt = max(0, cash_amt - int(p['return_credit']['amount']))
            my_drafts = drafts.get(sid, [])
            remake = remakes.get(sid)
            if remake:
                assign_state = 'remake'
            elif sid in conflicts_by_payment and sid not in changed_since_fail:
                assign_state = 'conflict'
            elif not my_drafts:
                assign_state = 'unmapped'
            elif not run_id or sid in changed:
                assign_state = 'draft'
            else:
                assign_state = 'calculated'
            suggestion: List[Dict[str, Any]] = []
            if assign_state == 'unmapped' and p.get('customer_sid'):
                candidates = [
                    {**b, 'available': _available(b, sid) - claimed.get(b['bill_sid'], 0)}
                    for b in bills_by_customer.get(p['customer_sid'], [])
                    if not calc.bill_after_payment(b['created_date'], p.get('payment_date'))
                ]
                suggestion = calc.suggest_allocation(
                    note=p.get('notes_lostdoc'), open_bills=candidates,
                    payment_store=p.get('doc_store_code'), store_codes=store_codes,
                    budgets=[(calc.CASH_CARD, cash_amt), (calc.GIFT_CERTIFICATE, gift_amt)]
                    if (cash_amt + gift_amt) > 0 else [(calc.CASH_CARD, p['amount'])],
                )
                for s_row in suggestion:
                    if s_row['reason'] == 'note':
                        claimed[s_row['bill_sid']] = claimed.get(s_row['bill_sid'], 0) + s_row['amount']
            if only is not None and sid != only:
                continue
            rows_out.append({
                'payment_doc_sid':             sid,
                'payment_doc_no':              p.get('payment_doc_no'),
                'payment_date':                p.get('payment_date'),
                'doc_store_code':              p.get('doc_store_code'),
                'customer_sid':                p.get('customer_sid'),
                'customer_name':               p.get('customer_name'),
                'amount':                      p['amount'],
                # 3.2.0: set when part of the Retail Pro payment was a return
                # credit already counted on its bill (see fold_returns).
                'retail_pro_amount':           p.get('retail_pro_amount', p['amount']),
                'return_credit':               p.get('return_credit'),
                'notes_lostdoc':               p.get('notes_lostdoc'),
                'ref_sale_sid':                p.get('ref_sale_sid'),
                'assign_state':                assign_state,
                'allocations': [
                    {
                        'bill_sid':        r['bill_sid'],
                        'doc_no':          doc_no_by_bill.get(r['bill_sid']),
                        'amount':          r['amount_applied'],
                        'tender_category': r['tender_category'],
                        'items':           [i['upc'] for i in r['items']] if r['items'] else None,
                        # What the preview could actually apply (less than
                        # `amount` when earlier payments already paid the bill).
                        'preview_applied': preview_applied.get(
                            (sid, r['bill_sid'], r['tender_category']), 0),
                    }
                    for r in my_drafts
                ],
                'allocated_total':             sum(r['amount_applied'] for r in my_drafts),
                'conflicts':                   conflicts_by_payment.get(sid, []) if assign_state == 'conflict' else [],
                'suggestion':                  suggestion,
                'remake_tagged_at':            remake['tagged_at'] if remake else None,
                'remake_tagged_by':            remake['tagged_by'] if remake else None,
                'tender_breakdown':            legs,
                'commission_releasing_amount': cash_amt,
                'gift_certificate_amount':     gift_amt,
            })
        rows_out.sort(key=lambda r: (r['payment_date'] or '', calc._doc_no_key(r['payment_doc_no'])))
        return {'payments': rows_out, 'bills': bills_out, 'calc': info}

    def _payment_row(self, payment_doc_sid: str) -> Optional[Dict[str, Any]]:
        try:
            view = self._payments_view(only=str(payment_doc_sid))
        except Exception as e:
            print(f'[WARN] AP payment row reload failed: {e}')
            return None
        return view['payments'][0] if view['payments'] else None

    # ------------------------------------------------------------------
    # Draft writes
    # ------------------------------------------------------------------
    @staticmethod
    def _assign_per_item(
        items_in_order: List[str], item_revenue_by_upc: Dict[str, int], amount: int,
    ) -> List[Tuple[str, int]]:
        """CR #69 priority fill: take min(item revenue, left) from each item
        in order. ValueError if the items cannot absorb the amount."""
        remaining = amount
        out: List[Tuple[str, int]] = []
        for upc in items_in_order:
            take = min(int(item_revenue_by_upc.get(upc) or 0), remaining)
            out.append((upc, take))
            remaining -= take
            if remaining == 0:
                break
        if remaining > 0:
            raise ValueError(f'amount {amount:,} exceeds combined revenue of selected items')
        return out

    def _validate_allocations(
        self, allocations: Any,
    ) -> Tuple[Optional[List[Tuple[str, int, Optional[List[str]], str]]], Optional[str]]:
        if not isinstance(allocations, list):
            return None, 'allocations must be a list'
        out: List[Tuple[str, int, Optional[List[str]], str]] = []
        seen_keys = set()
        for a in allocations:
            if not isinstance(a, dict):
                return None, 'each allocation must be an object'
            b_sid = str(a.get('bill_sid') or '')
            if not b_sid.isdigit():
                return None, f'allocation.bill_sid must be numeric; got {b_sid!r}'
            amt = a.get('amount')
            if isinstance(amt, bool) or not isinstance(amt, int) or amt <= 0:
                return None, f'allocation.amount must be a positive int; got {amt!r}'
            raw_items = a.get('items')
            if raw_items in (None, []):
                items = None
            elif isinstance(raw_items, list):
                if not all(isinstance(u, str) and u.strip() for u in raw_items):
                    return None, 'allocation.items must be a list of non-empty UPC strings'
                if len(set(raw_items)) != len(raw_items):
                    return None, 'allocation.items contains a duplicate UPC'
                items = list(raw_items)
            else:
                return None, 'allocation.items must be a list or null'
            tender = a.get('tender_category') or calc.CASH_CARD
            if tender not in self._ALLOWED_TENDER_CATEGORIES:
                return None, (f'allocation.tender_category must be one of '
                              f'{self._ALLOWED_TENDER_CATEGORIES}; got {tender!r}')
            if (b_sid, tender) in seen_keys:
                return None, 'the same bill appears twice for one tender category'
            seen_keys.add((b_sid, tender))
            out.append((b_sid, amt, items, tender))
        return out, None

    def reconcile(
        self,
        payment_doc_sid: str,
        allocations: List[Dict[str, Any]],
        created_by_user_sid: Optional[int] = None,
        by: Optional[str] = None,
        allow_other_customer: bool = False,
    ) -> Dict[str, Any]:
        """Save a payment's mapping as a draft (replaces the previous one;
        an empty list clears it).

        Payment-side checks only: the payment exists; the bills are charge
        bills of the payment's customer (unless `allow_other_customer`);
        Σ amounts ≤ payment amount; the cash/card and gift-certificate caps;
        priority items belong to the bill and can absorb the amount. Bill
        balances are NOT checked — Calculate does that, in date order.

        Returns `{success, data: {payment, changed}}`.
        """
        if not str(payment_doc_sid).isdigit():
            return {'success': False, 'error': 'payment_doc_sid must be a numeric string'}
        validated, err = self._validate_allocations(allocations)
        if err:
            return {'success': False, 'error': err}
        assert validated is not None

        payment = self.repository.get_payment_meta(str(payment_doc_sid))
        if not payment:
            return {'success': False, 'not_found': True,
                    'error': f'Payment {payment_doc_sid} not found or not a Charge receipt'}
        ledger: Optional[List[Dict[str, Any]]] = None
        carried: Dict[str, Any] = {}
        if validated:
            try:
                ledger = self.repository.fetch_ledger_events(
                    strict=True, kept_returns=self._kept_returns())
            except OracleLoadError as e:
                return {'success': False, 'error': f'Could not check the bills against Oracle ({e})'}
            # 3.2.0: only the payment's real money is assignable — a return
            # credit it carried was already counted on its bill.
            carried = calc.return_credit_by_payment(ledger).get(str(payment_doc_sid)) or {}
            if carried:
                payment = {**payment, 'amount': carried['amount']}
        total = sum(amt for _, amt, _, _ in validated)
        if total > payment['amount']:
            return {'success': False, 'error': (
                f'allocations sum ({total:,}) must not exceed payment amount ({payment["amount"]:,})')}

        if validated:
            legs = self.repository.get_tender_breakdowns([str(payment_doc_sid)]).get(str(payment_doc_sid), [])
            if legs:
                _l, cash_cap, gift_cap = self._summarize_tender_breakdown(legs)
                if carried:
                    cash_cap = max(0, cash_cap - int(carried['return_credit']['amount']))
                cash_total = sum(a for _, a, _, t in validated if t == calc.CASH_CARD)
                gift_total = sum(a for _, a, _, t in validated if t == calc.GIFT_CERTIFICATE)
                if cash_total > cash_cap:
                    return {'success': False, 'error': (
                        f'cash/card allocations sum ({cash_total:,}) must not exceed the '
                        f"payment's cash/card amount ({cash_cap:,})")}
                if gift_total > gift_cap:
                    return {'success': False, 'error': (
                        f'gift-certificate allocations sum ({gift_total:,}) must not exceed '
                        f"the payment's gift-certificate amount ({gift_cap:,})")}

            assert ledger is not None
            ledger_bills = {
                str(r['doc_sid']): r for r in ledger if int(r.get('charge_amount') or 0) > 0
            }
            for b_sid, _a, _i, _t in validated:
                bill = ledger_bills.get(b_sid)
                if bill is None:
                    return {'success': False, 'not_found': True,
                            'error': f'Bill {b_sid} is not a charge bill in the AP ledger'}
                if (not allow_other_customer and payment.get('customer_sid')
                        and bill.get('customer_sid') != payment['customer_sid']):
                    return {'success': False, 'error': (
                        f'Bill #{bill.get("doc_no")} belongs to another customer '
                        f'({bill.get("customer_name") or "?"}). Tick "other customers" to allow it.')}
                if calc.bill_after_payment(bill.get('post_date_str'), payment.get('payment_date')):
                    return {'success': False, 'error': (
                        f'Bill #{bill.get("doc_no")} was posted on {bill.get("post_date_str")}, after '
                        f'this payment ({payment.get("payment_date")}). A payment can only pay '
                        'bills posted before it.')}

        # Priority items. 3.5.0: each item takes at most what is still
        # outstanding on it after the drafts of every other payment, so two
        # payments for one item fill it once, not twice.
        to_write: List[Tuple[str, int, str, Optional[List[Tuple[str, int]]]]] = []
        priority_sids = sorted({b for b, _a, items, _t in validated if items})
        rev_by_bill: Dict[str, Dict[str, int]] = {}
        if priority_sids:
            kept = self._kept_items(priority_sids)[0]
            try:
                with self._tx() as cur:
                    for b_sid, lines in kept.items():
                        paid = self._item_paid_elsewhere(cur, b_sid, lines, str(payment_doc_sid))
                        for r in lines:
                            rev = int(r.get('revenue_with_vat') or 0)
                            rev_by_bill.setdefault(b_sid, {})[r['upc']] = max(
                                0, rev - min(paid.get(r['upc'], 0), max(0, rev)))
            except _DbUnavailable as e:
                return {'success': False, 'error': str(e)}
        for b_sid, amt, items, tender in validated:
            assigned = None
            if items:
                revs = rev_by_bill.get(b_sid, {})
                missing = [u for u in items if u not in revs]
                if missing:
                    return {'success': False, 'error': f'UPC {missing[0]!r} is not part of bill {b_sid}'}
                paid_off = [u for u in items if revs[u] <= 0]
                if paid_off:
                    return {'success': False, 'error': (
                        f'Item {paid_off[0]} is already fully paid by other payments\' '
                        'drafts and cannot be selected')}
                try:
                    assigned = self._assign_per_item(items, revs, amt)
                except ValueError:
                    return {'success': False, 'error': (
                        f'amount ({amt:,}) exceeds what is still outstanding '
                        f'({sum(revs[u] for u in items):,}) on the selected items '
                        'after the other payments\' drafts')}
            to_write.append((b_sid, amt, tender, assigned))

        try:
            with self._tx() as cur:
                store.lock_payment(cur, str(payment_doc_sid))
                if str(payment_doc_sid) in store.load_remakes(cur):
                    return {'success': False, 'error': 'This payment is tagged as a remake. Untag it first.'}
                current = store.load_drafts(cur, [str(payment_doc_sid)]).get(str(payment_doc_sid), [])
                changed = self._draft_shape(current) != self._draft_shape_from_write(to_write)
                if changed:
                    store.replace_drafts(cur, str(payment_doc_sid), to_write, created_by_user_sid)
                    store.log_change(
                        cur, kind='map' if to_write else 'unmap', by=by,
                        payment_doc_sid=str(payment_doc_sid),
                        summary=', '.join(f'{b}:{a}:{t}' for b, a, t, _ in to_write) or None,
                    )
        except _DbUnavailable as e:
            return {'success': False, 'error': str(e)}
        except Exception as e:
            return {'success': False, 'error': f'save failed: {e}'}
        return {'success': True,
                'data': {'changed': changed, 'payment': self._payment_row(str(payment_doc_sid))}}

    @staticmethod
    def _draft_shape(rows: List[Dict[str, Any]]) -> List[Tuple]:
        return sorted(
            (r['bill_sid'], int(r['amount_applied']), r['tender_category'],
             tuple((i['upc'], int(i['amount_assigned'])) for i in (r['items'] or [])))
            for r in rows
        )

    @staticmethod
    def _draft_shape_from_write(rows: List[Tuple[str, int, str, Optional[List[Tuple[str, int]]]]]) -> List[Tuple]:
        return sorted((b, int(a), t, tuple((u, int(x)) for u, x in (items or [])))
                      for b, a, t, items in rows)

    def unmatch(self, payment_doc_sid: str, by: Optional[str] = None) -> Dict[str, Any]:
        """Clear a payment's draft mapping."""
        if not str(payment_doc_sid).isdigit():
            return {'success': False, 'error': 'payment_doc_sid must be a numeric string'}
        try:
            with self._tx() as cur:
                store.lock_payment(cur, str(payment_doc_sid))
                deleted = store.delete_drafts(cur, str(payment_doc_sid))
                if deleted == 0:
                    return {'success': False, 'not_found': True,
                            'error': 'Payment has no saved mapping to clear.'}
                store.log_change(cur, kind='unmap', by=by, payment_doc_sid=str(payment_doc_sid))
        except _DbUnavailable as e:
            return {'success': False, 'error': str(e)}
        except Exception as e:
            return {'success': False, 'error': f'unmatch failed: {e}'}
        return {'success': True, 'data': {
            'payment_doc_sid': str(payment_doc_sid), 'deleted_count': deleted,
            'payment': self._payment_row(str(payment_doc_sid)),
        }}

    def tag_remake(self, payment_doc_sid: str, tagged_by: str) -> Dict[str, Any]:
        """CR #70: tag a corrective payment as remake (draft). Drops its
        mapping; Calculate skips it."""
        if not str(payment_doc_sid).isdigit():
            return {'success': False, 'error': 'payment_doc_sid must be a numeric string'}
        if not isinstance(tagged_by, str) or not tagged_by.strip():
            return {'success': False, 'error': 'tagged_by must be a non-empty string'}
        if self.repository.get_payment_meta(str(payment_doc_sid)) is None:
            return {'success': False, 'not_found': True,
                    'error': f'Payment {payment_doc_sid} not found in the Charge ledger'}
        try:
            with self._tx() as cur:
                store.lock_payment(cur, str(payment_doc_sid))
                if str(payment_doc_sid) not in store.load_remakes(cur):
                    store.delete_drafts(cur, str(payment_doc_sid))
                    store.tag_remake(cur, str(payment_doc_sid), tagged_by)
                    store.log_change(cur, kind='remake', by=tagged_by,
                                     payment_doc_sid=str(payment_doc_sid))
        except _DbUnavailable as e:
            return {'success': False, 'error': str(e)}
        except Exception as e:
            return {'success': False, 'error': f'tag-remake failed: {e}'}
        return {'success': True, 'data': self._payment_row(str(payment_doc_sid))}

    def untag_remake(self, payment_doc_sid: str, untagged_by: str) -> Dict[str, Any]:
        if not str(payment_doc_sid).isdigit():
            return {'success': False, 'error': 'payment_doc_sid must be a numeric string'}
        if not isinstance(untagged_by, str) or not untagged_by.strip():
            return {'success': False, 'error': 'untagged_by must be a non-empty string'}
        try:
            with self._tx() as cur:
                store.lock_payment(cur, str(payment_doc_sid))
                if store.untag_remake(cur, str(payment_doc_sid), untagged_by) == 0:
                    return {'success': False,
                            'error': f'Payment {payment_doc_sid} is not currently tagged as remake'}
                store.log_change(cur, kind='unremake', by=untagged_by,
                                 payment_doc_sid=str(payment_doc_sid))
        except _DbUnavailable as e:
            return {'success': False, 'error': str(e)}
        except Exception as e:
            return {'success': False, 'error': f'untag-remake failed: {e}'}
        return {'success': True, 'data': self._payment_row(str(payment_doc_sid))}

    def void_remaining(
        self, bill_sid: str, amount: Any, reason: Optional[str], voided_by: str,
    ) -> Dict[str, Any]:
        """CR #68: write off part of a bill (draft). Only checked against
        the bill's original charge here; Calculate checks it against what
        is left after payments and returns."""
        if not str(bill_sid).isdigit():
            return {'success': False, 'error': 'bill_sid must be a numeric string'}
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            return {'success': False, 'error': 'amount must be a positive int'}
        if reason is not None and not isinstance(reason, str):
            return {'success': False, 'error': 'reason must be a string or null'}
        if not isinstance(voided_by, str) or not voided_by.strip():
            return {'success': False, 'error': 'voided_by must be a non-empty string'}
        try:
            ledger = self.repository.fetch_ledger_events(
                strict=True, kept_returns=self._kept_returns())
        except OracleLoadError as e:
            return {'success': False, 'error': f'Could not check the bill against Oracle ({e})'}
        bill = next((r for r in ledger if str(r['doc_sid']) == str(bill_sid)
                     and int(r.get('charge_amount') or 0) > 0), None)
        if bill is None:
            return {'success': False, 'not_found': True,
                    'error': f'Bill {bill_sid} not found in the AP ledger'}
        original = int(bill['charge_amount'])
        try:
            with self._tx() as cur:
                store.lock_bill(cur, str(bill_sid))
                existing = sum(v['amount'] for v in store.load_voids(cur, str(bill_sid)).get(str(bill_sid), []))
                if existing + amount > original:
                    return {'success': False, 'error': (
                        f'voids ({existing + amount:,}) would exceed the bill amount ({original:,})')}
                void_id = store.insert_void(cur, str(bill_sid), amount, reason, voided_by)
                store.log_change(cur, kind='void', by=voided_by, bill_sid=str(bill_sid),
                                 summary=f'{amount}')
        except _DbUnavailable as e:
            return {'success': False, 'error': str(e)}
        except Exception as e:
            return {'success': False, 'error': f'void failed: {e}'}
        detail = self.get_bill_detail(str(bill_sid))
        return {'success': True, 'data': {
            'void_id': void_id, 'bill': detail.get('data') if detail.get('success') else None,
        }}

    def delete_void(self, bill_sid: str, void_id: str, by: str) -> Dict[str, Any]:
        """Remove a void (takes effect at the next Calculate)."""
        if not str(bill_sid).isdigit() or not str(void_id).isdigit():
            return {'success': False, 'error': 'bill_sid and void_id must be numeric'}
        try:
            with self._tx() as cur:
                store.lock_bill(cur, str(bill_sid))
                if store.delete_void(cur, str(bill_sid), str(void_id)) == 0:
                    return {'success': False, 'not_found': True,
                            'error': f'Void {void_id} not found on bill {bill_sid}'}
                store.log_change(cur, kind='unvoid', by=by, bill_sid=str(bill_sid),
                                 summary=str(void_id))
        except _DbUnavailable as e:
            return {'success': False, 'error': str(e)}
        except Exception as e:
            return {'success': False, 'error': f'delete void failed: {e}'}
        detail = self.get_bill_detail(str(bill_sid))
        return {'success': True, 'data': {'bill': detail.get('data') if detail.get('success') else None}}

    # ------------------------------------------------------------------
    # Custom item rates (kept; read-only in the 2.0.0 UI)
    # ------------------------------------------------------------------
    _HC_VENDORS_1PCT = frozenset(['ATQ', 'AQU', 'ERE', 'GEO', 'GDC', 'BDA', 'SKY', 'CHI', 'MNC', 'DAP'])
    _HC_VENDORS_2PCT = frozenset(['CGI', 'ATS', 'VIS', 'LUI', 'NAN', 'NAK', 'ROM', 'SPK', 'TED', 'BRT'])
    _SUITCASE_VENDORS = calc.SUITCASE_VENDORS
    _DISCOUNT_THRESHOLD = 0.30  # >0.30 → MD; ≤0.30 → FP
    _HEA_AS_FASHION_FROM_MONTH = '2026-04'

    @classmethod
    def _classify_item_bucket(
        cls, item: Dict[str, Any], hand_carry_upcs: set, creation_month: str,
    ) -> Optional[tuple]:
        """(revenue_type, fp_or_md) for an item, or None for suitcase.
        Bucket-only port of commission's classifier (CR #61)."""
        vendor = item.get('vendor_code')
        upc = item.get('upc')
        department = item.get('department')
        is_jewelry = item.get('is_jewelry', 0)
        category = item.get('category', '') or ''
        discount_rate = item.get('discount_rate', 0) or 0

        if upc in hand_carry_upcs:
            return ('hand_carry', None)
        if vendor in cls._SUITCASE_VENDORS:
            return None
        if department == 'HOME':
            return ('home_decor', None)
        hea_as_fashion = creation_month >= cls._HEA_AS_FASHION_FROM_MONTH
        if department == 'COSM' and vendor == 'HEA' and not hea_as_fashion:
            return ('other', None)
        if is_jewelry == 1:
            if vendor == 'VHN':
                return ('vhernier', None)
            if vendor == 'ROM' and category == 'EARRINGS':
                return ('rosa_maria', None)
            return ('jewelry', None)
        is_fp = discount_rate <= cls._DISCOUNT_THRESHOLD
        return ('fashion', 'fp' if is_fp else 'md')

    def _load_hand_carry_upcs(self) -> set:
        try:
            from app.modules.commission.repository import CommissionRepository
            return set(CommissionRepository().get_hand_carry_upcs() or [])
        except Exception as e:
            print(f'[WARN] AP hand_carry_upcs load failed; treating no items as HC: {e}')
            return set()

    def set_item_custom_rate(
        self, bill_sid: str, upc: str, custom_release_rate: Optional[float],
        set_by_user_sid: Optional[int] = None, by: Optional[str] = None,
    ) -> Dict[str, Any]:
        """UPSERT or DELETE a per-item rate override. Setting a rate on a
        legacy item (no auto rate) propagates it to the same-bucket legacy
        items of every open bill from the same month (last calculation).
        Takes effect at the next Calculate."""
        if not str(bill_sid).isdigit():
            return {'success': False, 'error': 'bill_sid must be a numeric string'}
        upc = str(upc).strip() if upc is not None else None
        if not upc:
            return {'success': False, 'error': 'upc is required'}
        if custom_release_rate is not None:
            if (isinstance(custom_release_rate, bool)
                    or not isinstance(custom_release_rate, (int, float)) or custom_release_rate < 0):
                return {'success': False, 'error': 'custom_release_rate must be a non-negative number or null'}
            if custom_release_rate > 9.99999:
                return {'success': False, 'error': 'custom_release_rate exceeds maximum (9.99999)'}

        try:
            with self._tx() as cur:
                run = store.latest_run(cur, 'success')
                snap = {b['bill_sid']: b for b in store.snap_bills(cur, run['id'])} if run else {}
                auto = store.load_auto_rates(cur, [bill_sid])
        except Exception as e:
            return {'success': False, 'error': f'set custom rate failed: {e}'}
        targeted_bill = snap.get(bill_sid)
        if targeted_bill is None:
            return {'success': False, 'not_found': True,
                    'error': f'Bill {bill_sid} is not in the last calculation'}

        targets: List[Tuple[str, str]] = [(bill_sid, upc)]
        if custom_release_rate is not None:
            items = self.repository.get_bill_items([bill_sid])
            item = next((it for it in items if it['upc'] == upc), None)
            if item is None:
                return {'success': False, 'not_found': True,
                        'error': f'Item with upc {upc} not found on bill {bill_sid}'}
            auto_row = auto.get((bill_sid, upc))
            if auto_row is None or auto_row.get('effective_rate') is None:
                targets += self._legacy_propagation_targets(targeted_bill, item, snap, (bill_sid, upc))

        try:
            with self._tx() as cur:
                if custom_release_rate is None:
                    cur.execute('DELETE FROM payable_item_custom_rates WHERE bill_sid = %s AND upc = %s',
                                (bill_sid, upc))
                else:
                    cur.executemany('''
                        INSERT INTO payable_item_custom_rates
                            (bill_sid, upc, custom_release_rate, set_by)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (bill_sid, upc) DO UPDATE SET
                            custom_release_rate = EXCLUDED.custom_release_rate,
                            set_by              = EXCLUDED.set_by,
                            set_at              = NOW()
                    ''', [(b, u, custom_release_rate, set_by_user_sid) for b, u in targets])
                for b in sorted({b for b, _ in targets}):
                    store.log_change(cur, kind='rate', by=by, bill_sid=b,
                                     summary=f'{upc}={custom_release_rate}')
        except _DbUnavailable as e:
            return {'success': False, 'error': str(e)}
        except Exception as e:
            return {'success': False, 'error': f'set custom rate failed: {e}'}

        propagated = targets[1:]
        detail = self.get_bill_detail(bill_sid)
        return {'success': True, 'data': {
            'bill': detail.get('data') if detail.get('success') else None,
            'propagated_to_bill_count': len({b for b, _ in propagated}),
            'propagated_item_count':    len(propagated),
        }}

    def _legacy_propagation_targets(
        self, targeted_bill: Dict[str, Any], targeted_item: Dict[str, Any],
        snap: Dict[str, Dict[str, Any]], exclude_key: Tuple[str, str],
    ) -> List[Tuple[str, str]]:
        hc_upcs = self._load_hand_carry_upcs()
        month = targeted_bill['post_month']
        bucket = self._classify_item_bucket(targeted_item, hand_carry_upcs=hc_upcs, creation_month=month)
        if bucket is None:
            return []
        candidates = [s for s, b in snap.items() if b['remaining'] > 0 and b['post_month'] == month]
        if not candidates:
            return []
        items = self.repository.get_bill_items(candidates)
        with self._tx() as cur:
            auto = store.load_auto_rates(cur, candidates)
        out: List[Tuple[str, str]] = []
        for it in items:
            key = (it['bill_sid'], it['upc'])
            if key == exclude_key:
                continue
            a = auto.get(key)
            if a is not None and a.get('effective_rate') is not None:
                continue
            if self._classify_item_bucket(
                it, hand_carry_upcs=hc_upcs, creation_month=snap[it['bill_sid']]['post_month'],
            ) != bucket:
                continue
            out.append(key)
        return out
