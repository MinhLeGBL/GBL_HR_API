"""Convert RTV to sale (tracking_system 1.2.0, user 2026-12-28).

"sometime i allow item to be transfered to HQ then return to the supplier but
that actually a sale". The user finds the return-to-supplier (RTV) line, says
it was sold, picks the store and the salesperson who gets the commission, and
enters the revenue received. Whole line only; date defaults to the RTV's.
"""
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from app.modules.tracking_system.service import (
    RTV_SALE_MIN_DATE, TrackingSystemService, parse_rtv_no,
)

PG = 'app.modules.tracking_system.service.get_postgres_connection'
ORA = 'app.modules.tracking_system.service.get_oracle_connection'

BIG = 900000000000000101          # > 2**53: must survive as a string
EMP = 900000000000000202
TODAY = date(2026, 12, 28)


def _ora(rows_per_call):
    """Oracle mock: each execute() makes the next list in `rows_per_call` current."""
    conn = MagicMock()
    cur = conn.cursor.return_value
    state = {'rows': []}
    calls = iter(rows_per_call)
    sqls = []

    def execute(sql, binds=None):
        sqls.append((sql, binds))
        state['rows'] = next(calls)
        cols = list(state['rows'][0].keys()) if state['rows'] else ['x']
        cur.description = [(c.upper(),) for c in cols]

    cur.execute.side_effect = execute
    cur.fetchall.side_effect = lambda: [tuple(r.values()) for r in state['rows']]
    cur.sqls = sqls
    return conn, cur


def _pg(fetchone=None, fetchall=None):
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    if fetchone is not None:
        cur.fetchone.side_effect = list(fetchone)
    if fetchall is not None:
        cur.fetchall.return_value = fetchall
    cur.rowcount = 1
    return conn, cur


RTV_ROW = {'line_id': BIG, 'voucher_id': BIG + 1, 'rtv_no': 2029, 'rtv_date': '2026-12-14',
           'rtv_store': 'HQ', 'rtv_note': None, 'item_sid': BIG + 2, 'upc': '235406',
           'alu': 'TED-PF27-WJEW-EAR', 'description': 'EARRING', 'brand': 'TED MUEHLING ',
           'department': 'WJEW', 'season': 'PF27', 'qty': 1, 'retail_price': 395000000,
           'retail_ex_vat': 365740740.7407, 'cost': 180000000, 'slipped_from': 'RHN'}
STORES = [{'store_code': s} for s in ('HQ', 'RWD', 'RWR', 'RHN')]
EMPLOYEES = [{'employee_sid': EMP, 'username': 'SALES_TWO', 'name': 'Sales Two', 'base_store': 'RHN'}]


def _line(**kw):
    return {'line_id': str(BIG), 'entered_revenue': 300000000, 'store': 'RHN',
            'employee_sid': str(EMP), **kw}


@pytest.fixture
def svc():
    return TrackingSystemService()


class TestParsing:

    @pytest.mark.parametrize('q,expected', [
        ('RTV-2055', 2055), ('rtv 2055', 2055), ('RTV2055', 2055), ('2055', 2055),
        ('RWP-556', None), ('CGC', None), ('RTV-', None),
    ])
    def test_parse_rtv_no(self, q, expected):
        assert parse_rtv_no(q) == expected


class TestSearch:

    def test_an_rtv_number_and_a_upc_are_both_searched_rtv_first(self, svc):
        older = {**RTV_ROW, 'line_id': BIG + 10, 'rtv_no': 1500, 'rtv_date': '2026-12-20'}
        conn, cur = _ora([[RTV_ROW], [{'sid': BIG + 2}], [older, RTV_ROW]])
        with patch(ORA, return_value=conn):
            r = svc.search_rtv('2029')
        assert r['success'] is True
        assert [l['rtv_no'] for l in r['lines']] == [2029, 1500]
        first = r['lines'][0]
        assert first['line_id'] == str(BIG) and first['voucher_id'] == str(BIG + 1)
        assert first['brand'] == 'TED MUEHLING' and first['slipped_from'] == 'RHN'
        assert first['retail_ex_vat'] == 365740740.74
        assert cur.sqls[0][1] == {'rtv_no': 2029, 'lim': 100}

    def test_rtv_prefix_skips_the_upc_alu_search(self, svc):
        conn, cur = _ora([[RTV_ROW]])
        with patch(ORA, return_value=conn):
            r = svc.search_rtv('RTV-2029')
        assert len(r['lines']) == 1 and len(cur.sqls) == 1

    def test_an_alu_fragment_searches_items_only(self, svc):
        conn, cur = _ora([[{'sid': BIG + 2}], [RTV_ROW]])
        with patch(ORA, return_value=conn):
            r = svc.search_rtv('TED-PF27')
        assert len(r['lines']) == 1 and 'vh.vou_no = :rtv_no' not in cur.sqls[0][0]

    @pytest.mark.parametrize('q', [None, '', 'a', 'x' * 51])
    def test_query_length_is_checked_before_oracle(self, svc, q):
        with patch(ORA) as ora:
            assert svc.search_rtv(q)['code'] == 'INVALID_INPUT'
        ora.assert_not_called()

    def test_only_posted_rtvs_not_reversed_slips(self, svc):
        from app.modules.tracking_system.queries import TrackingQueries as T
        sql = ' '.join(T.RTV_LINES_FOR_NO.split())
        assert 'vh.vou_type = 1 AND NVL(vh.slip_flag, 0) = 0' in sql
        assert 'vh.status = 4 AND vh.held = 0' in sql


