"""
Unit tests for the v3.0.0 Calculate engine (`calculation.py`) — pure, no DB.
"""
from datetime import date

import pytest

from app.modules.account_payable import calculation as calc

TODAY = date(2026, 12, 17)
M = 1_000_000


# ----------------------------------------------------------------------
# Ledger row builders (ORACLE_ALL_CHARGE_LEDGER shape)
# ----------------------------------------------------------------------

def _row(sid, no, cust, charge, d, receipt_type=0, ref=None, name='Alice', note=None):
    return {
        'doc_sid': sid, 'doc_no': no, 'doc_store_code': 'RWD',
        'customer_sid': cust, 'customer_name': name, 'charge_amount': charge,
        'post_date_str': d, 'post_month': d[:7], 'ref_sale_sid': ref,
        'receipt_type': receipt_type, 'sale_total_amt': max(charge, 0),
        'notes_lostdoc': note,
    }


def bill(sid, no, amount, d, cust='C1', **kw):
    return _row(sid, no, cust, amount, d, **kw)


def pay(sid, no, amount, d, cust='C1', ref=None, **kw):
    return _row(sid, no, cust, -amount, d, receipt_type=0, ref=ref, **kw)


def ret(sid, no, amount, d, ref, cust='C1', **kw):
    return _row(sid, no, cust, -amount, d, receipt_type=1, ref=ref, **kw)


def draft(bill_sid, amount, tender='cash_card', items=None):
    return {'bill_sid': bill_sid, 'amount_applied': amount,
            'tender_category': tender, 'items': items}


def line(bill_sid, upc, revenue, emp='E1', qty=1, vendor='ABC', name='Emp One', store='RWD'):
    return {'bill_sid': bill_sid, 'upc': upc, 'revenue_with_vat': revenue, 'qty': qty,
            'vendor_code': vendor, 'employee_code': emp, 'employee_name': name,
            'employee_store_code': store}


def rate(rtype='fashion', fp='fp', r=0.02):
    return {'revenue_type': rtype, 'fp_or_md': fp, 'effective_rate': r}


def run(ledger, drafts=None, voids=None, remakes=(), items=(), return_items=(),
        auto=None, custom=None, **kw):
    return calc.calculate(
        ledger_rows=ledger, drafts=drafts or {}, voids=voids or {}, remakes=remakes,
        bill_items=list(items), return_items=list(return_items),
        auto_rates=auto or {}, custom_rates=custom or {}, today=TODAY, **kw,
    )


# ----------------------------------------------------------------------
# Date order
# ----------------------------------------------------------------------

class TestDateOrder:

    def test_users_example_later_payment_cannot_apply(self):
        """Bill 50M. The 50M payment (earlier) and the 20M payment (later)
        are both mapped to it. The earlier one takes the bill; the later
        one is a conflict, whatever order they were saved in."""
        ledger = [
            bill('B1', '100', 50 * M, '2026-10-01'),
            pay('P50', '200', 50 * M, '2026-10-05'),
            pay('P20', '201', 20 * M, '2026-10-10'),
        ]
        out = run(ledger, drafts={'P20': [draft('B1', 20 * M)], 'P50': [draft('B1', 50 * M)]})
        assert out['status'] == 'conflict'
        assert len(out['conflicts']) == 1
        c = out['conflicts'][0]
        assert c['kind'] == calc.CONFLICT_NOT_APPLIED
        assert c['payment_doc_sid'] == 'P20'
        assert (c['wanted'], c['applied']) == (20 * M, 0)
        assert c['doc_no'] == '100'
        assert 'already cover' in c['reason']

    def test_earlier_payment_applies_first(self):
        ledger = [
            bill('X', '1', 10 * M, '2026-11-01'),
            pay('B', '3', 7 * M, '2026-11-05'),
            pay('A', '2', 8 * M, '2026-11-01'),
        ]
        out = run(ledger, drafts={'B': [draft('X', 2 * M)], 'A': [draft('X', 8 * M)]})
        assert out['status'] == 'success'
        apps = [(a['doc_sid'], a['amount']) for a in out['applications']]
        assert apps == [('A', 8 * M), ('B', 2 * M)]
        assert out['bills']['X']['remaining'] == 0
        assert out['bills']['X']['status'] == 'fully_paid'
        b = next(p for p in out['payments'] if p['doc_sid'] == 'B')
        assert (b['applied'], b['unassigned']) == (2 * M, 5 * M)

    def test_same_day_orders_by_doc_number(self):
        ledger = [
            bill('X', '1', 5 * M, '2026-11-01'),
            pay('P10', '10', 5 * M, '2026-11-02'),
            pay('P9', '9', 5 * M, '2026-11-02'),
        ]
        out = run(ledger, drafts={'P9': [draft('X', 5 * M)], 'P10': [draft('X', 5 * M)]})
        assert out['status'] == 'conflict'
        assert out['conflicts'][0]['payment_doc_sid'] == 'P10'

    def test_full_timestamp_beats_doc_number(self):
        r1 = pay('LATE', '1', 5 * M, '2026-11-02')
        r1['post_date'] = '2026-11-02 18:00:00'
        r2 = pay('EARLY', '2', 5 * M, '2026-11-02')
        r2['post_date'] = '2026-11-02 09:00:00'
        out = run([bill('X', '1', 5 * M, '2026-11-01'), r1, r2],
                  drafts={'LATE': [draft('X', 5 * M)], 'EARLY': [draft('X', 5 * M)]})
        assert out['conflicts'][0]['payment_doc_sid'] == 'LATE'

    def test_payment_cannot_pay_a_later_bill(self):
        # 3.4.0 (user rule): a bill must be posted on or before the payment.
        out = run([pay('P', '1', 3 * M, '2026-01-01'), bill('B', '2', 3 * M, '2026-02-01')],
                  drafts={'P': [draft('B', 3 * M)]})
        assert out['status'] == 'conflict'
        c = out['conflicts'][0]
        assert (c['kind'], c['doc_no'], c['wanted'], c['applied']) == (
            calc.CONFLICT_BILL_AFTER_PAYMENT, '2', 3 * M, 0)

    def test_same_day_bill_is_fine(self):
        out = run([bill('B', '2', 3 * M, '2026-01-01'), pay('P', '1', 3 * M, '2026-01-01')],
                  drafts={'P': [draft('B', 3 * M)]})
        assert out['status'] == 'success'
        assert out['bills']['B']['remaining'] == 0

    def test_preview_skips_a_later_bill(self):
        out = run([pay('P', '1', 3 * M, '2026-01-01'), bill('B', '2', 3 * M, '2026-02-01')],
                  drafts={'P': [draft('B', 3 * M)]}, stop_on_conflict=False)
        assert out['bills']['B']['remaining'] == 3 * M


