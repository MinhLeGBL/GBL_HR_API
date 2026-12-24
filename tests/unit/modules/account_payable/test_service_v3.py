"""
Unit tests for AccountPayableService v3.0.0 — drafts, Calculate, snapshot
reads. Postgres is faked at the `store` layer; Oracle via a mock repository.
"""
from contextlib import contextmanager
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from app.modules.account_payable import service as service_mod
from app.modules.account_payable import store
from app.modules.account_payable.repository import OracleLoadError
from app.modules.account_payable.service import AccountPayableService

M = 1_000_000
TODAY = date(2026, 12, 17)


def _ref(sid, no, ref, d, *, returned=0, sold=0, account_net=0, charge_net=0, other=0):
    return {'doc_sid': sid, 'doc_no': no, 'doc_store_code': 'RWD', 'customer_sid': 'C1',
            'customer_name': 'Alice', 'post_date': None, 'post_date_str': d, 'post_month': d[:7],
            'ref_sale_sid': ref, 'notes_lostdoc': None, 'account_net': account_net,
            'charge_legs': 1 if charge_net else 0, 'charge_net': charge_net,
            'return_lines': 1 if returned else 0, 'returned_value': returned,
            'sold_value': sold, 'other_tenders': other}


def _row(sid, no, charge, d, cust='C1', receipt_type=0, ref=None, name='Alice'):
    return {'doc_sid': sid, 'doc_no': no, 'doc_store_code': 'RWD', 'customer_sid': cust,
            'customer_name': name, 'charge_amount': charge, 'post_date_str': d,
            'post_month': d[:7], 'ref_sale_sid': ref, 'receipt_type': receipt_type,
            'sale_total_amt': max(charge, 0), 'notes_lostdoc': None, 'post_date': d}


LEDGER = [
    _row('11', '100', 50 * M, '2026-10-01'),
    _row('21', '200', -50 * M, '2026-10-05'),
    _row('22', '201', -20 * M, '2026-10-10'),
    _row('12', '101', 8 * M, '2026-11-01', cust='C2', name='Bob'),
]


@pytest.fixture
def repo():
    r = MagicMock()
    r.fetch_ledger_events.return_value = [dict(x) for x in LEDGER]
    r.get_bill_items.return_value = []
    r.get_tender_breakdowns.return_value = {}
    r.get_charge_payments.return_value = []
    r.count_ledger_docs_since.return_value = 0
    r.get_payment_meta.return_value = {
        'doc_sid': '21', 'doc_no': '200', 'customer_sid': 'C1', 'amount': 50 * M,
        'payment_date': '2026-10-05',
    }
    return r


@pytest.fixture
def cur():
    return MagicMock(name='cursor')


@pytest.fixture
def svc(repo, cur):
    s = AccountPayableService(repository=repo)

    @contextmanager
    def fake_tx():
        yield cur
    s._tx = fake_tx
    return s


@pytest.fixture(autouse=True)
def frozen_today():
    with patch.object(service_mod, '_today', return_value=TODAY):
        yield


@pytest.fixture
def st():
    """Patch every store function the service uses with sensible defaults."""
    names = [
        'lock_payment', 'lock_bill', 'try_lock_calculate', 'unlock_calculate', 'log_change',
        'max_log_id', 'pending_change_count', 'payments_changed_since', 'load_drafts',
        'replace_drafts', 'delete_drafts', 'load_voids', 'insert_void', 'delete_void',
        'load_remakes', 'tag_remake', 'untag_remake', 'load_auto_rates', 'load_custom_rates',
        'latest_run', 'insert_run', 'prune_runs', 'write_snapshot', 'snap_bills',
        'snap_applications', 'snap_payments', 'snap_customers', 'snap_employees',
        'snap_employee_bills', 'snap_release',
    ]
    patches = {n: patch.object(store, n) for n in names}
    mocks = {n: p.start() for n, p in patches.items()}
    mocks['try_lock_calculate'].return_value = True
    mocks['max_log_id'].return_value = 42
    mocks['pending_change_count'].return_value = 0
    mocks['payments_changed_since'].return_value = set()
    mocks['load_drafts'].return_value = {}
    mocks['load_voids'].return_value = {}
    mocks['load_remakes'].return_value = {}
    mocks['load_auto_rates'].return_value = {}
    mocks['load_custom_rates'].return_value = {}
    mocks['latest_run'].return_value = None
    mocks['insert_run'].side_effect = lambda cur, **kw: {
        'id': 7, 'run_at': '2026-12-17T10:00:00', 'run_by': kw['run_by'],
        'status': kw['status'], 'log_cutoff_id': kw['log_cutoff_id'],
        'ledger_max_post_date': kw['ledger_max_post_date'], 'summary': kw['summary']}
    for n in ('snap_bills', 'snap_applications', 'snap_payments', 'snap_customers',
              'snap_employees', 'snap_employee_bills', 'snap_release'):
        mocks[n].return_value = []
    mocks['delete_drafts'].return_value = 1
    mocks['untag_remake'].return_value = 1
    mocks['delete_void'].return_value = 1
    mocks['insert_void'].return_value = '99'
    yield mocks
    for p in patches.values():
        p.stop()


def _run(id_=5, cutoff=40, status='success', summary=None):
    return {'id': id_, 'run_at': '2026-12-16T09:00:00', 'run_by': 'boss@x', 'status': status,
            'log_cutoff_id': cutoff, 'ledger_max_post_date': '2026-12-16', 'summary': summary or {}}


# ----------------------------------------------------------------------
# Calculate
# ----------------------------------------------------------------------

