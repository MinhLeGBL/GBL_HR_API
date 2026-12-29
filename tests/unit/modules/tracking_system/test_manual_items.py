"""Items not in Retail Pro, and their off-book sales (tracking_system 1.3.0).

User, 2026-12-29: "add a function to import an item into the tracking system
(the item doesnt exist in retail pro) in the In tab", and "the item can be
search and sold off book in the out tab, system auto generate bill code and
number". Brand, department and season are picked from Retail Pro's own lists.
"""
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from app.modules.tracking_system.service import (
    TrackingSystemService, manual_code, offbook_bill,
)

PG = 'app.modules.tracking_system.service.get_postgres_connection'
ORA = 'app.modules.tracking_system.service.get_oracle_connection'

EMP = 900000000000000202
TODAY = date(2026, 12, 29)

BRANDS = [{'vendor_code': 'THE', 'brand': 'THEORY'}, {'vendor_code': 'GAN', 'brand': 'GANNI'}]
DEPTS = [{'d': 'WRTW'}, {'d': 'COSM'}]
SEASONS = [{'s': 'SS26'}, {'s': 'FW26'}, {'s': 'Season Test'}, {'s': 'PF27'}, {'s': 'SS08'}]
STORES = [{'store_code': s} for s in ('HQ', 'RWR', 'RHN')]
EMPLOYEES = [{'employee_sid': EMP, 'username': 'SALES_TWO', 'name': 'Sales Two',
              'base_store': 'RHN'}]


def _ora(rows_per_call):
    conn = MagicMock()
    cur = conn.cursor.return_value
    state = {'rows': []}
    calls = iter(rows_per_call)

    def execute(sql, binds=None):
        state['rows'] = next(calls)
        cols = list(state['rows'][0].keys()) if state['rows'] else ['x']
        cur.description = [(c.upper(),) for c in cols]

    cur.execute.side_effect = execute
    cur.fetchall.side_effect = lambda: [tuple(r.values()) for r in state['rows']]
    return conn


def _lists():
    return _ora([BRANDS, DEPTS, SEASONS])


def _pg(fetchone=(), fetchall=()):
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.side_effect = list(fetchone)
    cur.fetchall.side_effect = list(fetchall)
    cur.rowcount = 1
    return conn, cur


@pytest.fixture
def svc():
    with patch('app.modules.tracking_system.service.JWT_CONFIG',
               {'secret_key': 'k', 'algorithm': 'HS256'}):
        yield TrackingSystemService()


def _item(**kw):
    return {'description': 'Wool coat', 'vendor_code': 'THE', 'department': 'WRTW',
            'season': 'fw26', 'qty': 3, 'unit_cost': 4000000, 'received_date': '2026-12-05',
            'upc': '', 'alu': ' THE-COAT ', 'retail_price': 10000000, **kw}


def test_labels():
    assert manual_code(12) == 'NRP-12' and offbook_bill(5) == 'OFF-5'


class TestOptions:

    def test_lists_come_from_retail_pro_newest_season_first(self, svc):
        with patch(ORA, return_value=_lists()):
            r = svc.manual_options()
        assert r['brands'] == BRANDS and r['departments'] == ['WRTW', 'COSM']
        # 'Season Test' is not a season.
        assert r['seasons'] == ['PF27', 'FW26', 'SS26', 'SS08']

    def test_oracle_down(self, svc):
        with patch(ORA, return_value=None):
            assert svc.manual_options()['code'] == 'SERVER_ERROR'


