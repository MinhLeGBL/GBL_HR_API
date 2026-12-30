"""Items not in Retail Pro in the reconciled report (tracking 1.3.0, user 2026-12-29).

An item bought outside Retail Pro is recorded on the tracking system's In tab
and sold off the books on its Out tab ("the item can be search and sold off
book in the out tab, system auto generate bill code and number"). In
reconciliation mode only, Imports and Sell-through count it as received, and
Sales and Sell-through count its off-book sales.
"""
from unittest.mock import MagicMock, patch

from app.modules.custom_reports import engine
from app.modules.custom_reports.queries import EngineQueries

PRODUCT = {'upc': None, 'alu': 'THE-FW26-COAT', 'description': 'WOOL COAT', 'brand': 'THEORY',
           'vendor_code': 'THE', 'department': 'WRTW', 'season': 'FW26'}


def manual(**over):
    return {'item_sid': 'M000012', 'receiving': 'M000012', 'received_date': '2026-12-05',
            'store': 'HQ', 'qty': 3, 'unit_cost': 4_000_000.0, 'product': dict(PRODUCT), **over}


def offbook(**over):
    return {'source': 'offbook', 'line_id': 7, 'bill': 'OFF-5', 'sale_date': '2026-12-10',
            'store': 'RWR', 'employee_sid': 9, 'employee_username': 'SALES_TWO',
            'item_sid': 'M000012', 'qty': 2.0, 'retail_ex_vat': 18_518_518.52,
            'entered_revenue': 15_000_000.0, 'product': dict(PRODUCT), **over}


def query(subject, reconcile=None, filters=None):
    q = engine.parse_query({'subject': subject, 'from': '2026-12-01', 'to': '2026-12-31',
                            'groupBy': [], 'filters': filters or {}})
    if reconcile is not None:
        q['reconcile'] = reconcile
    return q


def rec(manual_rows=(), sales=()):
    return {'out': {}, 'in': {}, 'converted': list(sales), 'manual': list(manual_rows)}


def facts(q, receipts=(), sold=()):
    calls = []

    def fetch(cur, sql, binds, where='', where_binds=None):
        calls.append(sql)
        if sql is EngineQueries.SALE_LINES:
            return []
        if sql is EngineQueries.RECEIPT_LINES:
            return [dict(r) for r in receipts]
        if sql is EngineQueries.SELLTHROUGH_SOLD:
            return [dict(r) for r in sold]
        raise AssertionError(f'unexpected SQL {sql[:60]}')

    with patch.object(engine, '_fetch', side_effect=fetch), \
         patch.object(engine, '_first_buy', return_value=None):
        return engine.facts_for(MagicMock(), q), calls


class TestImports:

    def test_the_item_is_received_at_its_cost_on_its_date(self):
        (f,), _ = facts(query('imports', rec([manual()])))
        assert f['receivedUnits'] == 3 and f['receivedCost'] == 12_000_000.0
        assert f['receiving'] == 'M000012' and f['store'] == 'HQ'
        assert f['line_date'] == '2026-12-05'

    def test_product_fields_group_beside_oracle_items(self):
        (f,), _ = facts(query('imports', rec([manual()])))
        assert f['brand'] == 'THEORY' and f['season'] == 'FW26'
        # The DCS code splits as the SQL splits it: WRTW → W + RTW.
        assert f['gender'] == 'W' and f['department'] == 'RTW'
        assert f['category'] is None and f['size'] == ''

    def test_a_department_without_gender(self):
        p = {**PRODUCT, 'department': 'COSM'}
        (f,), _ = facts(query('imports', rec([manual(product=p)])))
        assert f['gender'] is None and f['department'] == 'COSM'

    def test_outside_the_period_is_not_received_in_it(self):
        out, _ = facts(query('imports', rec([manual(received_date='2026-11-30')])))
        assert out == []

    def test_filters_apply(self):
        assert facts(query('imports', rec([manual()]), {'brand': ['GANNI']}))[0] == []
        assert len(facts(query('imports', rec([manual()]), {'brand': ['THEORY'],
                                                           'store': ['HQ']}))[0]) == 1

    def test_not_in_an_ordinary_report(self):
        assert facts(query('imports'))[0] == []


class TestSales:

    def test_an_offbook_sale_is_added_with_its_own_product(self):
        (f,), calls = facts(query('sales', rec(sales=[offbook()])))
        assert f['netSales'] == 15_000_000.0 and f['units'] == 2
        assert f['bill'] == 'OFF-5' and f['store'] == 'RWR'
        assert f['brand'] == 'THEORY' and f['department'] == 'RTW'
        assert f['fp_md'] == 'FP'                    # 15m of 18.5m ex VAT is 81%
        # Its item is not in Oracle: no product read.
        assert calls == [EngineQueries.SALE_LINES]


class TestSellThrough:

    def test_offbook_sales_sell_through_the_item(self):
        q = query('sellThrough', rec([manual()], [offbook()]))
        (f,), _ = facts(q)
        assert f['receivedUnits'] == 3 and f['soldUnits'] == 2

    def test_received_only(self):
        (f,), _ = facts(query('sellThrough', rec([manual()])))
        assert f['receivedUnits'] == 3 and f['soldUnits'] == 0

    def test_an_oracle_receipt_beside_it_is_untouched(self):
        receipt = {'line_date': '2026-12-01', 'receiving': '1990', 'store': 'HQ',
                   'received_units': 4, 'received_cost': 0.0, 'item_sid': 11, 'alu': 'A',
                   'brand': 'GANNI', 'description': 'D', 'season': 'SS26', 'gender': 'W',
                   'department': 'RTW', 'category': None, 'item_size': None, 'dcs_code': 'WRTW'}
        q = query('sellThrough', rec([manual()], [offbook()]))
        out, _ = facts(q, receipts=[receipt], sold=[{'item_sid': 11, 'sale_date': '2026-12-02',
                                                     'qty': 1}])
        by = {f['receiving']: f for f in out}
        assert by['1990']['soldUnits'] == 1 and by['M000012']['soldUnits'] == 2