class TestCalculate:

    @pytest.fixture(autouse=True)
    def pg(self):
        with patch.object(service_mod, 'get_postgres_connection') as g:
            g.return_value = MagicMock()
            yield g

    def test_busy_when_another_run_holds_the_lock(self, svc, st):
        st['try_lock_calculate'].return_value = False
        out = svc.calculate('boss@x')
        assert out['busy'] is True
        st['insert_run'].assert_not_called()

    def test_conflict_writes_only_the_run_row(self, svc, st):
        st['load_drafts'].return_value = {
            '21': [{'bill_sid': '11', 'amount_applied': 50 * M, 'tender_category': 'cash_card', 'items': None}],
            '22': [{'bill_sid': '11', 'amount_applied': 20 * M, 'tender_category': 'cash_card', 'items': None}],
        }
        out = svc.calculate('boss@x')
        assert out['success'] is False and out['conflict'] is True
        assert [c['payment_doc_sid'] for c in out['data']['conflicts']] == ['22']
        kw = st['insert_run'].call_args.kwargs
        assert (kw['status'], kw['log_cutoff_id']) == ('conflict', 42)
        assert kw['summary']['conflicts'][0]['payment_doc_no'] == '201'
        st['write_snapshot'].assert_not_called()
        st['unlock_calculate'].assert_called_once()

    def test_success_writes_snapshot(self, svc, st):
        st['load_drafts'].return_value = {
            '21': [{'bill_sid': '11', 'amount_applied': 50 * M, 'tender_category': 'cash_card', 'items': None}],
        }
        out = svc.calculate('boss@x')
        assert out['success'] is True
        assert out['data']['run_id'] == 7
        assert out['data']['summary']['total_owed'] == 8 * M
        kw = st['insert_run'].call_args.kwargs
        assert (kw['status'], kw['run_by'], kw['ledger_max_post_date']) == ('success', 'boss@x', '2026-11-01')
        run_id, result = st['write_snapshot'].call_args.args[1:]
        assert run_id == 7
        assert result['bills']['11']['remaining'] == 0
        st['prune_runs'].assert_called_once()
        st['unlock_calculate'].assert_called_once()

    def test_oracle_failure_calculates_nothing(self, svc, st, repo):
        repo.fetch_ledger_events.side_effect = OracleLoadError('ledger: boom')
        out = svc.calculate('boss@x')
        assert out['success'] is False
        assert 'Nothing was calculated' in out['error']
        st['insert_run'].assert_not_called()
        st['unlock_calculate'].assert_called_once()

    def test_empty_ledger_is_a_load_failure(self, svc, st, repo):
        repo.fetch_ledger_events.return_value = []
        out = svc.calculate('boss@x')
        assert out['success'] is False
        st['insert_run'].assert_not_called()

    def test_loads_are_strict(self, svc, st, repo):
        repo.get_ref_linked_docs.return_value = [
            {'doc_sid': '31', 'ref_sale_sid': '11', 'return_lines': 1}]
        svc.calculate('boss@x')
        assert repo.fetch_ledger_events.call_args.kwargs == {'strict': True, 'kept_returns': set()}
        assert repo.get_ref_linked_docs.call_args.kwargs == {'strict': True}
        calls = repo.get_bill_items.call_args_list
        assert [(c.kwargs['item_type'], c.kwargs['strict']) for c in calls] == [(1, True), (2, True)]


# ----------------------------------------------------------------------
# Commission contract
# ----------------------------------------------------------------------

class TestComputeReleased:

    def test_reads_latest_snapshot(self, svc, st, repo):
        st['latest_run'].return_value = _run()
        st['snap_release'].return_value = [
            {'employee_code': 'E1', 'month': '2026-11', 'category': 'fashion_fp', 'amount': 1000},
            {'employee_code': 'E1', 'month': '2026-11', 'category': 'jewelry', 'amount': 5},
        ]
        assert svc.compute_released_for_month(2026, 11) == {'E1': {'fashion_fp': 1000, 'jewelry': 5}}
        st['snap_release'].assert_called_once_with(svc_cur(svc), 5, '2026-11')
        repo.fetch_ledger_events.assert_not_called()

    def test_falls_back_to_live_before_first_run(self, svc, st, repo):
        # 3.8.0: the bill is from the month before — a payment inside the
        # bill's own sale month releases nothing.
        repo.fetch_ledger_events.return_value = [
            _row('11', '100', 50 * M, '2026-09-20')] + [dict(x) for x in LEDGER[1:]]
        st['load_drafts'].return_value = {
            '21': [{'bill_sid': '11', 'amount_applied': 50 * M, 'tender_category': 'cash_card', 'items': None}],
            '22': [{'bill_sid': '11', 'amount_applied': 20 * M, 'tender_category': 'cash_card', 'items': None}],
        }
        repo.get_bill_items.side_effect = lambda sids, item_type=1, strict=False: (
            [{'bill_sid': '11', 'upc': 'U', 'revenue_with_vat': 55 * M, 'qty': 1,
              'vendor_code': 'X', 'employee_code': 'E1'}] if item_type == 1 else [])
        st['load_auto_rates'].return_value = {('11', 'U'): {
            'revenue_type': 'fashion', 'fp_or_md': 'fp', 'effective_rate': 0.02}}
        # The conflicting 20M row is skipped, the 50M payment pays the whole
        # charge. 3.8.0: the charge is 50M of a 55M sale, so it releases
        # 50/55 of the item's 1,000,000 commission.
        assert svc.compute_released_for_month(2026, 10) == {'E1': {'fashion_fp': 909_091}}
        assert repo.fetch_ledger_events.call_args.kwargs == {'strict': False, 'kept_returns': set()}
        st['insert_run'].assert_not_called()

    def test_failure_returns_empty(self, svc, st):
        st['latest_run'].side_effect = RuntimeError('db down')
        assert svc.compute_released_for_month(2026, 10) == {}


def svc_cur(svc):
    with svc._tx() as c:
        return c


class TestOwedAtMonthEnd:
    """3.8.0 — month-end balances for commission's withholding."""

    def test_reads_the_latest_run(self, svc, st):
        st['latest_run'].return_value = _run()
        with patch.object(store, 'snap_owed_at_month_end', return_value={'11': 5}) as q:
            assert svc.owed_at_month_end(2026, 4) == {'11': 5}
        q.assert_called_once_with(svc_cur(svc), 5, '2026-04', '2026-05-01')

    def test_december_rolls_into_january(self, svc, st):
        st['latest_run'].return_value = _run()
        with patch.object(store, 'snap_owed_at_month_end', return_value={}) as q:
            svc.owed_at_month_end(2026, 12)
        assert q.call_args.args[2:] == ('2026-12', '2027-01-01')

    def test_no_run_means_no_answer(self, svc, st):
        st['latest_run'].return_value = None
        assert svc.owed_at_month_end(2026, 4) is None

    def test_a_failure_means_no_answer(self, svc, st):
        st['latest_run'].side_effect = RuntimeError('db down')
        assert svc.owed_at_month_end(2026, 4) is None


# ----------------------------------------------------------------------
# Calc info
# ----------------------------------------------------------------------

