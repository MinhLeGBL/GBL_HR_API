"""Convert to sale (tracking_system 1.2.0, user 2026-12-28 / 2026-12-29).

"sometime i allow item to be transfered to HQ then return to the supplier but
that actually a sale", and "some item are transfered to LOA and kept there even
though they are sale". The user finds the return-to-supplier (RTV) line or the
transfer-slip line into LOA, says it was sold, picks the store and the
salesperson who gets the commission, and enters the revenue received. Whole
line only; the date defaults to the document's.
"""
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from app.modules.tracking_system.service import (
    CONVERTED_SALE_MIN_DATE, HOLD_STORE, TrackingSystemService, doc_label, parse_doc_no,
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


_ITEM = {'item_sid': BIG + 2, 'upc': '235406', 'alu': 'TED-PF27-WJEW-EAR',
         'description': 'EARRING', 'brand': 'TED MUEHLING ', 'department': 'WJEW',
         'season': 'PF27', 'qty': 1, 'retail_price': 395000000,
         'retail_ex_vat': 365740740.7407}
RTV_ROW = {'source': 'rtv', 'line_id': BIG, 'doc_id': BIG + 1, 'doc_no': 2029,
           'doc_date': '2026-12-14', 'doc_store': 'HQ', 'doc_to_store': None, 'doc_note': None,
           **_ITEM, 'from_store': 'RHN', 'left_on': None, 'left_to': None}
SLIP_ROW = {**RTV_ROW, 'source': 'slip', 'line_id': BIG + 5, 'doc_id': BIG + 6, 'doc_no': 2494,
            'doc_date': '2026-12-26', 'doc_store': 'RWR', 'doc_to_store': 'LOA',
            'from_store': 'RWR', 'left_on': '2027-01-05', 'left_to': 'RWR'}
STORES = [{'store_code': s} for s in ('HQ', 'RWD', 'RWR', 'RHN')]
EMPLOYEES = [{'employee_sid': EMP, 'username': 'SALES_TWO', 'name': 'Sales Two', 'base_store': 'RHN'}]


def _line(**kw):
    return {'source': 'rtv', 'line_id': str(BIG), 'entered_revenue': 300000000, 'store': 'RHN',
            'employee_sid': str(EMP), **kw}


def _saved(pgcur):
    sql, vals = pgcur.execute.call_args.args
    cols = sql[sql.index('(') + 1:sql.index(')')].split(', ')
    return sql, dict(zip(cols, vals))


@pytest.fixture
def svc():
    return TrackingSystemService()


class TestParsing:

    @pytest.mark.parametrize('q,expected', [
        ('RTV-2055', ('rtv', None, 2055)), ('rtv 2055', ('rtv', None, 2055)),
        ('RTV2055', ('rtv', None, 2055)), ('2055', (None, None, 2055)),
        ('SLIP-RWR-2494', ('slip', 'RWR', 2494)), ('slip rwr 2494', ('slip', 'RWR', 2494)),
        ('SLIP-2494', ('slip', None, 2494)), ('SLIP2494', ('slip', None, 2494)),
        ('RTV-RWR-2055', None), ('RWP-556', None), ('CGC', None), ('RTV-', None),
    ])
    def test_parse_doc_no(self, q, expected):
        assert parse_doc_no(q) == expected

    @pytest.mark.parametrize('args,label', [
        (('rtv', 2029, 'HQ'), 'RTV-2029'), (('slip', 2494, 'RWR'), 'SLIP-RWR-2494'),
        (('slip', 2494, None), 'SLIP-2494'), (('rtv', None, 'HQ'), None),
    ])
    def test_doc_label(self, args, label):
        assert doc_label(*args) == label


class TestSearch:

    def test_a_bare_number_searches_rtvs_slips_and_upcs_document_first(self, svc):
        older = {**RTV_ROW, 'line_id': BIG + 10, 'doc_no': 1500, 'doc_date': '2026-12-20'}
        conn, cur = _ora([[RTV_ROW], [], [{'sid': BIG + 2}], [older, RTV_ROW], []])
        with patch(ORA, return_value=conn):
            r = svc.search_convertible('2029')
        assert r['success'] is True and r['hold_store'] == HOLD_STORE
        assert [l['bill'] for l in r['lines']] == ['RTV-2029', 'RTV-1500']
        first = r['lines'][0]
        assert first['line_id'] == str(BIG) and first['doc_id'] == str(BIG + 1)
        assert first['source'] == 'rtv' and first['from_store'] == 'RHN'
        assert first['brand'] == 'TED MUEHLING' and first['retail_ex_vat'] == 365740740.74
        assert cur.sqls[0][1] == {'doc_no': 2029, 'lim': 100}
        assert cur.sqls[1][1] == {'doc_no': 2029, 'doc_store': None, 'hold_store': 'LOA', 'lim': 100}

    def test_rtv_prefix_searches_rtv_numbers_only(self, svc):
        conn, cur = _ora([[RTV_ROW]])
        with patch(ORA, return_value=conn):
            r = svc.search_convertible('RTV-2029')
        assert len(r['lines']) == 1 and len(cur.sqls) == 1

    def test_slip_prefix_with_store_searches_that_slip_only(self, svc):
        conn, cur = _ora([[SLIP_ROW]])
        with patch(ORA, return_value=conn):
            r = svc.search_convertible('SLIP-RWR-2494')
        (line,) = r['lines']
        assert len(cur.sqls) == 1 and 's.slip_no = :doc_no' in cur.sqls[0][0]
        assert cur.sqls[0][1] == {'doc_no': 2494, 'doc_store': 'RWR', 'hold_store': 'LOA', 'lim': 100}
        assert line['bill'] == 'SLIP-RWR-2494' and line['doc_to_store'] == 'LOA'
        # The item went back out of LOA later: a warning for the user.
        assert line['left_on'] == '2027-01-05' and line['left_to'] == 'RWR'

    def test_the_same_sid_as_rtv_and_slip_lines_stays_two_lines(self, svc):
        twin = {**SLIP_ROW, 'line_id': BIG}
        conn, _ = _ora([[RTV_ROW], [twin], [], ])
        with patch(ORA, return_value=conn):
            r = svc.search_convertible('2029')
        assert sorted(l['source'] for l in r['lines']) == ['rtv', 'slip']

    def test_an_alu_fragment_searches_items_only_both_kinds(self, svc):
        conn, cur = _ora([[{'sid': BIG + 2}], [RTV_ROW], [SLIP_ROW]])
        with patch(ORA, return_value=conn):
            r = svc.search_convertible('TED-PF27')
        # Newest first: the slip (12-26) before the RTV (12-14).
        assert [l['bill'] for l in r['lines']] == ['SLIP-RWR-2494', 'RTV-2029']
        assert all(':doc_no' not in sql for sql, _ in cur.sqls)
        assert cur.sqls[2][1]['hold_store'] == 'LOA'

    @pytest.mark.parametrize('q', [None, '', 'a', 'x' * 51])
    def test_query_length_is_checked_before_oracle(self, svc, q):
        with patch(ORA) as ora:
            assert svc.search_convertible(q)['code'] == 'INVALID_INPUT'
        ora.assert_not_called()

    def test_only_posted_rtvs_not_reversed_slips(self):
        from app.modules.tracking_system.queries import TrackingQueries as T
        sql = ' '.join(T.RTV_LINES_FOR_NO.split())
        assert 'vh.vou_type = 1 AND NVL(vh.slip_flag, 0) = 0' in sql
        assert 'vh.status = 4 AND vh.held = 0' in sql

    def test_only_posted_unreversed_slips_into_the_hold_store(self):
        from app.modules.tracking_system.queries import TrackingQueries as T
        for q in (T.SLIP_LINES_FOR_NO, T.SLIP_LINES_FOR_ITEMS, T.SLIP_LINE_BY_ID):
            sql = ' '.join(q.split())
            assert 's.status = 4 AND NVL(s.held, 0) = 0 AND NVL(s.reversed_flag, 0) = 0' in sql
            assert 't.store_code = :hold_store' in sql


class TestOptions:

    def test_stores_and_active_salespeople(self, svc):
        conn, _ = _ora([STORES, EMPLOYEES])
        with patch(ORA, return_value=conn):
            r = svc.convert_options()
        assert r['stores'] == ['HQ', 'RWD', 'RWR', 'RHN']
        assert r['employees'] == [{'employee_sid': str(EMP), 'username': 'SALES_TWO',
                                   'name': 'Sales Two', 'base_store': 'RHN'}]


class TestImport:

    def _run(self, svc, lines, doc_rows=(RTV_ROW,), pg_inserted=True):
        ora, cur = _ora([STORES, EMPLOYEES, *[[r] if r else [] for r in doc_rows]])
        pg, pgcur = _pg(fetchone=[(pg_inserted,)] * 5)
        with patch(ORA, return_value=ora), patch(PG, return_value=pg):
            return svc.import_converted(5, lines, today=TODAY), pgcur, cur

    def test_the_whole_rtv_line_is_saved_with_the_users_store_and_salesperson(self, svc):
        r, pgcur, _ = self._run(svc, [_line(sale_date='2026-12-10')])
        assert r == {'success': True, 'inserted': 1, 'updated': 0}
        sql, row = _saved(pgcur)
        assert 'INSERT INTO tracking_converted_sales' in sql
        assert 'ON CONFLICT (source, line_id)' in sql
        assert row['source'] == 'rtv' and row['doc_no'] == 2029 and row['doc_store'] == 'HQ'
        assert row['line_id'] == BIG and row['doc_id'] == BIG + 1 and row['item_sid'] == BIG + 2
        assert row['store'] == 'RHN' and row['employee_sid'] == EMP
        assert row['employee_username'] == 'SALES_TWO' and row['employee_name'] == 'Sales Two'
        assert row['sale_date'] == date(2026, 12, 10)
        assert row['qty'] == 1 and row['entered_revenue'] == Decimal('300000000')
        assert row['retail_ex_vat'] == 365740740.74
        assert row['created_by'] == 5

    def test_a_slip_line_is_read_as_a_transfer_into_the_hold_store(self, svc):
        r, pgcur, cur = self._run(svc, [_line(source='slip', line_id=str(BIG + 5),
                                              sale_date='2026-12-26')], doc_rows=(SLIP_ROW,))
        assert r['success'] is True
        sql, binds = cur.sqls[-1]
        assert 'si.sid = :line_id' in sql and binds == {'line_id': BIG + 5, 'hold_store': 'LOA'}
        _, row = _saved(pgcur)
        assert row['source'] == 'slip' and row['doc_no'] == 2494
        assert row['doc_store'] == 'RWR' and row['doc_to_store'] == 'LOA'

    def test_sale_date_defaults_to_the_document_date(self, svc):
        _, pgcur, _ = self._run(svc, [_line()])
        assert _saved(pgcur)[1]['sale_date'] == date(2026, 12, 14)

    def test_store_is_normalised(self, svc):
        _, pgcur, _ = self._run(svc, [_line(store=' rhn ')])
        assert _saved(pgcur)[1]['store'] == 'RHN'

    @pytest.mark.parametrize('kw,error', [
        ({'source': None}, "source must be 'rtv' or 'slip'"),
        ({'source': 'bill'}, "source must be 'rtv' or 'slip'"),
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
            r = svc.import_converted(5, [_line(**kw)], today=TODAY)
        assert r['code'] == 'INVALID_INPUT' and r['errors'][0]['error'] == error
        pg.assert_not_called()

    @pytest.mark.parametrize('sale_date', ['2026-12-29', '2023-12-31'])
    def test_sale_date_must_be_reportable_and_not_future(self, svc, sale_date):
        ora, _ = _ora([STORES, EMPLOYEES, [RTV_ROW]])
        with patch(ORA, return_value=ora), patch(PG) as pg:
            r = svc.import_converted(5, [_line(sale_date=sale_date)], today=TODAY)
        assert r['errors'][0]['error'] == (
            f'sale_date must be between {CONVERTED_SALE_MIN_DATE.isoformat()} and today')
        pg.assert_not_called()

    @pytest.mark.parametrize('source,error', [
        ('rtv', 'Return-to-supplier line not found in Oracle'),
        ('slip', 'Transfer line into LOA not found in Oracle'),
    ])
    def test_not_a_convertible_line(self, svc, source, error):
        ora, _ = _ora([STORES, EMPLOYEES, []])
        with patch(ORA, return_value=ora), patch(PG) as pg:
            r = svc.import_converted(5, [_line(source=source)], today=TODAY)
        assert r['errors'][0]['error'] == error
        pg.assert_not_called()

    def test_the_same_line_twice(self, svc):
        ora, _ = _ora([STORES, EMPLOYEES, [RTV_ROW]])
        with patch(ORA, return_value=ora), patch(PG) as pg:
            r = svc.import_converted(5, [_line(), _line()], today=TODAY)
        assert r['errors'] == [{'index': 1, 'line_id': str(BIG), 'error': 'Same line as row 1'}]
        pg.assert_not_called()

    def test_the_same_sid_as_rtv_and_slip_is_two_lines(self, svc):
        r, _, _ = self._run(svc, [_line(), _line(source='slip')], doc_rows=(RTV_ROW, SLIP_ROW))
        assert r['success'] is True

    @pytest.mark.parametrize('lines', [None, [], 'x', [{}] * 1001])
    def test_body_shape(self, svc, lines):
        with patch(ORA) as ora:
            assert svc.import_converted(5, lines, today=TODAY)['code'] == 'INVALID_INPUT'
        ora.assert_not_called()


class TestListAndDelete:

    def test_list_sends_sids_as_strings_and_the_bill_label(self, svc):
        row = (1, 'slip', BIG, BIG + 1, 2494, date(2026, 12, 26), 'RWR', 'LOA',
               date(2026, 12, 27), 'RHN', EMP, 'SALES_TWO', 'Sales Two', BIG + 2, '235406',
               'TED-PF27-WJEW-EAR', 'EARRING', 'TED MUEHLING', 'WJEW', 'PF27', Decimal('1'),
               Decimal('395000000'), Decimal('365740740.74'), Decimal('300000000'), None)
        pg, cur = _pg(fetchall=[row])
        with patch(PG, return_value=pg):
            r = svc.list_converted()
        out = r['rows'][0]
        assert out['line_id'] == str(BIG) and out['doc_id'] == str(BIG + 1)
        assert out['employee_sid'] == str(EMP) and out['item_sid'] == str(BIG + 2)
        assert out['doc_no'] == 2494 and out['bill'] == 'SLIP-RWR-2494'
        assert out['sale_date'] == '2026-12-27' and out['entered_revenue'] == 300000000.0
        assert 'FROM tracking_converted_sales' in cur.execute.call_args.args[0]

    def test_delete(self, svc):
        pg, cur = _pg()
        with patch(PG, return_value=pg):
            assert svc.delete('converted', 3) == {'success': True}
        assert cur.execute.call_args.args == ('DELETE FROM tracking_converted_sales WHERE id = %s', (3,))


class TestFeeds:

    ROW = ('slip', BIG, 2494, 'RWR', date(2026, 12, 10), 'RHN', EMP, 'SALES_TWO', BIG + 2,
           Decimal('1'), Decimal('365740740.74'), Decimal('300000000'))

    def test_commission_reads_the_period_only(self, svc):
        pg, cur = _pg()
        cur.fetchall.side_effect = [[self.ROW], []]   # converted, then off-book
        with patch(PG, return_value=pg):
            r = svc.converted_sales(date(2026, 12, 1), date(2026, 12, 31))
        assert r == [{'source': 'slip', 'line_id': BIG, 'bill': 'SLIP-RWR-2494',
                      'sale_date': '2026-12-10', 'store': 'RHN', 'employee_sid': EMP,
                      'employee_username': 'SALES_TWO', 'item_sid': BIG + 2, 'qty': 1.0,
                      'retail_ex_vat': 365740740.74, 'entered_revenue': 300000000.0}]
        sql, binds = cur.execute.call_args_list[0].args
        assert 'FROM tracking_converted_sales WHERE sale_date BETWEEN %s AND %s' in sql
        assert binds == [date(2026, 12, 1), date(2026, 12, 31)]

    def test_commission_feed_failure_is_none(self, svc):
        with patch(PG, return_value=None):
            assert svc.converted_sales(date(2026, 12, 1), date(2026, 12, 31)) is None
