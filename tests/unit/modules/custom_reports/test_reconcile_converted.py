"""Converted sales in the reconciled report (tracking 1.2.0, user 2026-12-28).

A return to supplier that was really a sale is recorded in the restricted
area. In reconciliation mode only, the Sales subject ADDS it as a sale line on
the user's store and date, and Sell-through counts its units as sold while
the received side keeps them ("the item is not considered returned but still
received and sold").
"""
from unittest.mock import MagicMock, patch

import pytest

from app.modules.custom_reports import engine
from app.modules.custom_reports.queries import EngineQueries

ITEM = 900000000000000303

PRODUCT = {'item_sid': ITEM, 'alu': 'TED-PF27-WJEW-EAR', 'brand': 'TED MUEHLING',
           'description': 'EARRING', 'season': 'PF27', 'gender': 'W', 'department': 'JEW',
           'category': 'EARRING', 'item_size': None, 'dcs_code': 'WJEW'}


def conv(**over):
    return {'source': 'rtv', 'line_id': 1, 'bill': 'RTV-2029', 'sale_date': '2026-12-10', 'store': 'RHN',
            'employee_sid': 9, 'employee_username': 'SALES_TWO', 'item_sid': ITEM, 'qty': 1.0,
            'retail_ex_vat': 365_740_740.74, 'entered_revenue': 300_000_000.0, **over}


def query(subject='sales', reconcile=None, filters=None, frm='2026-12-01', to='2026-12-31'):
    q = engine.parse_query({'subject': subject, 'from': frm, 'to': to,
                            'groupBy': [], 'filters': filters or {}})
    if reconcile is not None:
        q['reconcile'] = reconcile
    return q


def facts(q, sale_rows=(), receipts=(), sold=()):
    """`facts_for` with each Oracle pull answered by which SQL it is."""
    calls = []

    def fetch(cur, sql, binds, where='', where_binds=None):
        calls.append(sql)
        if sql is EngineQueries.SALE_LINES:
            return [dict(r) for r in sale_rows]
        if sql is EngineQueries.RECEIPT_LINES:
            return [dict(r) for r in receipts]
        if sql is EngineQueries.SELLTHROUGH_SOLD:
            return [dict(r) for r in sold]
        if 'FROM rps.invn_sbs_item i' in sql and 'WHERE i.sid IN' in sql:
            return [dict(PRODUCT)]
        raise AssertionError(f'unexpected SQL {sql[:60]}')

    with patch.object(engine, '_fetch', side_effect=fetch), \
         patch.object(engine, '_first_buy', return_value=None):
        return engine.facts_for(MagicMock(), q), calls


def rec(rtv):
    return {'out': {}, 'in': {}, 'converted': rtv}


class TestSales:

    def test_a_converted_rtv_is_added_as_a_sale_on_the_users_store_and_date(self):
        (f,), _ = facts(query(reconcile=rec([conv()])))
        assert f['netSales'] == 300_000_000.0 and f['units'] == 1
        assert f['store'] == 'RHN' and f['line_date'] == '2026-12-10'
        assert f['bill'] == 'RTV-2029' and f['billId'] == 'RTV-2029'
        assert f['brand'] == 'TED MUEHLING' and f['category'] == 'EARRING'
        assert f['customerType'] == 'walkIn' and f['line_id'] is None

    def test_a_converted_slip_is_labelled_by_its_slip(self):
        (f,), _ = facts(query(reconcile=rec([conv(source='slip', bill='SLIP-RWR-2494')])))
        assert f['bill'] == 'SLIP-RWR-2494' and f['netSales'] == 300_000_000.0

    def test_fp_at_70_percent_of_retail_ex_vat_else_md(self):
        retail = 100_000_000.0
        (fp,), _ = facts(query(reconcile=rec([conv(retail_ex_vat=retail, entered_revenue=70_000_000.0)])))
        (md,), _ = facts(query(reconcile=rec([conv(retail_ex_vat=retail, entered_revenue=69_999_999.0)])))
        assert fp['fp_md'] == 'FP' and md['fp_md'] == 'MD'

    def test_only_inside_the_period(self):
        out, calls = facts(query(reconcile=rec([conv(sale_date='2026-11-30'),
                                                conv(sale_date='2027-01-01')])))
        assert out == []
        assert not any('WHERE i.sid IN' in c for c in calls)   # no product read needed

    def test_filters_apply_to_converted_sales_too(self):
        q = query(reconcile=rec([conv()]), filters={'store': ['RWR']})
        assert facts(q)[0] == []
        q = query(reconcile=rec([conv()]), filters={'store': ['RHN'], 'brand': ['TED MUEHLING']})
        assert len(facts(q)[0]) == 1

    def test_not_in_an_ordinary_report(self):
        out, calls = facts(query())
        assert out == [] and calls == [EngineQueries.SALE_LINES]

    def test_grouped_totals_include_it(self):
        q = engine.parse_query({'subject': 'sales', 'from': '2026-12-01', 'to': '2026-12-31',
                                'groupBy': ['store']})
        q['reconcile'] = rec([conv()])
        added, _ = facts(q)
        with patch.object(engine, 'get_oracle_connection', return_value=MagicMock()), \
             patch.object(engine, 'facts_for', return_value=added):
            res = engine.run_query(q, lambda d: d, lambda m: m)['result']
        net = [c['id'] for c in res['columns']].index('netSales')
        assert res['rows'][0][0] == 'RHN' and res['rows'][0][net] == 300_000_000
        assert res['reconciled'] is True


class TestSellThrough:

    RECEIPT = {'line_date': '2026-12-01', 'receiving': '1990', 'store': 'HQ',
               'received_units': 3, 'received_cost': 0.0, **PRODUCT}

    def test_converted_units_count_as_sold_and_stay_received(self):
        q = query('sellThrough', reconcile=rec([conv(qty=2.0)]))
        (f,), _ = facts(q, receipts=[self.RECEIPT], sold=[])
        assert f['receivedUnits'] == 3 and f['soldUnits'] == 2

    def test_ordinary_sell_through_is_unchanged(self):
        (f,), _ = facts(query('sellThrough'), receipts=[self.RECEIPT], sold=[])
        assert f['soldUnits'] == 0

    @pytest.mark.parametrize('sale_date', ['2026-11-30', '2027-01-02'])
    def test_outside_the_period_is_not_sold_in_it(self, sale_date):
        q = query('sellThrough', reconcile=rec([conv(sale_date=sale_date)]))
        (f,), _ = facts(q, receipts=[self.RECEIPT], sold=[])
        assert f['soldUnits'] == 0


def test_product_columns_match_the_sale_lines():
    """A converted sale must group beside an Oracle one."""
    from app.modules.custom_reports.queries import _PRODUCT_COLS
    assert _PRODUCT_COLS in EngineQueries.PRODUCTS_BY_SID
    assert _PRODUCT_COLS in EngineQueries.SALE_LINES