class TestCalcInfo:

    def test_no_run(self, svc, st):
        st['pending_change_count'].return_value = 3
        info = svc.get_calc_status()['data']
        assert info['run_id'] is None
        assert info['pending_changes'] == 3
        st['pending_change_count'].assert_called_with(svc_cur(svc), 0)

    def test_failed_run_older_than_success_is_hidden(self, svc, st, repo):
        st['latest_run'].side_effect = lambda cur, status: (
            _run(id_=5) if status == 'success' else _run(id_=4, status='conflict'))
        repo.count_ledger_docs_since.return_value = 2
        info = svc.get_calc_status()['data']
        assert (info['run_id'], info['last_failed'], info['new_ledger_docs_since']) == (5, None, 2)
        st['pending_change_count'].assert_called_with(svc_cur(svc), 40)

    def test_newer_failed_run_lists_conflicts(self, svc, st):
        st['latest_run'].side_effect = lambda cur, status: (
            _run(id_=5) if status == 'success'
            else _run(id_=6, status='conflict', summary={'conflicts': [{'kind': 'not_applied'}]}))
        info = svc.get_calc_status()['data']
        assert info['last_failed']['run_id'] == 6
        assert info['last_failed']['conflicts'] == [{'kind': 'not_applied'}]


# ----------------------------------------------------------------------
# Draft writes
# ----------------------------------------------------------------------

class TestReconcileDraft:

    @pytest.fixture(autouse=True)
    def no_reload(self, svc):
        svc._payment_row = MagicMock(return_value={'payment_doc_sid': '21'})

    def test_sum_over_payment_is_rejected(self, svc, st):
        out = svc.reconcile('21', [{'bill_sid': '11', 'amount': 60 * M}])
        assert out['success'] is False and 'must not exceed' in out['error']
        st['replace_drafts'].assert_not_called()

    def test_cash_cap(self, svc, st, repo):
        repo.get_tender_breakdowns.return_value = {'21': [
            {'tender_name': 'Charge', 'amount': -50 * M},
            {'tender_name': 'MC', 'amount': 30 * M},
            {'tender_name': 'Gift Certificate', 'amount': 20 * M},
        ]}
        out = svc.reconcile('21', [{'bill_sid': '11', 'amount': 40 * M}])
        assert out['success'] is False and 'cash/card' in out['error']

    def test_payment_carrying_a_return_credit_assigns_only_its_real_money(self, svc, st, repo):
        """Retail Pro payment 50M from the account, 20M of which was a return
        credit already taken off its bill — only 30M can be assigned."""
        from app.modules.account_payable import calculation as calc
        rows = calc.fold_returns(
            [_row('11', '100', 50 * M, '2026-10-01'),
             {**_row('21', '200', -50 * M, '2026-10-05'), 'account_funded': 50 * M}],
            [_ref('31', '300', '11', '2026-10-02', returned=20 * M, account_net=-20 * M)])
        repo.fetch_ledger_events.return_value = rows
        repo.get_tender_breakdowns.return_value = {'21': [
            {'tender_name': 'Charge', 'amount': -50 * M},
            {'tender_name': 'Payment on Account', 'amount': 50 * M},
        ]}
        out = svc.reconcile('21', [{'bill_sid': '11', 'amount': 31 * M}])
        assert out['success'] is False and '30,000,000' in out['error']
        assert svc.reconcile('21', [{'bill_sid': '11', 'amount': 30 * M}])['success'] is True

    def test_bill_posted_after_the_payment_is_refused(self, svc, st, repo):
        # Bill 12 is 2026-11-01; payment 21 is 2026-10-05.
        out = svc.reconcile('21', [{'bill_sid': '12', 'amount': 1 * M}], allow_other_customer=True)
        assert out['success'] is False and 'after this payment' in out['error']

    def test_other_customer_needs_the_flag(self, svc, st, repo):
        repo.get_payment_meta.return_value = {**repo.get_payment_meta.return_value,
                                              'payment_date': '2026-11-05'}
        out = svc.reconcile('21', [{'bill_sid': '12', 'amount': 1 * M}])
        assert out['success'] is False and 'another customer' in out['error']
        ok = svc.reconcile('21', [{'bill_sid': '12', 'amount': 1 * M}], allow_other_customer=True)
        assert ok['success'] is True

    def test_unknown_bill(self, svc, st):
        out = svc.reconcile('21', [{'bill_sid': '999', 'amount': 1 * M}])
        assert out.get('not_found') is True

    def test_no_bill_balance_check(self, svc, st):
        """Bill 11 is 50M; the draft can name 50M even though another
        payment also maps it — Calculate decides."""
        st['load_drafts'].return_value = {}
        out = svc.reconcile('21', [{'bill_sid': '11', 'amount': 50 * M}], by='u@x')
        assert out['success'] is True and out['data']['changed'] is True
        args = st['replace_drafts'].call_args.args
        assert args[1:3] == ('21', [('11', 50 * M, 'cash_card', None)])
        kw = st['log_change'].call_args.kwargs
        assert (kw['kind'], kw['by'], kw['payment_doc_sid']) == ('map', 'u@x', '21')
        st['lock_payment'].assert_called_once()

    def test_identical_save_is_a_no_op(self, svc, st):
        st['load_drafts'].return_value = {'21': [
            {'bill_sid': '11', 'amount_applied': 50 * M, 'tender_category': 'cash_card', 'items': None}]}
        out = svc.reconcile('21', [{'bill_sid': '11', 'amount': 50 * M}])
        assert out['data']['changed'] is False
        st['replace_drafts'].assert_not_called()
        st['log_change'].assert_not_called()

    def test_empty_list_clears_and_logs_unmap(self, svc, st):
        st['load_drafts'].return_value = {'21': [
            {'bill_sid': '11', 'amount_applied': 50 * M, 'tender_category': 'cash_card', 'items': None}]}
        out = svc.reconcile('21', [])
        assert out['success'] is True
        assert st['log_change'].call_args.kwargs['kind'] == 'unmap'

    def test_remake_must_be_untagged_first(self, svc, st):
        st['load_remakes'].return_value = {'21': {'tagged_at': 'x', 'tagged_by': 'y'}}
        out = svc.reconcile('21', [{'bill_sid': '11', 'amount': 1 * M}])
        assert out['success'] is False and 'remake' in out['error']
        st['replace_drafts'].assert_not_called()

    def test_priority_items_are_filled_in_order(self, svc, st, repo):
        repo.get_bill_items.return_value = [
            {'bill_sid': '11', 'upc': 'A', 'revenue_with_vat': 3 * M},
            {'bill_sid': '11', 'upc': 'B', 'revenue_with_vat': 10 * M},
        ]
        svc.reconcile('21', [{'bill_sid': '11', 'amount': 5 * M, 'items': ['A', 'B']}])
        rows = st['replace_drafts'].call_args.args[2]
        assert rows == [('11', 5 * M, 'cash_card', [('A', 3 * M), ('B', 2 * M)])]

    def test_priority_items_too_small(self, svc, st, repo):
        repo.get_bill_items.return_value = [{'bill_sid': '11', 'upc': 'A', 'revenue_with_vat': 1 * M}]
        out = svc.reconcile('21', [{'bill_sid': '11', 'amount': 5 * M, 'items': ['A']}])
        assert out['success'] is False and 'still outstanding' in out['error']

    def test_priority_item_takes_only_what_other_payments_left(self, svc, st, repo):
        # Customer B: #2443 drafted 22,348,300 to item A; #2444 (90,000)
        # for the same item can only take the 90,000 that is left on it.
        repo.get_bill_items.return_value = [
            {'bill_sid': '11', 'upc': 'A', 'revenue_with_vat': 22_438_300},
            {'bill_sid': '11', 'upc': 'B', 'revenue_with_vat': 10 * M},
        ]
        st['load_drafts'].return_value = {'99': [
            {'bill_sid': '11', 'amount_applied': 22_348_300, 'tender_category': 'cash_card',
             'items': [{'upc': 'A', 'amount_assigned': 22_348_300}]}]}
        assert svc.reconcile('21', [{'bill_sid': '11', 'amount': 90_000, 'items': ['A']}])['success']
        assert st['replace_drafts'].call_args.args[2] == [('11', 90_000, 'cash_card', [('A', 90_000)])]
        out = svc.reconcile('21', [{'bill_sid': '11', 'amount': 100_000, 'items': ['A']}])
        assert out['success'] is False and '90,000' in out['error']
        # With B after A, the excess spills to B.
        svc.reconcile('21', [{'bill_sid': '11', 'amount': 100_000, 'items': ['A', 'B']}])
        assert st['replace_drafts'].call_args.args[2][0][3] == [('A', 90_000), ('B', 10_000)]

    def test_fully_paid_item_cannot_be_selected(self, svc, st, repo):
        repo.get_bill_items.return_value = [
            {'bill_sid': '11', 'upc': 'A', 'revenue_with_vat': 2 * M},
            {'bill_sid': '11', 'upc': 'B', 'revenue_with_vat': 3 * M},
        ]
        st['load_drafts'].return_value = {'99': [
            {'bill_sid': '11', 'amount_applied': 2 * M, 'tender_category': 'cash_card',
             'items': [{'upc': 'A', 'amount_assigned': 2 * M}]}]}
        # Even though B alone could absorb the amount, picking A is refused.
        out = svc.reconcile('21', [{'bill_sid': '11', 'amount': 1 * M, 'items': ['A', 'B']}])
        assert out['success'] is False and 'fully paid' in out['error']
        st['replace_drafts'].assert_not_called()
        assert svc.reconcile('21', [{'bill_sid': '11', 'amount': 1 * M, 'items': ['B']}])['success']

    def test_payments_own_draft_does_not_count_against_it(self, svc, st, repo):
        repo.get_bill_items.return_value = [{'bill_sid': '11', 'upc': 'A', 'revenue_with_vat': 5 * M}]
        st['load_drafts'].return_value = {'21': [
            {'bill_sid': '11', 'amount_applied': 5 * M, 'tender_category': 'cash_card',
             'items': [{'upc': 'A', 'amount_assigned': 5 * M}]}]}
        assert svc.reconcile('21', [{'bill_sid': '11', 'amount': 5 * M, 'items': ['A']}])['success']

    @pytest.mark.parametrize('alloc,msg', [
        ({'bill_sid': 'x', 'amount': 1}, 'numeric'),
        ({'bill_sid': '11', 'amount': 0}, 'positive'),
        ({'bill_sid': '11', 'amount': True}, 'positive'),
        ({'bill_sid': '11', 'amount': 1, 'tender_category': 'cheque'}, 'tender_category'),
        ({'bill_sid': '11', 'amount': 1, 'items': ['A', 'A']}, 'duplicate'),
    ])
    def test_validation(self, svc, st, alloc, msg):
        out = svc.reconcile('21', [alloc])
        assert out['success'] is False and msg in out['error']

    def test_same_bill_twice_in_one_tender(self, svc, st):
        out = svc.reconcile('21', [{'bill_sid': '11', 'amount': 1}, {'bill_sid': '11', 'amount': 2}])
        assert out['success'] is False and 'twice' in out['error']


