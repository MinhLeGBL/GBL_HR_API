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

    def test_payment_can_settle_a_later_bill(self):
        out = run([pay('P', '1', 3 * M, '2026-01-01'), bill('B', '2', 3 * M, '2026-02-01')],
                  drafts={'P': [draft('B', 3 * M)]})
        assert out['status'] == 'success'
        assert out['bills']['B']['remaining'] == 0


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
# 3.2.0 — returns credited to the customer's account
# ----------------------------------------------------------------------

def ref_doc(sid, no, ref, d, account_net, cust='C1', charge_legs=0, return_lines=1):
    return {'doc_sid': sid, 'doc_no': no, 'doc_store_code': 'RWD', 'customer_sid': cust,
            'customer_name': 'Alice', 'post_date': None, 'post_date_str': d, 'post_month': d[:7],
            'ref_sale_sid': ref, 'notes_lostdoc': None, 'account_net': account_net,
            'charge_legs': charge_legs, 'return_lines': return_lines}


def funded(row, amount):
    return {**row, 'account_funded': amount}


class TestAccountReturns:
    """Retail Pro puts some return credits in the customer's account, then
    pays the debt from the account for the full original amount (e.g. bill
    #1144 590.4M, exchange #1175 −79.46M to the account, payment #1306
    590.4M = 79.46M credit + 510.94M transfer)."""

    def _le_thao_an(self):
        ledger = [
            bill('B', '1144', 590_403_200, '2024-11-18'),
            funded(pay('P', '1306', 590_403_200, '2024-12-26'), 590_403_200),
        ]
        refs = [ref_doc('X', '1175', 'B', '2024-11-25', -79_463_650, return_lines=3)]
        return calc.fold_account_returns(ledger, refs)

    def test_return_lowers_the_debt_and_the_payment_keeps_only_real_money(self):
        rows = self._le_thao_an()
        x = next(r for r in rows if r['doc_sid'] == 'X')
        assert (x['charge_amount'], x['receipt_type'], x['ref_sale_sid']) == (-79_463_650, 1, 'B')
        p = next(r for r in rows if r['doc_sid'] == 'P')
        assert (p['charge_amount'], p['retail_pro_charge']) == (-510_939_550, -590_403_200)
        assert p['return_credit'] == {'amount': 79_463_650, 'returns': [
            {'doc_sid': 'X', 'doc_no': '1175', 'date': '2024-11-25', 'bill_sid': 'B', 'amount': 79_463_650}]}
        assert calc.return_credit_by_payment(rows) == {'P': {
            'retail_pro_amount': 590_403_200, 'amount': 510_939_550, 'return_credit': p['return_credit']}}

        out = run(rows, drafts={'P': [draft('B', 510_939_550)]})
        assert out['status'] == 'success'
        b = out['bills']['B']
        assert (b['returned'], b['paid'], b['remaining']) == (79_463_650, 510_939_550, 0)
        assert [(a['kind'], a['doc_no'], a['amount']) for a in out['applications']] == [
            ('return', '1175', 79_463_650), ('payment', '1306', 510_939_550)]

    def test_the_old_full_mapping_would_not_fit(self):
        out = run(self._le_thao_an(), drafts={'P': [draft('B', 590_403_200)]})
        assert out['status'] == 'conflict'

    def test_a_payment_made_only_of_return_credit_has_nothing_to_assign(self):
        ledger = [bill('B', '678', 60 * M, '2024-06-01'),
                  funded(pay('P', '700', 60 * M, '2024-06-19'), 60 * M)]
        rows = calc.fold_account_returns(ledger, [ref_doc('X', '697', 'B', '2024-06-18', -60 * M)])
        assert next(r for r in rows if r['doc_sid'] == 'P')['charge_amount'] == 0
        out = run(rows)
        assert out['bills']['B']['remaining'] == 0
        assert 'P' not in {p['doc_sid'] for p in out['payments']}

    def test_unused_or_spent_credit_still_lowers_the_debt(self):
        rows = calc.fold_account_returns([bill('B', '3067', 20 * M, '2025-10-01')],
                                         [ref_doc('X', '3614', 'B', '2025-12-31', -9 * M)])
        assert run(rows)['bills']['B']['remaining'] == 11 * M

    def test_only_account_money_after_the_return_is_stripped_oldest_credit_first(self):
        ledger = [
            bill('B', '1', 100 * M, '2026-01-01'),
            funded(pay('P0', '9', 10 * M, '2026-01-05'), 10 * M),   # before any return
            pay('P1', '10', 10 * M, '2026-02-10'),                   # bank money, not from the account
            funded(pay('P2', '11', 30 * M, '2026-02-15'), 20 * M),   # 20M from the account
            funded(pay('P3', '12', 40 * M, '2026-03-01'), 40 * M),
        ]
        refs = [ref_doc('X1', '20', 'B', '2026-02-01', -15 * M),
                ref_doc('X2', '21', 'B', '2026-02-02', -10 * M)]
        rows = {r['doc_sid']: r for r in calc.fold_account_returns(ledger, refs)}
        assert 'return_credit' not in rows['P0'] and 'return_credit' not in rows['P1']
        assert rows['P2']['charge_amount'] == -10 * M
        assert [(u['doc_sid'], u['amount']) for u in rows['P2']['return_credit']['returns']] == [
            ('X1', 15 * M), ('X2', 5 * M)]
        assert rows['P3']['charge_amount'] == -35 * M
        assert [(u['doc_sid'], u['amount']) for u in rows['P3']['return_credit']['returns']] == [('X2', 5 * M)]

    def test_ref_docs_with_a_charge_leg_or_no_account_credit_are_left_alone(self):
        ledger = [bill('B', '1', 10 * M, '2026-01-01'), ret('R', '2', 3 * M, '2026-01-02', ref='B')]
        refs = [ref_doc('R', '2', 'B', '2026-01-02', -3 * M),                 # already a ledger return
                ref_doc('Y', '3', 'B', '2026-01-03', -2 * M, charge_legs=1),  # credited via Charge
                ref_doc('Z', '4', 'B', '2026-01-04', 0)]                      # even exchange
        rows = calc.fold_account_returns(ledger, refs)
        assert [r['doc_sid'] for r in rows] == ['B', 'R']

    def test_commission_follows_only_the_kept_items(self):
        # Bill 11M: U1 6M (E1) kept, U2 5M (E2) returned to the account.
        ledger = [bill('B', '1', 11 * M, '2026-01-01'),
                  funded(pay('P', '3', 11 * M, '2026-03-15'), 11 * M)]
        rows = calc.fold_account_returns(ledger, [ref_doc('X', '2', 'B', '2026-02-01', -5 * M)])
        out = run(rows, drafts={'P': [draft('B', 6 * M)]},
                  items=[line('B', 'U1', 6 * M, emp='E1'), line('B', 'U2', 5 * M, emp='E2')],
                  return_items=[line('X', 'U2', -5 * M, emp='E2', qty=-1)],
                  auto={('B', 'U1'): rate(r=0.02), ('B', 'U2'): rate(r=0.02)})
        assert out['status'] == 'success'
        assert [(r['employee_code'], r['amount']) for r in out['release']] == [('E1', 109_091)]

    def test_exchange_that_added_debt_still_removes_its_returned_items(self):
        # U2 swapped for a new item on exchange bill E (charged separately):
        # B's debt is unchanged, but U2 no longer releases on B.
        ledger = [bill('B', '1', 11 * M, '2026-01-01'), bill('E', '2', 1 * M, '2026-02-01', ref='B'),
                  pay('P', '3', 11 * M, '2026-03-15')]
        out = run(ledger, drafts={'P': [draft('B', 11 * M)]},
                  items=[line('B', 'U1', 6 * M, emp='E1'), line('B', 'U2', 5 * M, emp='E2')],
                  return_items=[line('E', 'U2', -5 * M, emp='E2', qty=-1)],
                  auto={('B', 'U1'): rate(r=0.02), ('B', 'U2'): rate(r=0.02)},
                  extra_return_refs={'E': 'B'})
        assert out['bills']['B']['remaining'] == 0
        assert [(r['employee_code'], r['amount']) for r in out['release']] == [('E1', 109_091)]