class TestConflicts:

    def test_unknown_bill(self):
        out = run([pay('P', '1', 3 * M, '2026-01-01')], drafts={'P': [draft('NOPE', 3 * M)]})
        assert out['status'] == 'conflict'
        assert out['conflicts'][0]['kind'] == calc.CONFLICT_UNKNOWN_BILL

    def test_void_larger_than_what_is_left(self):
        ledger = [bill('B', '1', 10 * M, '2026-01-01'), pay('P', '2', 8 * M, '2026-01-05')]
        out = run(ledger, drafts={'P': [draft('B', 8 * M)]},
                  voids={'B': [{'void_id': '7', 'amount': 3 * M}]})
        assert out['status'] == 'conflict'
        c = out['conflicts'][0]
        assert c['kind'] == calc.CONFLICT_VOID_EXCEEDS
        assert c['void_id'] == '7'
        assert '2,000,000' in c['reason']

    def test_void_on_unknown_bill(self):
        out = run([bill('B', '1', 1 * M, '2026-01-01')],
                  voids={'Z': [{'void_id': '1', 'amount': 5}]})
        assert out['conflicts'][0]['kind'] == calc.CONFLICT_VOID_UNKNOWN_BILL

    def test_ref_link_blocked_by_earlier_payment(self):
        ledger = [
            bill('B', '1', 5 * M, '2026-01-01'),
            pay('P1', '2', 5 * M, '2026-01-02'),
            pay('P2', '3', 5 * M, '2026-01-03', ref='B'),
        ]
        out = run(ledger, drafts={'P1': [draft('B', 5 * M)]})
        assert out['status'] == 'conflict'
        assert out['conflicts'][0]['kind'] == calc.CONFLICT_REF_BLOCKED
        assert out['conflicts'][0]['payment_doc_sid'] == 'P2'

    def test_stop_on_conflict_false_computes_the_rest(self):
        ledger = [
            bill('B1', '100', 50 * M, '2026-10-01'),
            pay('P50', '200', 50 * M, '2026-10-05'),
            pay('P20', '201', 20 * M, '2026-10-10'),
        ]
        out = run(ledger, drafts={'P20': [draft('B1', 20 * M)], 'P50': [draft('B1', 50 * M)]},
                  stop_on_conflict=False)
        assert out['status'] == 'success'
        assert len(out['conflicts']) == 1
        assert out['bills']['B1']['remaining'] == 0
        assert out['summary']['conflicts'] == 1

    def test_unmapped_payment_is_not_a_conflict(self):
        out = run([bill('B', '1', 5 * M, '2026-01-01'), pay('P', '2', 5 * M, '2026-01-02')])
        assert out['status'] == 'success'
        assert out['bills']['B']['remaining'] == 5 * M
        assert out['customers'][0]['unassigned'] == 5 * M


# ----------------------------------------------------------------------
# Returns, voids, remakes, gift certificates
# ----------------------------------------------------------------------