class TestCreate:

    def test_saves_with_retail_pros_brand_name(self, svc):
        pg, cur = _pg(fetchone=[(12,)])
        with patch(ORA, return_value=_lists()), patch(PG, return_value=pg):
            r = svc.create_manual(1, _item(), today=TODAY)
        assert r == {'success': True, 'id': 12, 'code': 'NRP-12'}
        sql, vals = cur.execute.call_args.args
        cols = sql[sql.index('(') + 1:sql.index(')')].split(', ')
        saved = dict(zip(cols, vals))
        assert saved['brand'] == 'THEORY' and saved['vendor_code'] == 'THE'
        assert saved['season'] == 'FW26' and saved['alu'] == 'THE-COAT' and saved['upc'] is None
        assert saved['qty'] == 3 and saved['received_date'] == date(2026, 12, 5)
        assert saved['vat_perc'] == Decimal('8') and saved['created_by'] == 1
        pg.commit.assert_called_once()

    def test_no_tag_price_is_allowed(self, svc):
        pg, cur = _pg(fetchone=[(12,)])
        with patch(ORA, return_value=_lists()), patch(PG, return_value=pg):
            assert svc.create_manual(1, _item(retail_price=None), today=TODAY)['success']

    @pytest.mark.parametrize('over,error', [
        ({'description': '  '}, 'Enter a description'),
        ({'vendor_code': 'XXX'}, 'Pick a brand'),
        ({'department': 'WSHOES'}, 'Pick a department'),
        ({'season': 'Season Test'}, 'Pick a season'),
        ({'qty': 1.5}, 'qty must be a whole number'),
        ({'qty': 0}, 'qty must be a whole number'),
        ({'unit_cost': -1}, 'unit_cost must be 0 or more'),
        ({'retail_price': 'abc'}, 'retail_price must be 0 or more'),
        ({'received_date': '2026-12-30'}, 'received_date must be between'),
        ({'received_date': 'yesterday'}, 'received_date must be between'),
        ({'alu': 'x' * 101}, 'Text too long'),
    ])
    def test_rejects(self, svc, over, error):
        pg, _ = _pg()
        with patch(ORA, return_value=_lists()), patch(PG, return_value=pg):
            r = svc.create_manual(1, _item(**over), today=TODAY)
        assert r['success'] is False and r['code'] == 'INVALID_INPUT'
        assert r['error'].startswith(error)
        pg.cursor.assert_not_called()


class TestUpdate:

    def test_updates(self, svc):
        pg, cur = _pg(fetchone=[(12,), (0, None)])
        with patch(ORA, return_value=_lists()), patch(PG, return_value=pg):
            r = svc.update_manual(1, 12, _item(qty=5), today=TODAY)
        assert r['success'] and r['code'] == 'NRP-12'
        sql, vals = cur.execute.call_args.args
        assert sql.startswith('UPDATE tracking_manual_items SET') and vals[-2:] == [1, 12]

    def test_qty_may_not_drop_below_units_sold(self, svc):
        pg, _ = _pg(fetchone=[(12,), (4, date(2026, 12, 10))])
        with patch(ORA, return_value=_lists()), patch(PG, return_value=pg):
            r = svc.update_manual(1, 12, _item(qty=3), today=TODAY)
        assert r['error'] == '4 units are already sold'
        pg.commit.assert_not_called()

    def test_received_date_may_not_pass_the_first_sale(self, svc):
        pg, _ = _pg(fetchone=[(12,), (1, date(2026, 12, 3))])
        with patch(ORA, return_value=_lists()), patch(PG, return_value=pg):
            r = svc.update_manual(1, 12, _item(), today=TODAY)
        assert r['error'] == 'It was first sold on 2026-12-03'

    def test_not_found(self, svc):
        pg, _ = _pg(fetchone=[None])
        with patch(ORA, return_value=_lists()), patch(PG, return_value=pg):
            assert svc.update_manual(1, 99, _item(), today=TODAY)['code'] == 'NOT_FOUND'


class TestDelete:

    def test_refused_once_sold(self, svc):
        pg, cur = _pg(fetchone=[(1,)])
        with patch(PG, return_value=pg):
            r = svc.delete_manual(12)
        assert r['code'] == 'IN_USE'
        assert not any('DELETE' in c.args[0] for c in cur.execute.call_args_list)

    def test_deletes(self, svc):
        pg, cur = _pg(fetchone=[None])
        with patch(PG, return_value=pg):
            assert svc.delete_manual(12) == {'success': True}
        assert cur.execute.call_args.args == ('DELETE FROM tracking_manual_items WHERE id = %s', (12,))


MANUAL_ROW = (12, None, 'THE-COAT', 'Wool coat', 'THE', 'THEORY', 'WRTW', 'FW26', 3,
              Decimal('4000000'), Decimal('10000000'), Decimal('8'), date(2026, 12, 5), None, 1)