class TestOtherDraftWrites:

    @pytest.fixture(autouse=True)
    def no_reload(self, svc):
        svc._payment_row = MagicMock(return_value={'payment_doc_sid': '21'})
        svc.get_bill_detail = MagicMock(return_value={'success': True, 'data': {'bill_sid': '11'}})

    def test_unmatch_without_mapping(self, svc, st):
        st['delete_drafts'].return_value = 0
        assert svc.unmatch('21').get('not_found') is True
        st['log_change'].assert_not_called()

    def test_unmatch_logs(self, svc, st):
        assert svc.unmatch('21', by='u')['success'] is True
        assert st['log_change'].call_args.kwargs['kind'] == 'unmap'

    def test_void_is_checked_against_the_original_only(self, svc, st):
        st['load_voids'].return_value = {'11': [{'void_id': '1', 'amount': 45 * M}]}
        out = svc.void_remaining('11', 6 * M, None, 'u@x')
        assert out['success'] is False and 'exceed the bill amount' in out['error']
        out = svc.void_remaining('11', 5 * M, 'VIP', 'u@x')
        assert out['success'] is True and out['data']['void_id'] == '99'
        kw = st['log_change'].call_args.kwargs
        assert (kw['kind'], kw['bill_sid']) == ('void', '11')

    def test_void_unknown_bill(self, svc, st):
        assert svc.void_remaining('21', 1, None, 'u').get('not_found') is True

    def test_delete_void_logs(self, svc, st):
        assert svc.delete_void('11', '5', 'u')['success'] is True
        assert st['log_change'].call_args.kwargs['kind'] == 'unvoid'

    def test_tag_remake_drops_mapping_and_logs(self, svc, st):
        assert svc.tag_remake('21', 'u@x')['success'] is True
        st['delete_drafts'].assert_called_once()
        st['tag_remake'].assert_called_once()
        assert st['log_change'].call_args.kwargs['kind'] == 'remake'

    def test_tag_remake_is_idempotent(self, svc, st):
        st['load_remakes'].return_value = {'21': {}}
        assert svc.tag_remake('21', 'u@x')['success'] is True
        st['tag_remake'].assert_not_called()
        st['log_change'].assert_not_called()

    def test_untag_when_not_tagged(self, svc, st):
        st['untag_remake'].return_value = 0
        assert svc.untag_remake('21', 'u')['success'] is False