class TestOptions:

    def test_stores_and_active_salespeople(self, svc):
        conn, _ = _ora([STORES, EMPLOYEES])
        with patch(ORA, return_value=conn):
            r = svc.rtv_options()
        assert r['stores'] == ['HQ', 'RWD', 'RWR', 'RHN']
        assert r['employees'] == [{'employee_sid': str(EMP), 'username': 'SALES_TWO',
                                   'name': 'Sales Two', 'base_store': 'RHN'}]


class TestImport:

    def _run(self, svc, lines, rtv_rows=(RTV_ROW,), pg_inserted=True):
        ora, cur = _ora([STORES, EMPLOYEES, *[[r] if r else [] for r in rtv_rows]])
        pg, pgcur = _pg(fetchone=[(pg_inserted,)] * 5)
        with patch(ORA, return_value=ora), patch(PG, return_value=pg):
            return svc.import_rtv(5, lines, today=TODAY), pgcur

    def test_the_whole_line_is_saved_with_the_users_store_and_salesperson(self, svc):
        r, pgcur = self._run(svc, [_line(sale_date='2026-12-10')])
        assert r == {'success': True, 'inserted': 1, 'updated': 0}
        sql, vals = pgcur.execute.call_args.args
        assert 'INSERT INTO tracking_rtv_sales' in sql and 'ON CONFLICT (line_id)' in sql
        cols = sql[sql.index('(') + 1:sql.index(')')].split(', ')
        row = dict(zip(cols, vals))
        assert row['line_id'] == BIG and row['voucher_id'] == BIG + 1 and row['item_sid'] == BIG + 2
        assert row['store'] == 'RHN' and row['employee_sid'] == EMP
        assert row['employee_username'] == 'SALES_TWO' and row['employee_name'] == 'Sales Two'
        assert row['sale_date'] == date(2026, 12, 10) and row['rtv_no'] == 2029
        assert row['qty'] == 1 and row['entered_revenue'] == Decimal('300000000')
        assert row['retail_ex_vat'] == 365740740.74
        assert row['created_by'] == 5

    def test_sale_date_defaults_to_the_rtv_date(self, svc):
        _, pgcur = self._run(svc, [_line()])
        sql, vals = pgcur.execute.call_args.args
        cols = sql[sql.index('(') + 1:sql.index(')')].split(', ')
        assert dict(zip(cols, vals))['sale_date'] == date(2026, 12, 14)

    def test_store_is_normalised(self, svc):
        _, pgcur = self._run(svc, [_line(store=' rhn ')])
        sql, vals = pgcur.execute.call_args.args
        cols = sql[sql.index('(') + 1:sql.index(')')].split(', ')
        assert dict(zip(cols, vals))['store'] == 'RHN'

    @pytest.mark.parametrize('kw,error', [
        ({'store': None}, 'Pick a store'),
        ({'store': 'XXX'}, 'Pick a store'),
        ({'employee_sid': None}, 'Pick an active salesperson'),
        ({'employee_sid': '123'}, 'Pick an active salesperson'),
        ({'entered_revenue': -1}, 'entered_revenue must be 0 or more'),
        ({'entered_revenue': 'abc'}, 'entered_revenue must be 0 or more'),
        ({'line_id': 12.5}, 'line_id must be a SID string'),
        ({'sale_date': '28/12/2026'}, 'sale_date must be yyyy-mm-dd'),
    ])
    def test_bad_rows_are_rejected_without_writing(self, svc, kw, error):
        ora, _ = _ora([STORES, EMPLOYEES])
        with patch(ORA, return_value=ora), patch(PG) as pg:
            r = svc.import_rtv(5, [_line(**kw)], today=TODAY)
        assert r['code'] == 'INVALID_INPUT' and r['errors'][0]['error'] == error
        pg.assert_not_called()

    @pytest.mark.parametrize('sale_date', ['2026-12-29', '2023-12-31'])
    def test_sale_date_must_be_reportable_and_not_future(self, svc, sale_date):
        ora, _ = _ora([STORES, EMPLOYEES, [RTV_ROW]])
        with patch(ORA, return_value=ora), patch(PG) as pg:
            r = svc.import_rtv(5, [_line(sale_date=sale_date)], today=TODAY)
        assert r['errors'][0]['error'] == (
            f'sale_date must be between {RTV_SALE_MIN_DATE.isoformat()} and today')
        pg.assert_not_called()

    def test_not_an_rtv_line(self, svc):
        ora, _ = _ora([STORES, EMPLOYEES, []])
        with patch(ORA, return_value=ora), patch(PG) as pg:
            r = svc.import_rtv(5, [_line()], today=TODAY)
        assert r['errors'][0]['error'] == 'RTV line not found in Oracle'
        pg.assert_not_called()

    def test_the_same_line_twice(self, svc):
        ora, _ = _ora([STORES, EMPLOYEES, [RTV_ROW]])
        with patch(ORA, return_value=ora), patch(PG) as pg:
            r = svc.import_rtv(5, [_line(), _line()], today=TODAY)
        assert r['errors'] == [{'index': 1, 'line_id': str(BIG), 'error': 'Same RTV line as row 1'}]
        pg.assert_not_called()

    @pytest.mark.parametrize('lines', [None, [], 'x', [{}] * 1001])
    def test_body_shape(self, svc, lines):
        with patch(ORA) as ora:
            assert svc.import_rtv(5, lines, today=TODAY)['code'] == 'INVALID_INPUT'
        ora.assert_not_called()