class TestListAndSearch:

    def test_list_shows_code_units_sold_and_whole_cost_as_tracking(self, svc):
        pg, _ = _pg(fetchall=[[MANUAL_ROW]])
        with patch(PG, return_value=pg):
            (row,) = svc.list_manual()['rows']
        assert row['code'] == 'NRP-12' and row['sold_qty'] == 1
        assert row['tracking_cost'] == 12000000.0 and row['received_date'] == '2026-12-05'

    def test_search_by_code_puts_that_item_first(self, svc):
        pg, cur = _pg(fetchall=[[MANUAL_ROW]])
        with patch(PG, return_value=pg):
            r = svc.search_offbook('nrp-12')
        assert r['items'][0]['code'] == 'NRP-12'
        sql, binds = cur.execute.call_args.args
        assert 'x.sold_qty < x.qty' in sql
        assert binds[0] == 12 and binds[1] == '%nrp-12%' and binds[5] == 12

    def test_search_text_escapes_like_wildcards(self, svc):
        pg, cur = _pg(fetchall=[[]])
        with patch(PG, return_value=pg):
            svc.search_offbook('50%_off')
        binds = cur.execute.call_args.args[1]
        assert binds[0] is None and binds[1] == '%50\\%\\_off%'

    def test_search_needs_two_characters(self, svc):
        assert svc.search_offbook('x')['code'] == 'INVALID_INPUT'


def _bill(**kw):
    return {'store': 'rwr', 'employee_sid': str(EMP), 'sale_date': '2026-12-10',
            'lines': [{'item_id': 12, 'qty': 2, 'entered_revenue': 15000000}], **kw}


class TestBill:

    def _run(self, svc, body, items=((12, 3, date(2026, 12, 5)),), sold=(), bill_id=5):
        pg, cur = _pg(fetchone=[(bill_id,)], fetchall=[list(items), list(sold)])
        with patch(ORA, return_value=_ora([STORES, EMPLOYEES])), patch(PG, return_value=pg):
            return svc.create_offbook_bill(1, body, today=TODAY), pg, cur

    def test_saves_one_bill_numbered_by_the_system(self, svc):
        r, pg, cur = self._run(svc, _bill())
        assert r == {'success': True, 'bill_id': 5, 'bill': 'OFF-5', 'lines': 1}
        sqls = [c.args for c in cur.execute.call_args_list]
        assert 'FOR UPDATE' in sqls[0][0] and sqls[0][1] == ([12],)
        assert sqls[2][1] == (date(2026, 12, 10), 'RWR', EMP, 'SALES_TWO', 'Sales Two', 1)
        assert sqls[3][1] == (5, 12, 2, Decimal('15000000'), 1)
        pg.commit.assert_called_once()

    def test_date_defaults_to_today(self, svc):
        r, _, cur = self._run(svc, _bill(sale_date=None))
        assert r['success'] and cur.execute.call_args_list[2].args[1][0] == TODAY

    def test_cannot_sell_more_than_is_left(self, svc):
        r, pg, _ = self._run(svc, _bill(), sold=[(12, 2)])
        assert r['errors'] == [{'index': 0, 'error': 'Only 1 left of NRP-12'}]
        pg.commit.assert_not_called()

    def test_cannot_sell_before_it_was_received(self, svc):
        r, _, _ = self._run(svc, _bill(sale_date='2026-12-01'))
        assert r['errors'] == [{'index': 0, 'error': 'NRP-12 was received on 2026-12-05'}]

    def test_unknown_item(self, svc):
        r, _, _ = self._run(svc, _bill(), items=())
        assert r['errors'] == [{'index': 0, 'error': 'Item not found'}]

    @pytest.mark.parametrize('over,error', [
        ({'store': 'XXX'}, 'Pick a store'),
        ({'employee_sid': '1'}, 'Pick an active salesperson'),
    ])
    def test_store_and_salesperson_checked_against_oracle(self, svc, over, error):
        r, pg, _ = self._run(svc, _bill(**over))
        assert r['error'] == error
        pg.cursor.assert_not_called()

    @pytest.mark.parametrize('lines,error', [
        ([{'item_id': 12, 'qty': 1.5, 'entered_revenue': 1}], 'qty must be a whole number, 1 or more'),
        ([{'item_id': 12, 'qty': 1, 'entered_revenue': -1}], 'entered_revenue must be 0 or more'),
        ([{'qty': 1, 'entered_revenue': 1}], 'item_id is required'),
    ])
    def test_line_checks(self, svc, lines, error):
        with patch(ORA) as ora:
            r = svc.create_offbook_bill(1, _bill(lines=lines), today=TODAY)
        assert r['errors'][0]['error'] == error
        ora.assert_not_called()

    def test_same_item_twice(self, svc):
        line = {'item_id': 12, 'qty': 1, 'entered_revenue': 1}
        r = svc.create_offbook_bill(1, _bill(lines=[line, line]), today=TODAY)
        assert r['errors'] == [{'index': 1, 'error': 'Same item as row 1'}]

    @pytest.mark.parametrize('body', [{}, _bill(lines=[]), _bill(sale_date='2026-12-30')])
    def test_rejects_the_body(self, svc, body):
        assert svc.create_offbook_bill(1, body, today=TODAY)['code'] == 'INVALID_INPUT'