# ----------------------------------------------------------------------
# Assign tab — states and suggestions
# ----------------------------------------------------------------------

class TestPaymentsView:

    def _meta(self, sid, no, amount, cust='C1', note=None, d='2026-10-05'):
        return {'payment_doc_sid': sid, 'payment_doc_no': no, 'payment_date': d,
                'doc_store_code': 'RWD', 'customer_sid': cust, 'customer_name': 'Alice',
                'amount': amount, 'notes_lostdoc': note, 'ref_sale_sid': None}

    def test_states(self, svc, st, repo):
        repo.get_charge_payments.return_value = [
            self._meta('21', '200', 50 * M), self._meta('22', '201', 20 * M),
            self._meta('23', '202', 1 * M), self._meta('24', '203', 1 * M),
            self._meta('25', '204', 1 * M),
        ]
        d = lambda b, a: [{'bill_sid': b, 'amount_applied': a, 'tender_category': 'cash_card', 'items': None}]
        st['load_drafts'].return_value = {'21': d('11', 50 * M), '22': d('11', 20 * M), '24': d('11', 1)}
        st['load_remakes'].return_value = {'25': {'tagged_at': '2026-12-01', 'tagged_by': 'u'}}
        st['latest_run'].side_effect = lambda cur, status: (
            _run(id_=5) if status == 'success' else _run(id_=6, cutoff=45, status='conflict',
                summary={'conflicts': [{'payment_doc_sid': '22', 'kind': 'not_applied'}]}))
        st['payments_changed_since'].side_effect = lambda cur, cutoff: {'22', '24'} if cutoff == 40 else set()
        cur = svc_cur(svc)
        cur.fetchone.return_value = (45,)
        st['snap_bills'].return_value = [{'bill_sid': '11', 'doc_no': '100', 'remaining': 0},
                                        {'bill_sid': '12', 'doc_no': '101', 'remaining': 8 * M}]
        data = svc.get_payments()['data']
        states = {p['payment_doc_sid']: p['assign_state'] for p in data['payments']}
        assert states == {'21': 'calculated', '22': 'conflict', '23': 'unmapped',
                          '24': 'draft', '25': 'remake'}
        conflict_row = next(p for p in data['payments'] if p['payment_doc_sid'] == '22')
        assert conflict_row['conflicts'] == [{'payment_doc_sid': '22', 'kind': 'not_applied'}]
        # Bill 11 is paid in the last run but drafted, so it stays listed (closed).
        b11 = next(b for b in data['bills'] if b['bill_sid'] == '11')
        assert b11['open'] is False
        assert 'remaining' not in b11
        only = svc.get_payments(state='draft')['data']['payments']
        assert [p['payment_doc_sid'] for p in only] == ['24']

    def test_suggestion_for_unmapped(self, svc, st, repo):
        repo.fetch_ledger_events.return_value = [
            _row('11', '100', 5 * M, '2026-10-01'), _row('13', '102', 5 * M, '2026-10-02'),
        ]
        repo.get_charge_payments.return_value = [self._meta('23', '202', 6 * M, note='HD 102')]
        data = svc.get_payments()['data']
        sug = data['payments'][0]['suggestion']
        assert [(s['bill_sid'], s['amount'], s['reason']) for s in sug] == [
            ('13', 5 * M, 'note'), ('11', 1 * M, 'oldest')]

    def test_suggestion_never_offers_a_bill_posted_after_the_payment(self, svc, st, repo):
        # The note names 102, but 102 was posted after the payment.
        repo.fetch_ledger_events.return_value = [
            _row('11', '100', 5 * M, '2026-10-01'), _row('13', '102', 5 * M, '2026-10-09'),
        ]
        repo.get_charge_payments.return_value = [self._meta('23', '202', 6 * M, note='HD 102')]
        sug = svc.get_payments()['data']['payments'][0]['suggestion']
        assert [(s['bill_sid'], s['amount'], s['reason']) for s in sug] == [('11', 5 * M, 'oldest')]

    def test_earlier_unmapped_payment_takes_its_share_first(self, svc, st, repo):
        # 31 pays part of bill 100; 32, a week later, names 100 and 102:
        # it is offered only what 31 left on 100, then 102.
        repo.fetch_ledger_events.return_value = [
            _row('11', '100', 10 * M, '2026-10-01'), _row('13', '102', 5 * M, '2026-10-02'),
        ]
        repo.get_charge_payments.return_value = [
            self._meta('32', '302', 8 * M, note='bill #100, #102', d='2026-10-12'),
            self._meta('31', '301', 6 * M, note='1 phan bill #100', d='2026-10-05'),
        ]
        sug = {p['payment_doc_sid']: [(s['bill_sid'], s['amount'], s['reason']) for s in p['suggestion']]
               for p in svc.get_payments()['data']['payments']}
        assert sug['31'] == [('11', 6 * M, 'note')]
        assert sug['32'] == [('11', 4 * M, 'note'), ('13', 4 * M, 'note')]
        # Reloading one row gives the same answer as the full list.
        row = svc._payment_row('32')
        assert [(s['bill_sid'], s['amount']) for s in row['suggestion']] == [('11', 4 * M), ('13', 4 * M)]

    def test_an_oldest_fill_does_not_carry_forward(self, svc, st, repo):
        # 31's note names nothing open, so it falls back to oldest (bill 100);
        # 32's note names 100 and still gets all of it.
        repo.fetch_ledger_events.return_value = [_row('11', '100', 10 * M, '2026-10-01')]
        repo.get_charge_payments.return_value = [
            self._meta('31', '301', 6 * M, note='lam lai bill #999', d='2026-10-05'),
            self._meta('32', '302', 10 * M, note='bill #100', d='2026-10-12'),
        ]
        sug = {p['payment_doc_sid']: [(s['bill_sid'], s['amount'], s['reason']) for s in p['suggestion']]
               for p in svc.get_payments()['data']['payments']}
        assert sug['31'] == [('11', 6 * M, 'oldest')]
        assert sug['32'] == [('11', 10 * M, 'note')]

    # --- Preview: Assign shows bills as they would stand after the drafts ---

    def _drafts(self, **by_payment):
        return {pay: [{'bill_sid': b, 'amount_applied': a, 'tender_category': 'cash_card', 'items': None}
                      for b, a in rows] for pay, rows in by_payment.items()}

    def test_preview_remaining_after_other_drafts(self, svc, st, repo):
        # Bill 100 (10M) and 101 (8M). Payment 21 is drafted 10M → 100, 22 drafted 3M → 101.
        repo.fetch_ledger_events.return_value = [
            _row('11', '100', 10 * M, '2026-10-01'), _row('12', '101', 8 * M, '2026-10-02'),
            _row('21', '200', -10 * M, '2026-10-05'), _row('22', '201', -3 * M, '2026-10-06'),
            _row('23', '202', -4 * M, '2026-10-07'),
        ]
        repo.get_charge_payments.return_value = [
            self._meta('21', '200', 10 * M, d='2026-10-05'), self._meta('22', '201', 3 * M, d='2026-10-06'),
            self._meta('23', '202', 4 * M, d='2026-10-07'),
        ]
        st['load_drafts'].return_value = self._drafts(**{'21': [('11', 10 * M)], '22': [('12', 3 * M)]})
        data = svc.get_payments()['data']
        prev = {b['bill_sid']: b['preview_remaining'] for b in data['bills']}
        assert prev == {'11': 0, '12': 5 * M}
        by = {p['payment_doc_sid']: p for p in data['payments']}
        assert by['21']['allocations'][0]['preview_applied'] == 10 * M
        # Unmapped 23 is offered only what is left: nothing on 100, 4M of 101's 5M.
        assert [(s['bill_sid'], s['amount']) for s in by['23']['suggestion']] == [('12', 4 * M)]
        # Nothing was written.
        st['write_snapshot'].assert_not_called()
        st['insert_run'].assert_not_called()

    def test_preview_applies_in_date_order_and_reports_what_fit(self, svc, st, repo):
        # Both 21 (5 Oct) and 22 (6 Oct) are drafted 8M to the 10M bill: 22 only fits 2M.
        repo.fetch_ledger_events.return_value = [
            _row('11', '100', 10 * M, '2026-10-01'),
            _row('21', '200', -8 * M, '2026-10-05'), _row('22', '201', -8 * M, '2026-10-06'),
        ]
        repo.get_charge_payments.return_value = [
            self._meta('22', '201', 8 * M, d='2026-10-06'), self._meta('21', '200', 8 * M, d='2026-10-05'),
        ]
        st['load_drafts'].return_value = self._drafts(**{'21': [('11', 8 * M)], '22': [('11', 8 * M)]})
        data = svc.get_payments()['data']
        assert data['bills'][0]['preview_remaining'] == 0
        by = {p['payment_doc_sid']: p['allocations'][0] for p in data['payments']}
        assert (by['21']['amount'], by['21']['preview_applied']) == (8 * M, 8 * M)
        assert (by['22']['amount'], by['22']['preview_applied']) == (8 * M, 2 * M)

    def test_preview_counts_voids_and_skips_remakes(self, svc, st, repo):
        repo.fetch_ledger_events.return_value = [
            _row('11', '100', 10 * M, '2026-10-01'), _row('21', '200', -6 * M, '2026-10-05'),
        ]
        repo.get_charge_payments.return_value = [self._meta('21', '200', 6 * M, d='2026-10-05')]
        st['load_drafts'].return_value = self._drafts(**{'21': [('11', 6 * M)]})
        st['load_remakes'].return_value = {'21': {'tagged_at': '2026-12-01', 'tagged_by': 'u'}}
        st['load_voids'].return_value = {'11': [{'void_id': 1, 'amount': 3 * M, 'reason': None,
                                                  'voided_at': '2026-12-01', 'voided_by': 'u'}]}
        assert svc.get_payments()['data']['bills'][0]['preview_remaining'] == 7 * M

    def test_bill_list_follows_the_preview(self, svc, st, repo):
        # 100 is cleared by a draft → still listed (the draft names it);
        # 101 was "paid" in the last run but its draft is gone → owing again, listed.
        repo.fetch_ledger_events.return_value = [
            _row('11', '100', 5 * M, '2026-10-01'), _row('12', '101', 5 * M, '2026-10-02'),
            _row('21', '200', -5 * M, '2026-10-05'),
        ]
        repo.get_charge_payments.return_value = [self._meta('21', '200', 5 * M, d='2026-10-05')]
        st['load_drafts'].return_value = self._drafts(**{'21': [('11', 5 * M)]})
        st['latest_run'].return_value = _run()
        st['snap_bills'].return_value = [{'bill_sid': '12', 'doc_no': '101', 'remaining': 0}]
        bills = {b['bill_sid']: b for b in svc.get_payments()['data']['bills']}
        assert bills['11']['preview_remaining'] == 0          # still listed: 21's draft names it
        assert bills['12']['preview_remaining'] == 5 * M
        st['load_drafts'].return_value = {}
        st['payments_changed_since'].return_value = set()
        # Nothing left and no draft naming it (voided in full) → not listed.
        repo.fetch_ledger_events.return_value = [
            _row('11', '100', 5 * M, '2026-10-01'), _row('12', '101', 5 * M, '2026-10-02')]
        repo.get_charge_payments.return_value = []
        st['snap_bills'].return_value = []
        st['load_voids'].return_value = {'11': [{'void_id': 1, 'amount': 5 * M, 'reason': None,
                                                  'voided_at': '2026-12-01', 'voided_by': 'u'}]}
        assert [b['bill_sid'] for b in svc.get_payments()['data']['bills']] == ['12']

    def test_exchange_is_two_bills_and_the_payment_its_real_money(self, svc, st, repo):
        """Customer F: #1144 keeps 449,168,050 of items, exchange #1175 is a
        61,771,500 bill, #1306 is worth 510,939,550 and the note suggests…"""
        from app.modules.account_payable import calculation as calc
        repo.fetch_ledger_events.return_value = calc.fold_returns(
            [_row('11', '1144', 590_403_200, '2024-11-18'),
             {**_row('21', '1306', -590_403_200, '2024-12-26'), 'account_funded': 590_403_200},
             _row('12', '678', 60 * M, '2024-06-01'),
             {**_row('22', '700', -60 * M, '2024-06-19'), 'account_funded': 60 * M}],
            [_ref('31', '1175', '11', '2024-11-25', returned=141_235_150, sold=61_771_500,
                  account_net=-79_463_650),
             _ref('32', '697', '12', '2024-06-18', returned=60 * M, account_net=-60 * M)])
        repo.get_charge_payments.return_value = [
            self._meta('21', '1306', 590_403_200, d='2024-12-26'),
            self._meta('22', '700', 60 * M, d='2024-06-19')]
        repo.get_tender_breakdowns.return_value = {'21': [
            {'tender_sid': 't1', 'tender_name': 'Charge', 'amount': -590_403_200},
            {'tender_sid': 't2', 'tender_name': 'Payment on Account', 'amount': 590_403_200}]}
        data = svc.get_payments()['data']
        assert [p['payment_doc_no'] for p in data['payments']] == ['1306']
        p = data['payments'][0]
        assert (p['amount'], p['retail_pro_amount']) == (510_939_550, 590_403_200)
        assert p['commission_releasing_amount'] == 510_939_550
        assert p['return_credit']['returns'][0] == {
            'doc_sid': '31', 'doc_no': '1175', 'date': '2024-11-25', 'bill_sid': '11',
            'amount': 79_463_650, 'bill_doc_no': '1144'}
        assert [(b['doc_no'], b['original']) for b in data['bills']] == [
            ('1144', 449_168_050), ('1175', 61_771_500)]
        assert [(s['bill_sid'], s['amount']) for s in p['suggestion']] == [
            ('11', 449_168_050), ('31', 61_771_500)]

    def test_bad_state(self, svc, st):
        assert svc.get_payments(state='nope')['success'] is False