class TestReturnsVoidsRemakes:

    def test_return_is_a_credit_on_its_bill(self):
        out = run([bill('B', '1', 10 * M, '2026-01-01'), ret('R', '2', 3 * M, '2026-01-03', ref='B')])
        b = out['bills']['B']
        assert (b['returned'], b['paid'], b['remaining'], b['status']) == (3 * M, 0, 7 * M, 'partial')
        assert out['applications'][0]['kind'] == 'return'

    def test_return_releases_no_commission(self):
        ledger = [bill('B', '1', 11 * M, '2026-01-01'), ret('R', '2', 11 * M, '2026-01-03', ref='B')]
        out = run(ledger, items=[line('B', 'U1', 11 * M)], auto={('B', 'U1'): rate()},
                  return_items=[{**line('R', 'U1', -11 * M), 'qty': -1}])
        assert out['release'] == []
        assert out['bills']['B']['remaining'] == 0

    def test_return_on_a_paid_bill_becomes_customer_credit(self):
        ledger = [
            bill('B', '1', 5 * M, '2026-01-01'),
            pay('P', '2', 5 * M, '2026-01-02'),
            ret('R', '3', 2 * M, '2026-01-05', ref='B'),
        ]
        out = run(ledger, drafts={'P': [draft('B', 5 * M)]})
        assert out['status'] == 'success'
        assert out['customers'][0]['credit'] == 2 * M
        assert out['summary']['customer_credit'] == 2 * M

    def test_return_without_known_bill_is_credit(self):
        out = run([bill('B', '1', 5 * M, '2026-01-01'), ret('R', '2', 1 * M, '2026-01-02', ref='X')])
        assert out['customers'][0]['credit'] == 1 * M

    def test_paying_the_rest_after_a_return_releases_only_kept_items(self):
        """Bill: two 5.5M items (11M). One returned. Paying the remaining
        5.5M releases the kept item's full commission, nothing for the
        returned one."""
        ledger = [
            bill('B', '1', 11 * M, '2026-01-01'),
            ret('R', '2', 5_500_000, '2026-01-02', ref='B'),
            pay('P', '3', 5_500_000, '2026-02-10'),
        ]
        out = run(
            ledger, drafts={'P': [draft('B', 5_500_000)]},
            items=[line('B', 'KEEP', 5_500_000), line('B', 'BACK', 5_500_000)],
            return_items=[{**line('R', 'BACK', -5_500_000), 'qty': -1}],
            auto={('B', 'KEEP'): rate(r=0.02), ('B', 'BACK'): rate(r=0.02)},
        )
        assert out['release'] == [
            {'employee_code': 'E1', 'month': '2026-02', 'category': 'fashion_fp', 'amount': 100_000},
        ]

    def test_voids_apply_after_payments(self):
        ledger = [bill('B', '1', 10 * M, '2026-01-01'), pay('P', '2', 8 * M, '2026-01-05')]
        out = run(ledger, drafts={'P': [draft('B', 8 * M)]},
                  voids={'B': [{'void_id': '1', 'amount': 2 * M, 'reason': 'VIP', 'voided_by': 'x'}]})
        b = out['bills']['B']
        assert (b['paid'], b['voided'], b['remaining'], b['status']) == (8 * M, 2 * M, 0, 'fully_paid')
        void_app = out['applications'][-1]
        assert (void_app['kind'], void_app['doc_sid'], void_app['reason']) == ('void', '1', 'VIP')

    def test_remake_is_skipped(self):
        ledger = [bill('B', '1', 5 * M, '2026-01-01'), pay('P', '2', 5 * M, '2026-01-02')]
        out = run(ledger, drafts={'P': [draft('B', 5 * M)]}, remakes=['P'])
        assert out['status'] == 'success'
        assert out['bills']['B']['remaining'] == 5 * M
        p = out['payments'][0]
        assert (p['remake'], p['applied'], p['unassigned']) == (True, 0, 0)
        assert out['customers'][0]['unassigned'] == 0

    def test_gift_certificate_clears_but_releases_nothing(self):
        ledger = [bill('B', '1', 11 * M, '2026-01-01'), pay('P', '2', 11 * M, '2026-02-01')]
        out = run(ledger, drafts={'P': [draft('B', 11 * M, tender='gift_certificate')]},
                  items=[line('B', 'U', 11 * M)], auto={('B', 'U'): rate()})
        assert out['bills']['B']['remaining'] == 0
        assert out['release'] == []


# ----------------------------------------------------------------------
# Release maths
# ----------------------------------------------------------------------

class TestRelease:

    def _paid(self, amount, items, auto, custom=None, draft_items=None):
        ledger = [bill('B', '1', 11 * M, '2026-01-01'), pay('P', '2', amount, '2026-03-15')]
        return run(ledger, drafts={'P': [draft('B', amount, items=draft_items)]},
                   items=items, auto=auto, custom=custom)

    def test_proportional(self):
        out = self._paid(5_500_000, [line('B', 'U', 11 * M)], {('B', 'U'): rate(r=0.02)})
        # 11M / 1.1 × 2% × 0.5
        assert out['release'] == [
            {'employee_code': 'E1', 'month': '2026-03', 'category': 'fashion_fp', 'amount': 100_000},
        ]

    def test_custom_rate_overrides_auto(self):
        out = self._paid(11 * M, [line('B', 'U', 11 * M)], {('B', 'U'): rate(r=0.02)},
                         custom={('B', 'U'): 0.05})
        assert out['release'][0]['amount'] == 500_000

    def test_hand_carry_uses_revenue_with_vat(self):
        out = self._paid(11 * M, [line('B', 'U', 11 * M)], {('B', 'U'): rate('hand_carry', None, 0.01)})
        assert out['release'][0] == {'employee_code': 'E1', 'month': '2026-03',
                                     'category': 'hand_carry', 'amount': 110_000}

    def test_suitcase_is_flat_per_qty(self):
        out = self._paid(11 * M, [line('B', 'S', 11 * M, vendor='TVL', qty=2)], {})
        assert out['release'][0]['category'] == 'suitcase'
        assert out['release'][0]['amount'] == 1_000_000

    def test_missing_rate_releases_nothing_and_is_counted(self):
        out = self._paid(11 * M, [line('B', 'U', 11 * M)], {})
        assert out['release'] == []
        assert out['summary']['missing_release_lines'] == 1

    def test_priority_items_release_only_listed_items(self):
        items = [line('B', 'A', 5_500_000, emp='E1'), line('B', 'B', 5_500_000, emp='E2')]
        auto = {('B', 'A'): rate(r=0.02), ('B', 'B'): rate(r=0.02)}
        out = self._paid(5_500_000, items, auto,
                         draft_items=[{'upc': 'B', 'amount_assigned': 5_500_000}])
        assert [(r['employee_code'], r['amount']) for r in out['release']] == [('E2', 100_000)]

    def test_release_month_is_the_payment_month(self):
        ledger = [bill('B', '1', 11 * M, '2026-01-01'),
                  pay('P1', '2', 5_500_000, '2026-02-01'), pay('P2', '3', 5_500_000, '2026-04-01')]
        out = run(ledger, drafts={'P1': [draft('B', 5_500_000)], 'P2': [draft('B', 5_500_000)]},
                  items=[line('B', 'U', 11 * M)], auto={('B', 'U'): rate()})
        assert [(r['month'], r['amount']) for r in out['release']] == [('2026-02', 100_000), ('2026-04', 100_000)]
        assert calc.released_for_month(out['release'], 2026, 4) == {'E1': {'fashion_fp': 100_000}}
        assert calc.released_for_month(out['release'], 2026, 3) == {}

    def test_default_payment_skips_item_already_fully_paid(self):
        # 3.6.0: P1 pays item A in full by priority; P2 has no items picked,
        # so all of it goes to B — E1 (item A) gets nothing more from P2.
        ledger = [bill('B', '1', 11 * M, '2026-01-01'),
                  pay('P1', '2', 5_500_000, '2026-02-01'), pay('P2', '3', 5_500_000, '2026-04-01')]
        items = [line('B', 'A', 5_500_000, emp='E1'), line('B', 'B', 5_500_000, emp='E2')]
        auto = {('B', 'A'): rate(r=0.02), ('B', 'B'): rate(r=0.02)}
        out = run(ledger, drafts={
            'P1': [draft('B', 5_500_000, items=[{'upc': 'A', 'amount_assigned': 5_500_000}])],
            'P2': [draft('B', 5_500_000)],
        }, items=items, auto=auto)
        assert [(r['employee_code'], r['month'], r['amount']) for r in out['release']] == [
            ('E1', '2026-02', 100_000), ('E2', '2026-04', 100_000)]

    def test_default_payment_is_unchanged_without_priority_rows(self):
        items = [line('B', 'A', 6_600_000, emp='E1'), line('B', 'B', 4_400_000, emp='E2')]
        auto = {('B', 'A'): rate(r=0.02), ('B', 'B'): rate(r=0.02)}
        out = self._paid(5_500_000, items, auto)
        # half of each item, as before 3.6.0
        assert [(r['employee_code'], r['amount']) for r in out['release']] == [
            ('E1', 60_000), ('E2', 40_000)]


