"""
Unit tests for the v3.0.0 Oracle repository (strict loads, IN chunking,
item_type) and the Postgres `store` helpers.
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from app.modules.account_payable import store
from app.modules.account_payable.repository import (
    IN_CHUNK_SIZE, AccountPayableRepository, OracleLoadError,
)

REPO_CONN = 'app.modules.account_payable.repository.get_oracle_connection'


def _oracle(rows_per_call, columns):
    """An Oracle connection factory whose cursor returns `rows_per_call`
    (a list of row lists, one per execute)."""
    calls = []
    batches = iter(rows_per_call)

    def factory():
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.description = [(c,) for c in columns]

        def execute(sql, binds=None):
            calls.append((sql, binds))
            cursor.fetchall.return_value = next(batches)
        cursor.execute.side_effect = execute
        return conn
    return factory, calls


class TestRepository:

    def test_ledger_stringifies_sids(self):
        factory, _ = _oracle([[(123456789012345678, 98765, 5, None)], []],
                             ['DOC_SID', 'CUSTOMER_SID', 'DOC_NO', 'REF_SALE_SID'])
        with patch(REPO_CONN, side_effect=factory):
            rows = AccountPayableRepository().fetch_ledger_events()
        assert rows == [{'doc_sid': '123456789012345678', 'customer_sid': '98765',
                         'doc_no': '5', 'ref_sale_sid': None, 'account_funded': 0}]

    def test_ledger_query_selects_receipt_type(self):
        assert 'receipt_type' in AccountPayableRepository().queries.ORACLE_ALL_CHARGE_LEDGER

    def test_non_strict_failure_returns_empty(self):
        with patch(REPO_CONN, return_value=None):
            assert AccountPayableRepository().fetch_ledger_events() == []

    def test_strict_failure_raises(self):
        with patch(REPO_CONN, return_value=None):
            with pytest.raises(OracleLoadError):
                AccountPayableRepository().fetch_ledger_events(strict=True)

    def test_strict_query_error_raises(self):
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value.execute.side_effect = RuntimeError('ORA-1')
        with patch(REPO_CONN, return_value=conn):
            with pytest.raises(OracleLoadError, match='ORA-1'):
                AccountPayableRepository().get_bill_items(['1'], strict=True)

    def test_items_are_chunked_and_typed(self):
        sids = [str(i) for i in range(1, IN_CHUNK_SIZE + 6)]
        factory, calls = _oracle(
            [[(1, 'U1 ', None, None)], [(2, 'U2', None, None)]],
            ['BILL_SID', 'UPC', 'SALE_ID', 'EMPLOYEE_SID'],
        )
        with patch(REPO_CONN, side_effect=factory):
            rows = AccountPayableRepository().get_bill_items(sids, item_type=2)
        assert len(calls) == 2
        assert len([k for k in calls[0][1] if k.startswith('s')]) == IN_CHUNK_SIZE
        assert len([k for k in calls[1][1] if k.startswith('s')]) == 5
        assert all(b['item_type'] == 2 for _, b in calls)
        assert ':item_type' in calls[0][0]
        assert [r['upc'] for r in rows] == ['U1', 'U2']

    def test_partial_chunk_failure_is_empty_when_not_strict(self):
        calls = {'n': 0}

        def factory():
            calls['n'] += 1
            return MagicMock() if calls['n'] == 1 else None
        with patch(REPO_CONN, side_effect=factory):
            repo = AccountPayableRepository()
            assert repo.get_bill_items([str(i) for i in range(IN_CHUNK_SIZE + 1)]) == []

    @pytest.mark.parametrize('kw,err', [
        ({'bill_sids': ['1x']}, 'numeric'),
        ({'bill_sids': ['1'], 'item_type': 3}, 'item_type'),
    ])
    def test_item_validation(self, kw, err):
        with pytest.raises(ValueError, match=err):
            AccountPayableRepository().get_bill_items(**kw)

    def test_empty_items_skip_oracle(self):
        with patch(REPO_CONN) as g:
            assert AccountPayableRepository().get_bill_items([]) == []
            g.assert_not_called()

    def test_docs_since(self):
        factory, calls = _oracle([[(4,)]], ['N'])
        with patch(REPO_CONN, side_effect=factory):
            assert AccountPayableRepository().count_ledger_docs_since('2026-12-01') == 4
        assert calls[0][1] == {'since': '2026-12-01'}
        assert AccountPayableRepository().count_ledger_docs_since(None) is None


class TestStore:

    def test_load_drafts_groups_items_in_save_order(self):
        cur = MagicMock()
        cur.fetchall.return_value = [
            (1, 'P', 'B1', 100, 'cash_card', 'U1', 0, 60),
            (1, 'P', 'B1', 100, 'cash_card', 'U2', 1, 40),
            (2, 'P', 'B2', 50, None, None, None, None),
        ]
        assert store.load_drafts(cur) == {'P': [
            {'bill_sid': 'B1', 'amount_applied': 100, 'tender_category': 'cash_card',
             'items': [{'upc': 'U1', 'amount_assigned': 60}, {'upc': 'U2', 'amount_assigned': 40}]},
            {'bill_sid': 'B2', 'amount_applied': 50, 'tender_category': 'cash_card', 'items': None},
        ]}

    def test_replace_drafts_writes_parents_then_items(self):
        cur = MagicMock()
        cur.fetchone.side_effect = [(11,), (12,)]
        store.replace_drafts(cur, 'P', [('B1', 100, 'cash_card', [('U1', 60), ('U2', 40)]),
                                        ('B2', 5, 'gift_certificate', None)], 3)
        sqls = [c.args[0] for c in cur.execute.call_args_list]
        assert 'DELETE FROM payable_reconciliations' in sqls[0]
        assert sum('INSERT INTO payable_reconciliations' in s for s in sqls) == 2
        item_calls = [c.args[1] for c in cur.execute.call_args_list
                      if 'payable_reconciliation_items' in c.args[0]]
        assert item_calls == [(11, 'U1', 0, 60), (11, 'U2', 1, 40)]

    def test_latest_run_parses_summary(self):
        cur = MagicMock()
        cur.fetchone.return_value = (3, None, 'u', 'success', 9, None, json.dumps({'total_owed': 5}))
        run = store.latest_run(cur)
        assert (run['id'], run['log_cutoff_id'], run['summary']) == (3, 9, {'total_owed': 5})

    def test_latest_run_none(self):
        cur = MagicMock()
        cur.fetchone.return_value = None
        assert store.latest_run(cur) is None

    def test_write_snapshot_writes_every_table(self):
        cur = MagicMock()
        result = {
            'bills': {'B': {'bill_sid': 'B', 'doc_no': '1', 'store': 'RWD', 'customer_sid': 'C',
                            'customer_name': 'A', 'created_date': '2026-01-01', 'post_month': '2026-01',
                            'original': 10, 'paid': 5, 'returned': 0, 'voided': 0, 'remaining': 5,
                            'status': 'partial', 'last_payment_date': None, 'sale_total_amt': 10}},
            'applications': [{'kind': 'payment', 'source': 'manual', 'doc_sid': 'P', 'doc_no': '2',
                              'date': '2026-01-02', 'bill_sid': 'B', 'tender_category': 'cash_card',
                              'amount': 5, 'items': [{'upc': 'U', 'amount_assigned': 5}]}],
            'payments': [], 'release': [], 'employees': [], 'employee_bills': [],
            'customers': [{'customer_sid': None, 'customer_name': None, 'owed': 5, 'bills': 1,
                           'open_bills': 1, 'oldest_age_days': 0, 'last_payment_date': None,
                           'credit': 0, 'unassigned': 0}],
        }
        store.write_snapshot(cur, 7, result)
        tables = [c.args[0].split('INTO')[1].split('(')[0].strip() for c in cur.executemany.call_args_list]
        assert tables == ['payable_snap_bills', 'payable_snap_applications', 'payable_snap_payments',
                          'payable_snap_release', 'payable_snap_employees',
                          'payable_snap_employee_bills', 'payable_snap_customers']
        app_row = cur.executemany.call_args_list[1].args[1][0]
        assert json.loads(app_row[10]) == [{'upc': 'U', 'amount_assigned': 5}]
        assert cur.executemany.call_args_list[6].args[1][0][1] == ''   # walk-in key

    def test_payment_lock_uses_hashtext_key(self):
        cur = MagicMock()
        store.lock_payment(cur, '21')
        assert "hashtext('ap:' || %s)" in cur.execute.call_args.args[0]
        assert cur.execute.call_args.args[1] == ('21',)


def test_payment_list_has_the_ledger_scope():
    """The Assign list and the ledger must cover the same payments: same
    active-customer scope, and no date floor on the payment itself (a
    24-month floor hid older payments the statement counts as unassigned)."""
    from app.modules.account_payable.queries import AccountPayableQueries as Q

    def cte(sql):
        return ' '.join(sql.split('active_customers AS (', 1)[1].split(')', 1)[0].split())

    assert cte(Q.ORACLE_CHARGE_PAYMENTS) == cte(Q.ORACLE_ALL_CHARGE_LEDGER)
    main = Q.ORACLE_CHARGE_PAYMENTS.split('FROM DOCUMENT d', 1)[1]
    assert 'ADD_MONTHS' not in main
    assert 'active_customers' in main


def test_owed_at_month_end_takes_off_only_payments_before_next_month():
    cur = MagicMock()
    cur.fetchall.return_value = [('11', 30_000_000), ('12', -5)]
    out = store.snap_owed_at_month_end(cur, 8, '2026-04', '2026-05-01')
    sql, params = cur.execute.call_args.args
    assert "a.kind = 'payment' AND a.applied_date < %s" in sql
    assert 'b.post_month = %s' in sql
    assert params == ('2026-05-01', 8, '2026-04')
    assert out == {'11': 30_000_000, '12': 0}