# ----------------------------------------------------------------------
# Statement
# ----------------------------------------------------------------------

class TestStatement:

    def test_running_balance(self, svc, st):
        st['latest_run'].return_value = _run()
        st['snap_customers'].return_value = [{'customer_sid': 'C1', 'customer_name': 'Alice', 'owed': 7 * M}]
        st['snap_bills'].return_value = [
            {'bill_sid': '11', 'doc_no': '100', 'created_date': '2026-10-01', 'original': 10 * M,
             'remaining': 7 * M, 'status': 'partial'}]
        st['snap_applications'].return_value = [
            {'seq': 0, 'kind': 'return', 'doc_sid': 'R', 'doc_no': '150', 'date': '2026-10-02',
             'bill_sid': '11', 'tender_category': 'cash_card', 'amount': 1 * M, 'items': None},
            {'seq': 1, 'kind': 'payment', 'doc_sid': '21', 'doc_no': '200', 'date': '2026-10-05',
             'bill_sid': '11', 'tender_category': 'cash_card', 'amount': 2 * M, 'items': None},
        ]
        st['snap_payments'].return_value = [
            {'doc_sid': '21', 'doc_no': '200', 'kind': 'payment', 'date': '2026-10-05',
             'amount': 5 * M, 'applied': 2 * M, 'unassigned': 3 * M, 'remake': False}]
        data = svc.get_customer_statement('C1')['data']
        assert [(e['type'], e['amount'], e['balance']) for e in data['entries']] == [
            ('bill', 10 * M, 10 * M), ('return', -1 * M, 9 * M),
            ('payment', -2 * M, 7 * M), ('unassigned', 0, 7 * M)]
        assert data['entries'][-1]['unassigned'] == 3 * M

    def test_unknown_customer(self, svc, st):
        st['latest_run'].return_value = _run()
        assert svc.get_customer_statement('C9').get('not_found') is True