class TestItemCoverage:

    def test_priority_first_then_default_over_what_is_open(self):
        covs = calc.item_coverage({'A': 6 * M, 'B': 4 * M}, 10 * M, [
            {'amount': 1 * M, 'items': None},
            {'amount': 6 * M, 'items': [{'upc': 'A', 'amount_assigned': 6 * M}]},
        ])
        assert covs[1] == {'A': 6 * M}
        assert covs[0] == {'B': 1 * M}           # A is fully paid: none of it

    def test_all_items_paid_leaves_default_row_nothing(self):
        covs = calc.item_coverage({'A': 2 * M}, 2 * M, [
            {'amount': 2 * M, 'items': [{'upc': 'A', 'amount_assigned': 2 * M}]},
            {'amount': 1 * M, 'items': None},
        ])
        assert covs[1] == {}

    def test_default_rows_scale_by_charge_when_bill_was_partly_charged(self):
        # 10M of items, only 5M went on account: paying 5M covers everything.
        covs = calc.item_coverage({'A': 6 * M, 'B': 4 * M}, 5 * M,
                                  [{'amount': 5 * M, 'items': None}])
        assert covs[0] == {'A': 6 * M, 'B': 4 * M}


# ----------------------------------------------------------------------
# Employees and customers
# ----------------------------------------------------------------------

class TestEmployeesAndCustomers:

    def test_unpaid_share_and_held_back(self):
        ledger = [bill('B', '1', 11 * M, '2026-12-01'), pay('P', '2', 5_500_000, '2026-12-05')]
        out = run(ledger, drafts={'P': [draft('B', 5_500_000)]},
                  items=[line('B', 'A', 8_800_000, emp='E1'), line('B', 'B', 2_200_000, emp='E2')],
                  auto={('B', 'A'): rate(r=0.02)})
        by = {e['employee_code']: e for e in out['employees']}
        # Remaining 5.5M split 80/20 by revenue.
        assert by['E1']['unpaid_sales_share'] == 4_400_000
        assert by['E2']['unpaid_sales_share'] == 1_100_000
        # E1: 8.8M / 1.1 × 2% × 0.5 unpaid
        assert by['E1']['held_back_commission'] == 80_000
        assert by['E2']['items_missing_rate'] == 1
        assert by['E1']['open_bills'] == 1
        assert by['E1']['oldest_age_days'] == 16
        assert {e['employee_code'] for e in out['employee_bills']} == {'E1', 'E2'}

    def test_paid_bills_have_no_employee_rows(self):
        ledger = [bill('B', '1', 1 * M, '2026-12-01'), pay('P', '2', 1 * M, '2026-12-05')]
        out = run(ledger, drafts={'P': [draft('B', 1 * M)]}, items=[line('B', 'A', 1 * M)])
        assert out['employees'] == []

    def test_customer_rollup(self):
        ledger = [
            bill('B1', '1', 5 * M, '2026-10-01', cust='C1', name='Alice'),
            bill('B2', '2', 3 * M, '2026-11-01', cust='C1', name='Alice'),
            bill('B3', '3', 9 * M, '2026-11-01', cust='C2', name='Bob'),
            pay('P', '4', 6 * M, '2026-11-20', cust='C1', name='Alice'),
        ]
        out = run(ledger, drafts={'P': [draft('B1', 5 * M)]})
        c1 = next(c for c in out['customers'] if c['customer_sid'] == 'C1')
        assert (c1['owed'], c1['open_bills'], c1['bills'], c1['unassigned']) == (3 * M, 1, 2, 1 * M)
        assert c1['last_payment_date'] == '2026-11-20'
        assert out['customers'][0]['customer_sid'] == 'C2'   # most owed first
        assert out['summary']['total_owed'] == 12 * M
        assert out['summary']['customers_owing'] == 2


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------