class TestOffbookLines:

    def test_list(self, svc):
        row = (3, 5, date(2026, 12, 10), 'RWR', EMP, 'SALES_TWO', 'Sales Two', 12, None,
               'THE-COAT', 'Wool coat', 'THEORY', 'WRTW', 'FW26', 2, Decimal('15000000'),
               Decimal('10800000'), Decimal('8'), None)
        no_tag = row[:16] + (None, Decimal('8'), None)
        pg, _ = _pg(fetchall=[[row, no_tag]])
        with patch(PG, return_value=pg):
            a, b = svc.list_offbook()['rows']
        assert a['bill'] == 'OFF-5' and a['code'] == 'NRP-12' and a['bill_id'] == '5'
        assert a['employee_sid'] == str(EMP) and a['sale_date'] == '2026-12-10'
        assert a['retail_ex_vat'] == 20000000.0          # 10.8m / 1.08 × 2
        assert b['retail_ex_vat'] is None

    def test_delete_line_drops_an_empty_bill(self, svc):
        pg, cur = _pg(fetchone=[(5,)])
        with patch(PG, return_value=pg):
            assert svc.delete_offbook_line(3) == {'success': True}
        first, second = (c.args for c in cur.execute.call_args_list)
        assert first == ('DELETE FROM tracking_offbook_lines WHERE id = %s RETURNING bill_id', (3,))
        assert 'DELETE FROM tracking_offbook_bills' in second[0] and second[1] == (5,)

    def test_delete_line_not_found(self, svc):
        pg, _ = _pg(fetchone=[None])
        with patch(PG, return_value=pg):
            assert svc.delete_offbook_line(3)['code'] == 'NOT_FOUND'


class TestFeeds:

    def test_offbook_sales_and_receipts_in_the_reconciliation(self, svc):
        sale = (3, 5, date(2026, 12, 10), 'RWR', EMP, 'SALES_TWO', 12, 2, Decimal('15000000'),
                Decimal('10800000'), Decimal('8'), None, 'THE-COAT', 'Wool coat', 'THEORY', 'THE',
                'WRTW', 'FW26')
        receipt = (12, date(2026, 12, 5), 3, Decimal('4000000'), None, 'THE-COAT', 'Wool coat',
                   'THEORY', 'THE', 'WRTW', 'FW26')
        pg, _ = _pg(fetchall=[[], [], [], [sale], [receipt]])
        with patch(PG, return_value=pg):
            d = svc.reconciliation_deltas()
        product = {'upc': None, 'alu': 'THE-COAT', 'description': 'Wool coat', 'brand': 'THEORY',
                   'vendor_code': 'THE', 'department': 'WRTW', 'season': 'FW26'}
        assert d['converted'] == [{
            'source': 'offbook', 'line_id': 3, 'bill': 'OFF-5', 'sale_date': '2026-12-10',
            'store': 'RWR', 'employee_sid': EMP, 'employee_username': 'SALES_TWO',
            'item_sid': 'NRP-12', 'qty': 2.0, 'retail_ex_vat': 20000000.0,
            'entered_revenue': 15000000.0, 'product': product}]
        assert d['manual'] == [{'item_sid': 'NRP-12', 'receiving': 'NRP-12',
                                'received_date': '2026-12-05', 'store': 'HQ', 'qty': 3,
                                'unit_cost': 4000000.0, 'product': product}]

    def test_no_tag_price_reads_as_full_price(self, svc):
        sale = (3, 5, date(2026, 12, 10), 'RWR', EMP, 'SALES_TWO', 12, 2, Decimal('15000000'),
                None, Decimal('8'), None, 'A', 'D', 'THEORY', 'THE', 'WRTW', 'FW26')
        pg, cur = _pg(fetchall=[[], [sale]])
        with patch(PG, return_value=pg):
            (s,) = svc.converted_sales(date(2026, 12, 1), date(2026, 12, 31))
        assert s['retail_ex_vat'] == 15000000.0
        sql, binds = cur.execute.call_args.args
        assert 'WHERE b.sale_date BETWEEN %s AND %s' in sql
        assert binds == [date(2026, 12, 1), date(2026, 12, 31)]