class TestBillItems:

    def test_live_items_with_rates(self, svc, st, repo):
        repo.get_bill_items.return_value = [
            {'bill_sid': '11', 'upc': 'U', 'revenue_with_vat': 5, 'qty': 1, 'employee_code': 'E1'}]
        st['load_auto_rates'].return_value = {('11', 'U'): {
            'revenue_type': 'jewelry', 'fp_or_md': None, 'effective_rate': 0.01}}
        out = svc.get_bill_items('11')
        assert out['success'] is True
        assert out['data'][0]['auto_release_rate'] == 0.01
        assert out['data'][0]['revenue_type'] == 'jewelry'

    def test_outstanding_after_other_payments_drafts(self, svc, st, repo):
        repo.get_bill_items.return_value = [
            {'bill_sid': '11', 'upc': 'A', 'revenue_with_vat': 6 * M, 'qty': 1},
            {'bill_sid': '11', 'upc': 'B', 'revenue_with_vat': 4 * M, 'qty': 1},
        ]
        st['latest_run'].return_value = {'id': 4}
        st['snap_bills'].return_value = [{'bill_sid': '11', 'original': 10 * M, 'returned': 0}]
        st['load_drafts'].return_value = {
            '21': [{'bill_sid': '11', 'amount_applied': 5 * M, 'tender_category': 'cash_card',
                    'items': [{'upc': 'A', 'amount_assigned': 5 * M}]}],
            # proportional (3.6.0): 1M spreads over what is still open after
            # #21 — A 1M, B 4M — so A takes 0.2M and B 0.8M
            '22': [{'bill_sid': '11', 'amount_applied': 1 * M, 'tender_category': 'cash_card',
                    'items': None}],
            '23': [{'bill_sid': '12', 'amount_applied': 9 * M, 'tender_category': 'cash_card',
                    'items': None}],
        }
        rows = {i['upc']: i for i in svc.get_bill_items('11')['data']}
        assert (rows['A']['paid_elsewhere'], rows['A']['outstanding']) == (5_200_000, 800_000)
        assert (rows['B']['paid_elsewhere'], rows['B']['outstanding']) == (800_000, 3_200_000)
        # Editing #21 itself: its own draft is left out.
        rows = {i['upc']: i for i in svc.get_bill_items('11', '21')['data']}
        assert rows['A']['outstanding'] == 5_400_000

    def test_outstanding_never_below_zero(self, svc, st, repo):
        repo.get_bill_items.return_value = [{'bill_sid': '11', 'upc': 'A', 'revenue_with_vat': 1 * M}]
        st['load_drafts'].return_value = {'21': [
            {'bill_sid': '11', 'amount_applied': 3 * M, 'tender_category': 'cash_card',
             'items': [{'upc': 'A', 'amount_assigned': 3 * M}]}]}
        row = svc.get_bill_items('11', '22')['data'][0]
        assert (row['paid_elsewhere'], row['outstanding']) == (1 * M, 0)

    def test_bad_payment_sid(self, svc, st):
        assert svc.get_bill_items('11', 'x')['success'] is False

    def test_no_lines_is_not_found(self, svc, st):
        assert svc.get_bill_items('11').get('not_found') is True

    def _exchange(self, repo):
        from app.modules.account_payable import calculation as calc
        refs = [_ref('31', '1175', '11', '2024-11-25', returned=5 * M, sold=2 * M,
                     account_net=-3 * M)]
        repo.get_ref_linked_docs.return_value = refs
        repo.fetch_ledger_events.return_value = calc.fold_returns(
            [_row('11', '1144', 11 * M, '2024-11-18')], refs)
        repo.get_bill_items.side_effect = lambda sids, item_type=1, strict=False: [
            r for r in ([
                {'bill_sid': '11', 'upc': 'U1', 'revenue_with_vat': 6 * M, 'qty': 1, 'employee_code': 'E1'},
                {'bill_sid': '11', 'upc': 'U2', 'revenue_with_vat': 5 * M, 'qty': 1, 'employee_code': 'E2'},
                {'bill_sid': '31', 'upc': 'U3', 'revenue_with_vat': 2 * M, 'qty': 1, 'employee_code': 'E1'},
            ] if item_type == 1 else [
                {'bill_sid': '31', 'upc': 'U2', 'revenue_with_vat': -5 * M, 'qty': -1, 'employee_code': 'E2'},
            ]) if r['bill_sid'] in sids]

    def test_picker_lists_only_kept_items(self, svc, st, repo):
        self._exchange(repo)
        assert [i['upc'] for i in svc.get_bill_items('11')['data']] == ['U1']

    def test_bill_detail_drops_returned_items_and_shows_the_return(self, svc, st, repo):
        self._exchange(repo)
        d = svc.get_bill_detail('11')['data']
        assert (d['original'], d['retail_pro_original']) == (6 * M, 11 * M)
        assert [i['upc'] for i in d['items']] == ['U1']
        assert [(i['upc'], i['revenue']) for i in d['returned_items']] == [('U2', 5 * M)]
        assert d['item_returns'][0]['doc_no'] == '1175'
        e = svc.get_bill_detail('31')['data']
        assert (e['original'], e['exchange_of']) == (2 * M, {'bill_sid': '11', 'doc_no': '1144'})
        assert [i['upc'] for i in e['items']] == ['U3']
        stmt = svc.get_customer_statement('C1')['data']['entries']
        assert [(x['doc_no'], x['amount'], x['retail_pro_amount']) for x in stmt] == [
            ('1144', 6 * M, 11 * M), ('1175', 2 * M, 0)]