class TestNetBillItems:

    def test_matches_upc_and_employee_first(self):
        items = [line('B', 'U', 1 * M, emp='E1'), line('B', 'U', 1 * M, emp='E2')]
        back = [{**line('R', 'U', -1 * M, emp='E2'), 'qty': -1}]
        out = calc.net_bill_items(items, back, {'R': 'B'})['B']
        assert [(ln['employee_code'], ln['net_revenue'], ln['net_qty']) for ln in out] == [
            ('E1', 1 * M, 1), ('E2', 0, 0)]

    def test_falls_back_to_upc(self):
        out = calc.net_bill_items([line('B', 'U', 2 * M, emp='E1')],
                                  [{**line('R', 'U', -1 * M, emp='E9'), 'qty': -1}], {'R': 'B'})['B']
        assert out[0]['net_revenue'] == 1 * M

    def test_unmapped_return_is_ignored(self):
        out = calc.net_bill_items([line('B', 'U', 2 * M)], [line('R', 'U', -1 * M)], {})['B']
        assert out[0]['net_revenue'] == 2 * M


class TestSuggestions:

    BILLS = [
        {'bill_sid': 'B1', 'doc_no': '1001', 'created_date': '2026-01-01', 'available': 5 * M},
        {'bill_sid': 'B2', 'doc_no': '1002', 'created_date': '2026-02-01', 'available': 5 * M},
        {'bill_sid': 'B3', 'doc_no': '1003', 'created_date': '2026-03-01', 'available': 5 * M},
    ]

    def test_note_first_then_oldest(self):
        out = calc.suggest_allocation(note='tra no HD 1003', open_bills=self.BILLS,
                                      budgets=[('cash_card', 7 * M)])
        assert [(s['bill_sid'], s['amount'], s['reason']) for s in out] == [
            ('B3', 5 * M, 'note'), ('B1', 2 * M, 'oldest')]

    def test_respects_availability_and_splits_tenders(self):
        bills = [{**self.BILLS[0], 'available': 3 * M}, {**self.BILLS[1], 'available': 0}]
        out = calc.suggest_allocation(note=None, open_bills=bills,
                                      budgets=[('cash_card', 2 * M), ('gift_certificate', 2 * M)])
        assert [(s['bill_sid'], s['amount'], s['tender_category']) for s in out] == [
            ('B1', 2 * M, 'cash_card'), ('B1', 1 * M, 'gift_certificate')]

    # Bill numbers repeat across stores: #1001 at RWD and at RWT, same customer.
    TWO_STORES = [
        {'bill_sid': 'D1', 'doc_no': '1001', 'store_code': 'RWD', 'created_date': '2026-01-01', 'available': 5 * M},
        {'bill_sid': 'T1', 'doc_no': '1001', 'store_code': 'RWT', 'created_date': '2026-02-01', 'available': 5 * M},
        {'bill_sid': 'T2', 'doc_no': '1002', 'store_code': 'RWT', 'created_date': '2026-03-01', 'available': 5 * M},
    ]
    STORES = {'RWD', 'RWT', 'TVL'}

    def _first(self, note, payment_store=None):
        out = calc.suggest_allocation(note=note, open_bills=self.TWO_STORES, budgets=[('cash_card', 3 * M)],
                                      payment_store=payment_store, store_codes=self.STORES)
        return (out[0]['bill_sid'], out[0]['reason'])

    @pytest.mark.parametrize('note', ['RWT 1001', 'rwt-1001', 'tt hd RWT#1001', '1001 RWT', '1001/rwt'])
    def test_store_written_in_the_note_wins(self, note):
        assert self._first(note, payment_store='RWD') == ('T1', 'note')

    def test_payment_store_breaks_the_tie(self):
        assert self._first('tra 1001', payment_store='RWT') == ('T1', 'note')
        assert self._first('tra 1001', payment_store='RWD') == ('D1', 'note')

    def test_still_ambiguous_names_neither(self):
        # Payment from a third store, no store in the note → oldest-first, user picks.
        assert self._first('tra 1001', payment_store='TVL') == ('D1', 'oldest')

    def test_unique_number_ignores_stores(self):
        assert self._first('tra 1002', payment_store='RWD') == ('T2', 'note')

    def test_unknown_store_hint_is_ignored(self):
        # "HD" is not a store; the payment's store decides.
        assert self._first('HD 1001', payment_store='RWT') == ('T1', 'note')

    def test_hint_for_a_store_without_that_number_falls_back(self):
        assert self._first('TVL 1001', payment_store='RWD') == ('D1', 'note')

    def test_bill_refs_in_note(self):
        assert calc.bill_refs_in_note('RWT 1001, 1002 rwd & HD 1003 / 1001 RWT', self.STORES) == [
            ('1001', 'RWT'), ('1002', 'RWD'), ('1003', None)]
        assert calc.bill_refs_in_note(None, self.STORES) == []
        assert calc.bill_refs_in_note('RWTX 1001', self.STORES) == [('1001', None)]

    def test_several_bills_in_one_note_are_all_suggested_in_note_order(self):
        bills = [{**b, 'available': 5 * M} for b in self.BILLS]
        for note in ['CLEAR CONG NO BILL #1003,1001', 'bill #1003 +#1001', '1003 & 1001', '1003 VA 1 PHAN BILL #1001']:
            out = calc.suggest_allocation(note=note, open_bills=bills, budgets=[('cash_card', 8 * M)])
            assert [(s['bill_sid'], s['amount'], s['reason']) for s in out] == [
                ('B3', 5 * M, 'note'), ('B1', 3 * M, 'note')], note

    @pytest.mark.parametrize('note', [
        'TT 17.325.000 VND',            # amount with thousand groups
        'TT 200,000,000 VND',
        'lam lai bill (29/12/2024)',    # date
        'ngay 12/5',
        'CK VCB 3952', 'CK VCB3952', 'MB 9999', 'STK: 1001',  # bank accounts
    ])
    def test_amounts_dates_and_bank_accounts_are_not_bill_numbers(self, note):
        assert calc.bill_refs_in_note(note) == []

    def test_bill_numbers_survive_next_to_amounts_and_dates(self):
        note = 'CLEAR BILL # 2561,2570, 2603 VA 1 PHAN BILL # 2642 : 200,000,000 VND (12/5)\nVCB 3952'
        assert [n for n, _ in calc.bill_refs_in_note(note)] == ['2561', '2570', '2603', '2642']
        assert [n for n, _ in calc.bill_refs_in_note('BILL #3160/3168')] == ['3160', '3168']

    def test_doc_numbers_in_note(self):
        assert calc.doc_numbers_in_note('HD 1003, 1003 & 98 / 12345') == ['1003', '12345']
        assert calc.doc_numbers_in_note(None) == []


