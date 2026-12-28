"""
What the Overview reads: the latest confirmed position.

- After a successful Calculate: that run's stored snapshot (`DbSnapshot`).
- Before any Calculate: a baseline computed in memory (`MemorySnapshot`)
  from confirmed facts only — every bill as recorded in Retail Pro, returns
  applied through their REF link, and NO draft mappings, voids or remakes
  (those are not confirmed until a Calculate). Nothing is written.

Both expose the same read methods with the same row shapes as the
`store.snap_*` functions, so the service reads one interface.
"""
from typing import Any, Dict, List, Optional

from . import store


class DbSnapshot:
    """A stored Calculate run."""

    baseline = False

    def __init__(self, cur, run_id: int):
        self._cur = cur
        self.run_id = run_id

    def bills(self, *, customer_sid: Optional[str] = None,
              bill_sids: Optional[List[str]] = None, open_only: bool = False) -> List[Dict[str, Any]]:
        return store.snap_bills(self._cur, self.run_id, customer_sid=customer_sid,
                                bill_sids=bill_sids, open_only=open_only)

    def applications(self, bill_sids: List[str]) -> List[Dict[str, Any]]:
        return store.snap_applications(self._cur, self.run_id, bill_sids)

    def payments(self, *, customer_sid: Optional[str] = None) -> List[Dict[str, Any]]:
        return store.snap_payments(self._cur, self.run_id, customer_sid=customer_sid)

    def customers(self) -> List[Dict[str, Any]]:
        return store.snap_customers(self._cur, self.run_id)

    def employees(self) -> List[Dict[str, Any]]:
        return store.snap_employees(self._cur, self.run_id)

    def employee_bills(self, employee_code: str) -> List[Dict[str, Any]]:
        return store.snap_employee_bills(self._cur, self.run_id, employee_code)


class MemorySnapshot:
    """An engine result held in memory, read like a stored snapshot."""

    baseline = True
    run_id = None

    def __init__(self, result: Dict[str, Any]):
        self._bills = [self._bill(b) for b in result['bills'].values()]
        self._bills.sort(key=lambda b: (b['created_date'] or '', b['doc_no'] or ''))
        self._apps = [
            {
                'seq': i, 'kind': a['kind'], 'source': a['source'], 'doc_sid': a['doc_sid'],
                'doc_no': a['doc_no'], 'date': a['date'], 'bill_sid': a['bill_sid'],
                'tender_category': a['tender_category'], 'amount': int(a['amount']),
                'items': a.get('items') or None,
                'reason': a.get('reason'), 'by': a.get('by'),
            }
            for i, a in enumerate(result['applications'])
        ]
        self._payments = sorted(
            ({
                'doc_sid': p['doc_sid'], 'doc_no': p['doc_no'], 'kind': p['kind'],
                'customer_sid': p['customer_sid'], 'customer_name': p['customer_name'],
                'date': p['date'], 'amount': int(p['amount']), 'applied': int(p['applied']),
                'unassigned': int(p['unassigned']), 'remake': bool(p['remake']),
            } for p in result['payments']),
            key=lambda p: (p['date'] or '', p['doc_no'] or ''),
        )
        self._customers = sorted(
            ({
                'customer_sid': c['customer_sid'] or None, 'customer_name': c['customer_name'],
                'owed': int(c['owed']), 'bills': int(c['bills']), 'open_bills': int(c['open_bills']),
                'oldest_age_days': int(c['oldest_age_days']),
                'last_payment_date': c['last_payment_date'], 'credit': int(c['credit']),
                'unassigned': int(c['unassigned']),
            } for c in result['customers']),
            key=lambda c: (-c['owed'], c['customer_name'] or ''),
        )
        self._employees = sorted(
            ({
                'employee_code': e['employee_code'], 'full_name': e['full_name'] or '',
                'store_code': e['store_code'] or '',
                'unpaid_sales_share': int(e['unpaid_sales_share']),
                'held_back_commission': int(e['held_back_commission']),
                'open_bills': int(e['open_bills']), 'oldest_age_days': int(e['oldest_age_days']),
                'items_missing_rate': int(e['items_missing_rate']),
            } for e in result['employees']),
            key=lambda e: (-e['unpaid_sales_share'], e['employee_code']),
        )
        self._employee_bills = [
            {
                'employee_code': e['employee_code'], 'bill_sid': e['bill_sid'],
                'unpaid_share': int(e['unpaid_share']), 'held_back': int(e['held_back']),
                'missing_rate': int(e['missing_rate']),
            }
            for e in result['employee_bills']
        ]

    @staticmethod
    def _bill(b: Dict[str, Any]) -> Dict[str, Any]:
        return {
            'bill_sid': b['bill_sid'], 'doc_no': b['doc_no'], 'store_code': b['store'],
            'customer_sid': b['customer_sid'], 'customer_name': b['customer_name'],
            'created_date': b['created_date'], 'post_month': b['post_month'],
            'original': int(b['original']), 'paid': int(b['paid']), 'returned': int(b['returned']),
            'voided': int(b['voided']), 'remaining': int(b['remaining']), 'status': b['status'],
            'last_payment_date': b['last_payment_date'],
            'sale_total_amt': int(b.get('sale_total_amt') or 0),
            'retail_pro_original': int(b.get('retail_pro_original', b['original'])),
            'item_returns': list(b.get('item_returns') or []),
            'exchange_of': b.get('exchange_of'),
        }

    def bills(self, *, customer_sid: Optional[str] = None,
              bill_sids: Optional[List[str]] = None, open_only: bool = False) -> List[Dict[str, Any]]:
        wanted = set(bill_sids) if bill_sids is not None else None
        return [
            b for b in self._bills
            if (customer_sid is None or b['customer_sid'] == customer_sid)
            and (wanted is None or b['bill_sid'] in wanted)
            and (not open_only or b['remaining'] > 0)
        ]

    def applications(self, bill_sids: List[str]) -> List[Dict[str, Any]]:
        wanted = set(bill_sids)
        return [a for a in self._apps if a['bill_sid'] in wanted]

    def payments(self, *, customer_sid: Optional[str] = None) -> List[Dict[str, Any]]:
        return [p for p in self._payments if customer_sid is None or p['customer_sid'] == customer_sid]

    def customers(self) -> List[Dict[str, Any]]:
        return list(self._customers)

    def employees(self) -> List[Dict[str, Any]]:
        return list(self._employees)

    def employee_bills(self, employee_code: str) -> List[Dict[str, Any]]:
        return [
            {k: v for k, v in e.items() if k != 'employee_code'}
            for e in self._employee_bills if e['employee_code'] == employee_code
        ]