# ---------------------------------------------------------------------
# Overview before the first Calculate: the baseline
# ---------------------------------------------------------------------

@pytest.fixture(autouse=True)
def clear_baseline_cache():
    service_mod._baseline_cache.update(at=0.0, snap=None)
    yield
    service_mod._baseline_cache.update(at=0.0, snap=None)


class TestBaselineBeforeFirstRun:
    """No successful run yet → the overview shows confirmed facts only:
    every bill as recorded, returns applied, drafts/voids/remakes ignored."""

    DRAFT = {'21': [{'bill_sid': '11', 'amount_applied': 50 * M, 'tender_category': 'cash_card', 'items': None}]}

    def test_customers_ignore_drafts(self, svc, st):
        st['load_drafts'].return_value = self.DRAFT
        res = svc.get_customer_overview()
        assert res['success']
        by = {c['customer_sid']: c for c in res['data']['customers']}
        assert by['C1']['owed'] == 50 * M           # the draft is not applied
        assert by['C1']['unassigned'] == 70 * M      # both payments still unassigned
        assert by['C2']['owed'] == 8 * M
        assert [c['customer_sid'] for c in res['data']['customers']] == ['C1', 'C2']
        assert res['data']['calc']['baseline'] is True
        st['snap_customers'].assert_not_called()

    def test_returns_are_applied(self, svc, st, repo):
        repo.fetch_ledger_events.return_value = [
            _row('11', '100', 50 * M, '2026-10-01'),
            _row('31', '300', -5 * M, '2026-10-03', receipt_type=1, ref='11'),
        ]
        c1 = svc.get_customer_overview()['data']['customers'][0]
        assert c1['owed'] == 45 * M

    def test_voids_and_remakes_ignored(self, svc, st):
        st['load_voids'].return_value = {'11': [{'void_id': '5', 'amount': 10 * M, 'reason': None,
                                                 'voided_at': '2026-12-01', 'voided_by': 'm'}]}
        st['load_remakes'].return_value = {'21': {'tagged_at': '2026-12-01', 'tagged_by': 'm'}}
        detail = svc.get_bill_detail('11')
        assert detail['success']
        d = detail['data']
        assert (d['remaining'], d['voided'], d['run_id']) == (50 * M, 0, None)
        assert d['voids'][0]['pending'] is True

    def test_statement_and_employees_work(self, svc, st):
        stmt = svc.get_customer_statement('C1')
        assert stmt['success']
        assert stmt['data']['entries'][0]['type'] == 'bill'
        assert stmt['data']['entries'][-1]['balance'] == 50 * M
        assert svc.get_employee_overview()['success']
        assert svc.get_employee_bills('E1') == {'success': True, 'data': []}

    def test_cached_between_reads(self, svc, st, repo):
        svc.get_customer_overview()
        svc.get_customer_statement('C1')
        assert repo.fetch_ledger_events.call_count == 1

    def test_after_a_run_the_snapshot_is_read(self, svc, st, repo):
        st['latest_run'].return_value = {'id': 3, 'run_at': 'x', 'run_by': 'm', 'log_cutoff_id': 0,
                                          'ledger_max_post_date': None, 'summary': {}}
        st['snap_customers'].return_value = [{'customer_sid': 'C1', 'owed': 1}]
        res = svc.get_customer_overview()
        assert res['data']['customers'] == [{'customer_sid': 'C1', 'owed': 1}]
        assert res['data']['calc']['baseline'] is False
        repo.fetch_ledger_events.assert_not_called()