@pytest.mark.parametrize('original,remaining,status', [
    (10, 10, 'open'), (10, 4, 'partial'), (10, 0, 'fully_paid'),
])
def test_bill_status(original, remaining, status):
    assert calc.bill_status(original, remaining) == status


# ----------------------------------------------------------------------
# 3.3.0 — returned items leave their bill; an exchange is its own bill
# ----------------------------------------------------------------------

def ref_doc(sid, no, ref, d, *, returned=0, sold=0, account_net=0, charge_net=0,
            other=0, cust='C1', return_lines=None):
    return {'doc_sid': sid, 'doc_no': no, 'doc_store_code': 'RWD', 'customer_sid': cust,
            'customer_name': 'Alice', 'post_date': None, 'post_date_str': d, 'post_month': d[:7],
            'ref_sale_sid': ref, 'notes_lostdoc': None, 'account_net': account_net,
            'charge_legs': 1 if charge_net else 0, 'charge_net': charge_net,
            'return_lines': (1 if returned else 0) if return_lines is None else return_lines,
            'returned_value': returned, 'sold_value': sold, 'other_tenders': other}


def funded(row, amount):
    return {**row, 'account_funded': amount}


def by_sid(rows):
    return {r['doc_sid']: r for r in rows}


class TestFoldReturns:
    """Customer F: bill #1144 590,403,200 (18/11/2024). Exchange #1175
    (25/11) returned 3 items worth 141,235,150 and took 2 new ones worth
    61,771,500; Retail Pro put the net 79,463,650 in her account. #1306
    (26/12) paid 590,403,200 from the account (79.46M of it that credit).
    User (2026-12-18): #1144 keeps only the kept items, #1175 is its own
    bill for the 2 new items, and #1306 is worth 510,939,550."""

    def _exchange_case(self):
        ledger = [
            bill('B', '1144', 590_403_200, '2024-11-18'),
            funded(pay('P', '1306', 590_403_200, '2024-12-26'), 590_403_200),
        ]
        refs = [ref_doc('X', '1175', 'B', '2024-11-25', returned=141_235_150,
                        sold=61_771_500, account_net=-79_463_650, return_lines=3)]
        return calc.fold_returns(ledger, refs)

    def test_two_bills_kept_items_and_new_items(self):
        rows = by_sid(self._exchange_case())
        b, x, p = rows['B'], rows['X'], rows['P']
        assert (b['charge_amount'], b['retail_pro_charge']) == (449_168_050, 590_403_200)
        assert b['item_returns'] == [{'doc_sid': 'X', 'doc_no': '1175', 'date': '2024-11-25',
                                      'value': 141_235_150, 'amount': 141_235_150}]
        assert (x['charge_amount'], x['retail_pro_charge'], x['receipt_type']) == (61_771_500, 0, 0)
        assert x['exchange_of'] == {'bill_sid': 'B', 'doc_no': '1144'}
        assert (p['charge_amount'], p['retail_pro_charge']) == (-510_939_550, -590_403_200)
        assert p['return_credit'] == {'amount': 79_463_650, 'returns': [
            {'doc_sid': 'X', 'doc_no': '1175', 'date': '2024-11-25', 'bill_sid': 'B', 'amount': 79_463_650}]}

    def test_the_payment_clears_both_bills(self):
        out = run(self._exchange_case(),
                  drafts={'P': [draft('B', 449_168_050), draft('X', 61_771_500)]})
        assert out['status'] == 'success'
        assert {k: (b['original'], b['remaining']) for k, b in out['bills'].items()} == {
            'B': (449_168_050, 0), 'X': (61_771_500, 0)}
        assert out['bills']['B']['retail_pro_original'] == 590_403_200
        assert out['summary']['total_owed'] == 0

    def test_the_old_full_mapping_does_not_fit(self):
        out = run(self._exchange_case(), drafts={'P': [draft('B', 590_403_200)]})
        assert out['status'] == 'conflict'

    # 3.7.0 — a bill paid in full, then one item (9,000,000) returned months
    # later into the customer's account. By default the return leaves the bill
    # (latest status); marked by hand as returned after payment, the bill keeps it.
    def _late_return(self, kept):
        ledger = [bill('B', '1000', 80_000_000, '2025-09-06'),
                  pay('P', '1001', 80_000_000, '2025-09-26'),
                  funded(pay('Q', '1003', 9_000_000, '2026-02-01'), 9_000_000)]
        refs = [ref_doc('R', '1002', 'B', '2025-12-31', returned=9_000_000,
                        account_net=-9_000_000)]
        return by_sid(calc.fold_returns(ledger, refs, kept_returns=kept))

    def test_by_default_a_late_return_still_leaves_the_bill(self):
        rows = self._late_return(None)
        assert rows['B']['charge_amount'] == 71_000_000
        # its account credit is debt reduction: a later account payment loses it
        assert rows['Q']['charge_amount'] == 0

    def test_a_return_marked_after_payment_stays_on_the_bill(self):
        rows = self._late_return({'R'})
        assert rows['B']['charge_amount'] == 80_000_000
        assert 'item_returns' not in rows['B']
        # the account credit is real money: spending it later counts in full
        assert rows['Q']['charge_amount'] == -9_000_000
        out = run(list(rows.values()), drafts={'P': [draft('B', 80_000_000)]})
        assert out['status'] == 'success'
        assert (out['bills']['B']['original'], out['bills']['B']['remaining']) == (80_000_000, 0)

    def test_pure_return_credited_to_charge_shrinks_the_bill(self):
        # #691 → #678: Charge −15.27M. No return line, no credit: a smaller bill.
        ledger = [bill('B', '678', 326_772_300, '2024-06-01'),
                  ret('R', '691', 15_271_950, '2024-06-17', ref='B')]
        rows = calc.fold_returns(ledger, [ref_doc('R', '691', 'B', '2024-06-17',
                                                  returned=15_271_950, charge_net=-15_271_950)])
        assert [r['doc_sid'] for r in rows] == ['B']
        out = run(rows)
        assert (out['bills']['B']['original'], out['bills']['B']['returned']) == (311_500_350, 0)
        assert out['summary']['customer_credit'] == 0

    def test_return_to_the_account_and_a_payment_made_only_of_it(self):
        # #697 → #678 into the account; #700 paid 60M from the account.
        ledger = [bill('B', '678', 100 * M, '2024-06-01'),
                  funded(pay('P', '700', 60 * M, '2024-06-19'), 60 * M)]
        rows = by_sid(calc.fold_returns(ledger, [ref_doc('X', '697', 'B', '2024-06-18',
                                                         returned=60 * M, account_net=-60 * M)]))
        assert rows['B']['charge_amount'] == 40 * M
        assert rows['P']['charge_amount'] == 0
        assert 'X' not in rows
        out = run(list(rows.values()))
        assert out['bills']['B']['remaining'] == 40 * M
        assert 'P' not in {p['doc_sid'] for p in out['payments']}

    def test_exchange_with_a_charge_leg_becomes_the_value_of_its_new_items(self):
        # #396 → #391: returned 33.0M, took 34.83M, Charge +1.82M.
        ledger = [bill('B', '391', 63_365_800, '2024-03-01'),
                  bill('E', '396', 1_824_750, '2024-03-21', ref='B')]
        rows = by_sid(calc.fold_returns(ledger, [ref_doc(
            'E', '396', 'B', '2024-03-21', returned=33_002_950, sold=34_827_700,
            charge_net=1_824_750)]))
        assert rows['B']['charge_amount'] == 30_362_850
        assert (rows['E']['charge_amount'], rows['E']['retail_pro_charge']) == (34_827_700, 1_824_750)
        assert rows['B']['charge_amount'] + rows['E']['charge_amount'] == 63_365_800 + 1_824_750

    def test_even_exchange_with_no_tender(self):
        # #3063 → #3028: one item swapped for one of the same value.
        ledger = [bill('B', '3028', 130_975_650, '2025-09-01')]
        rows = by_sid(calc.fold_returns(ledger, [ref_doc(
            'X', '3063', 'B', '2025-09-05', returned=12_645_500, sold=12_645_500)]))
        assert (rows['B']['charge_amount'], rows['X']['charge_amount']) == (118_330_150, 12_645_500)

    def test_bill_mostly_paid_at_sale_caps_the_reduction(self):
        # #3875 → #3573 (charge only 328,850): returned 24.41M, took 18.31M,
        # 6.10M to the account. Only 328,850 of the return was debt; the rest
        # was real money that paid the new item, so no new bill, and only
        # 328,850 of the deposit is stripped from a later account payment.
        ledger = [bill('B', '3573', 328_850, '2025-11-01'),
                  funded(pay('P', '9', 6_103_000, '2026-01-10'), 6_103_000)]
        rows = by_sid(calc.fold_returns(ledger, [ref_doc(
            'X', '3875', 'B', '2025-12-29', returned=24_412_850, sold=18_309_850,
            account_net=-6_103_000)]))
        assert rows['B']['charge_amount'] == 0
        assert 'X' not in rows
        assert rows['P']['charge_amount'] == -(6_103_000 - 328_850)

    def test_several_returns_on_one_bill_add_up(self):
        ledger = [bill('B', '1729', 79_317_900, '2025-05-20'),
                  bill('E', '1750', 37_584_000, '2025-05-24', ref='B'),
                  ret('R', '1760', 62_964_000, '2025-05-26', ref='B')]
        refs = [ref_doc('E', '1750', 'B', '2025-05-24', returned=16_353_900, sold=53_937_900,
                        charge_net=37_584_000),
                ref_doc('R', '1760', 'B', '2025-05-26', returned=62_964_000, charge_net=-62_964_000)]
        rows = by_sid(calc.fold_returns(ledger, refs))
        assert rows['B']['charge_amount'] == 0          # every item went back
        assert [r['amount'] for r in rows['B']['item_returns']] == [16_353_900, 62_964_000]
        assert rows['E']['charge_amount'] == 53_937_900
        assert 'R' not in rows
        out = run(list(rows.values()))
        assert 'B' not in out['bills']                  # nothing left to owe on it
        assert out['summary']['total_owed'] == 79_317_900 + 37_584_000 - 62_964_000

    def test_return_value_beyond_the_bill_stays_customer_credit(self):
        # Bill charge 2M (rest paid at sale), return worth 5M credited on Charge.
        ledger = [bill('B', '1', 2 * M, '2026-01-01'), ret('R', '2', 5 * M, '2026-01-02', ref='B')]
        rows = calc.fold_returns(ledger, [ref_doc('R', '2', 'B', '2026-01-02', returned=5 * M,
                                                  charge_net=-5 * M)])
        out = run(rows)
        assert out['summary']['customer_credit'] == 3 * M
        assert 'B' not in out['bills']

    def test_only_account_money_after_the_return_is_stripped_oldest_credit_first(self):
        ledger = [
            bill('B', '1', 100 * M, '2026-01-01'),
            funded(pay('P0', '9', 10 * M, '2026-01-05'), 10 * M),   # before any return
            pay('P1', '10', 10 * M, '2026-02-10'),                   # bank money, not from the account
            funded(pay('P2', '11', 30 * M, '2026-02-15'), 20 * M),   # 20M from the account
            funded(pay('P3', '12', 40 * M, '2026-03-01'), 40 * M),
        ]
        refs = [ref_doc('X1', '20', 'B', '2026-02-01', returned=15 * M, account_net=-15 * M),
                ref_doc('X2', '21', 'B', '2026-02-02', returned=10 * M, account_net=-10 * M)]
        rows = by_sid(calc.fold_returns(ledger, refs))
        assert 'return_credit' not in rows['P0'] and 'return_credit' not in rows['P1']
        assert rows['P2']['charge_amount'] == -10 * M
        assert [(u['doc_sid'], u['amount']) for u in rows['P2']['return_credit']['returns']] == [
            ('X1', 15 * M), ('X2', 5 * M)]
        assert rows['P3']['charge_amount'] == -35 * M

    def test_docs_on_bills_outside_the_ledger_are_left_alone(self):
        ledger = [bill('B', '1', 10 * M, '2026-01-01')]
        rows = calc.fold_returns(ledger, [ref_doc('X', '2', 'ZZ', '2026-01-02', returned=3 * M,
                                                  account_net=-3 * M)])
        assert rows == ledger

    def test_commission_follows_only_the_kept_items(self):
        # Bill 11M: U1 6M (E1) kept, U2 5M (E2) returned to the account.
        ledger = [bill('B', '1', 11 * M, '2026-01-01'),
                  funded(pay('P', '3', 11 * M, '2026-03-15'), 11 * M)]
        rows = calc.fold_returns(ledger, [ref_doc('X', '2', 'B', '2026-02-01', returned=5 * M,
                                                  account_net=-5 * M)])
        out = run(rows, drafts={'P': [draft('B', 6 * M)]},
                  items=[line('B', 'U1', 6 * M, emp='E1'), line('B', 'U2', 5 * M, emp='E2')],
                  return_items=[line('X', 'U2', -5 * M, emp='E2', qty=-1)],
                  auto={('B', 'U1'): rate(r=0.02), ('B', 'U2'): rate(r=0.02)},
                  extra_return_refs=calc.return_refs([ref_doc('X', '2', 'B', '2026-02-01', returned=5 * M)]))
        assert out['status'] == 'success'
        assert out['bills']['B']['remaining'] == 0
        assert [(r['employee_code'], r['amount']) for r in out['release']] == [('E1', 109_091)]