class TestListAndDelete:

    def test_list_sends_sids_as_strings(self, svc):
        row = (1, BIG, BIG + 1, 2029, date(2026, 12, 14), date(2026, 12, 10), 'RHN', EMP,
               'SALES_TWO', 'Sales Two', BIG + 2, '235406', 'TED-PF27-WJEW-EAR', 'EARRING',
               'TED MUEHLING', 'WJEW', 'PF27', Decimal('1'), Decimal('395000000'),
               Decimal('365740740.74'), Decimal('300000000'), None)
        pg, _ = _pg(fetchall=[row])
        with patch(PG, return_value=pg):
            r = svc.list_rtv()
        out = r['rows'][0]
        assert out['line_id'] == str(BIG) and out['voucher_id'] == str(BIG + 1)
        assert out['employee_sid'] == str(EMP) and out['item_sid'] == str(BIG + 2)
        assert out['sale_date'] == '2026-12-10' and out['entered_revenue'] == 300000000.0

    def test_delete(self, svc):
        pg, cur = _pg()
        with patch(PG, return_value=pg):
            assert svc.delete('rtv', 3) == {'success': True}
        assert cur.execute.call_args.args == ('DELETE FROM tracking_rtv_sales WHERE id = %s', (3,))


class TestFeeds:

    ROW = (BIG, 2029, date(2026, 12, 10), 'RHN', EMP, 'SALES_TWO', BIG + 2, Decimal('1'),
           Decimal('365740740.74'), Decimal('300000000'))

    def test_commission_reads_the_period_only(self, svc):
        pg, cur = _pg(fetchall=[self.ROW])
        with patch(PG, return_value=pg):
            r = svc.rtv_sales(date(2026, 12, 1), date(2026, 12, 31))
        assert r == [{'line_id': BIG, 'rtv_no': 2029, 'sale_date': '2026-12-10', 'store': 'RHN',
                      'employee_sid': EMP, 'employee_username': 'SALES_TWO', 'item_sid': BIG + 2,
                      'qty': 1.0, 'retail_ex_vat': 365740740.74, 'entered_revenue': 300000000.0}]
        sql, binds = cur.execute.call_args.args
        assert 'WHERE sale_date BETWEEN %s AND %s' in sql
        assert binds == [date(2026, 12, 1), date(2026, 12, 31)]

    def test_commission_feed_failure_is_none(self, svc):
        with patch(PG, return_value=None):
            assert svc.rtv_sales(date(2026, 12, 1), date(2026, 12, 31)) is None