# ----------------------------------------------------------------------
# 3.8.0 — release matches commission's withholding
# ----------------------------------------------------------------------

class TestReleaseMatchesWithholding:

    def test_payment_in_the_bills_own_month_releases_nothing(self):
        # Commission withholds only what is still owed at the end of March,
        # so the March payment was never withheld; the April one was.
        ledger = [bill('B', '1', 11 * M, '2026-03-01'),
                  pay('P1', '2', 5_500_000, '2026-03-20'),
                  pay('P2', '3', 5_500_000, '2026-04-05')]
        out = run(ledger, drafts={'P1': [draft('B', 5_500_000)], 'P2': [draft('B', 5_500_000)]},
                  items=[line('B', 'U', 11 * M)], auto={('B', 'U'): rate()})
        assert [(r['month'], r['amount']) for r in out['release']] == [('2026-04', 100_000)]

    def test_same_month_rule_applies_to_picked_items_too(self):
        ledger = [bill('B', '1', 11 * M, '2026-03-01'), pay('P', '2', 11 * M, '2026-03-20')]
        out = run(ledger, drafts={'P': [draft('B', 11 * M, items=[{'upc': 'U', 'amount_assigned': 11 * M}])]},
                  items=[line('B', 'U', 11 * M)], auto={('B', 'U'): rate()})
        assert out['status'] == 'success'
        assert out['release'] == []

    def test_only_the_charge_share_of_a_split_bill_releases(self):
        # 2.2M of an 11M sale went on account (the rest paid at the till).
        # Commission withheld 2.2/11 of the item's 200,000; paying the whole
        # charge releases exactly that, not all 200,000.
        ledger = [bill('B', '1', 2_200_000, '2026-03-01'), pay('P', '2', 2_200_000, '2026-04-05')]
        out = run(ledger, drafts={'P': [draft('B', 2_200_000)]},
                  items=[line('B', 'U', 11 * M)], auto={('B', 'U'): rate()})
        assert [(r['month'], r['amount']) for r in out['release']] == [('2026-04', 40_000)]

    def test_held_back_of_a_split_bill_is_its_unpaid_share_of_the_sale(self):
        ledger = [bill('B', '1', 2_200_000, '2026-12-01')]
        out = run(ledger, items=[line('B', 'U', 11 * M)], auto={('B', 'U'): rate()})
        by = {e['employee_code']: e for e in out['employees']}
        # 11M / 1.1 × 2% × (2.2M owed / 11M sale)
        assert by['E1']['held_back_commission'] == 40_000
