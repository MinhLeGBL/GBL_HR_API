"""Converted sales count in commission (tracking 1.2.0, user 2026-12-28).

"Count into the commission, the commision doesnt have drill down detail eqch
transaction of each employee so its fine just to show the total number and the
coresponding commission (dont separate commission source)".

A return to supplier (or hold-store transfer) marked as really sold in the
restricted area becomes one
more row of `get_all_sales_data`, for the salesperson and store the user
picked, so every commission view counts it like an Oracle sale.
"""
from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from app.modules.commission.repository import CommissionRepository
from app.modules.commission.service import CommissionService
from app.modules.tracking_system.service import TrackingSystemService

pytestmark = pytest.mark.converted_sales

ITEM = 900000000000000303
EMP = 900000000000000202

CONVERTED = {'source': 'rtv', 'line_id': 900000000000000101, 'bill': 'RTV-2029', 'sale_date': '2026-12-10',
             'store': 'RHN', 'employee_sid': EMP, 'employee_username': 'SALES_TWO',
             'item_sid': ITEM, 'qty': 1.0, 'retail_ex_vat': 10_000_000.0,
             'entered_revenue': 8_000_000.0}


def _repo(sales=(CONVERTED,), oracle_sales=()):
    """A repository whose Oracle answers by query; the RTV feed returns `sales`."""
    repo = CommissionRepository()

    def execute_query(sql, params=None):
        if 'INVN_SBS_ITEM i' in sql and 'WHERE i.SID IN' in sql:
            return [{'ITEM_SID': ITEM, 'VENDOR_CODE': 'ABC', 'CATEGORY': 'SHIRT',
                     'DEPARTMENT': 'WRTW', 'UPC': '235406'}]
        if 'FROM EMPLOYEE emp' in sql and 'WHERE emp.SID IN' in sql:
            return [{'EMPLOYEE_SID': EMP, 'STORE_CODE': 'RHN'}]
        return [dict(r) for r in oracle_sales]

    repo.execute_query = MagicMock(side_effect=execute_query)
    return repo


class TestRows:

    def test_shaped_like_an_oracle_sale_for_the_picked_salesperson(self):
        with patch.object(TrackingSystemService, 'converted_sales', return_value=[CONVERTED]) as feed:
            (row,) = _repo().get_converted_sale_rows(date(2026, 12, 1), date(2026, 12, 31))
        feed.assert_called_once_with(date(2026, 12, 1), date(2026, 12, 31))
        assert row['EMPLOYEE_SID'] == str(EMP) and row['EMPLOYEE_USERNAME'] == 'SALES_TWO'
        assert row['DOC_STORE_CODE'] == 'RHN' and row['STORE_CODE'] == 'RHN'
        assert row['BILL_NUMBER'] == 'RTV-2029' and row['BILL_SID'] is None
        assert row['SALE_DATE'] == pd.Timestamp('2026-12-10')
        assert row['VENDOR_CODE'] == 'ABC' and row['IS_JEWELRY'] == 0
        assert row['CATEGORY'] == 'SHIRT' and row['DEPARTMENT'] == 'WRTW'
        # Received revenue has no VAT: it is the before-VAT figure, ×1.1 with VAT.
        assert row['REVENUE_BEFORE_VAT'] == 8_000_000 and row['REVENUE_WITH_VAT'] == 8_800_000
        # 8m of a 10m retail value ex VAT: 20% off, the FP side (<= 30%).
        assert row['DISCOUNT_RATE'] == 0.2
        assert row['QTY_SOLD'] == 1.0

    def test_a_slip_keeps_its_label_and_source(self):
        slip = {**CONVERTED, 'source': 'slip', 'bill': 'SLIP-RWR-2494'}
        with patch.object(TrackingSystemService, 'converted_sales', return_value=[slip]):
            (row,) = _repo().get_converted_sale_rows(date(2026, 12, 1), date(2026, 12, 31))
        assert row['BILL_NUMBER'] == 'SLIP-RWR-2494'
        assert row['SALE_ID'] == 'SLIP:900000000000000101'

    def test_an_offbook_sale_uses_its_own_product_and_reads_no_oracle_item(self):
        """An item not in Retail Pro (tracking 1.3.0): vendor and department as
        the user picked them; there is no Oracle item to read."""
        offbook = {**CONVERTED, 'source': 'offbook', 'line_id': 7, 'bill': 'OFF-5',
                   'item_sid': 'M000012', 'retail_ex_vat': 8_000_000.0,
                   'product': {'upc': None, 'alu': 'X-1', 'description': 'COAT', 'brand': 'THEORY',
                               'vendor_code': 'THE', 'department': 'WRTW', 'season': 'FW26'}}
        repo = _repo()
        with patch.object(TrackingSystemService, 'converted_sales', return_value=[offbook]):
            (row,) = repo.get_converted_sale_rows(date(2026, 12, 1), date(2026, 12, 31))
        assert row['SALE_ID'] == 'OFFBOOK:7' and row['BILL_NUMBER'] == 'OFF-5'
        assert row['VENDOR_CODE'] == 'THE' and row['DEPARTMENT'] == 'WRTW'
        assert row['CATEGORY'] is None and row['UPC'] is None
        # No tag price: the retail value is the revenue, so full price.
        assert row['DISCOUNT_RATE'] == 0.0 and row['REVENUE_BEFORE_VAT'] == 8_000_000
        assert row['EMPLOYEE_SID'] == str(EMP) and row['STORE_CODE'] == 'RHN'
        sqls = [c.args[0] for c in repo.execute_query.call_args_list]
        assert not any('INVN_SBS_ITEM i' in q for q in sqls)

    def test_jewelry_vendor(self):
        repo = _repo()
        base = repo.execute_query.side_effect

        def jewel(sql, params=None):
            rows = base(sql, params)
            return [{**r, 'VENDOR_CODE': 'TED'} if 'VENDOR_CODE' in r else r for r in rows]

        repo.execute_query.side_effect = jewel
        with patch.object(TrackingSystemService, 'converted_sales', return_value=[CONVERTED]):
            (row,) = repo.get_converted_sale_rows(date(2026, 12, 1), date(2026, 12, 31))
        assert row['IS_JEWELRY'] == 1

    @pytest.mark.parametrize('revenue,rate', [(12_000_000.0, 0.0), (4_000_000.0, 0.6), (0.0, 1.0)])
    def test_discount_rate_is_clamped(self, revenue, rate):
        with patch.object(TrackingSystemService, 'converted_sales',
                          return_value=[{**CONVERTED, 'entered_revenue': revenue}]):
            (row,) = _repo().get_converted_sale_rows(date(2026, 12, 1), date(2026, 12, 31))
        assert row['DISCOUNT_RATE'] == rate

    @pytest.mark.parametrize('feed', [None, RuntimeError('db down')])
    def test_a_feed_failure_gives_no_rows_not_an_error(self, feed):
        kw = {'side_effect': feed} if isinstance(feed, Exception) else {'return_value': feed}
        with patch.object(TrackingSystemService, 'converted_sales', **kw):
            assert _repo().get_converted_sale_rows(date(2026, 12, 1), date(2026, 12, 31)) == []

    def test_an_oracle_failure_gives_no_rows(self):
        repo = _repo()
        repo.execute_query.side_effect = RuntimeError('ORA-12541')
        with patch.object(TrackingSystemService, 'converted_sales', return_value=[CONVERTED]):
            assert repo.get_converted_sale_rows(date(2026, 12, 1), date(2026, 12, 31)) == []


class TestAllSalesData:

    def test_the_month_includes_converted_sales(self):
        with patch.object(TrackingSystemService, 'converted_sales', return_value=[CONVERTED]) as feed:
            df = _repo().get_all_sales_data(2026, 12)
        feed.assert_called_once_with(date(2026, 12, 1), date(2026, 12, 31))
        assert len(df) == 1
        r = df.iloc[0]
        assert r['employee_username'] == 'SALES_TWO' and r['bill_number'] == 'RTV-2029'
        assert r['employee_sid'] == str(EMP) and r['upc_clean'] == '235406'


def _oracle_equivalent():
    """The same sale as CONVERTED, as ALL_SALES_DATA would return it."""
    return {'SALE_ID': 1, 'UPC': '235406', 'BILL_NUMBER': 556, 'BILL_SID': 99,
            'DOC_STORE_CODE': 'RHN', 'SALE_DATE': pd.Timestamp('2026-12-10'),
            'SALE_TIME': '12:00:00', 'CUSTOMER_SID': None, 'EMPLOYEE_SID': EMP,
            'EMPLOYEE_USERNAME': 'SALES_TWO', 'STORE_CODE': 'RHN', 'VENDOR_CODE': 'ABC',
            'IS_JEWELRY': 0, 'CATEGORY': 'SHIRT', 'DEPARTMENT': 'WRTW', 'DISCOUNT_RATE': 0.2,
            'REVENUE_WITH_VAT': 8_800_000, 'REVENUE_BEFORE_VAT': 8_000_000, 'QTY_SOLD': 1}


def test_a_converted_sale_earns_what_the_same_oracle_sale_would():
    employees = [{'employee_code': 'EMP001', 'employee_username': 'SALES_TWO',
                  'personal_target': 10_000_000, 'full_name': 'Sales Two', 'store_code': 'RHN'}]

    def commission(df):
        repo = MagicMock()
        repo.get_unpaid_bill_amounts.return_value = {}
        repo.get_hand_carry_upcs.return_value = []
        repo.get_all_sales_data.return_value = df
        out = CommissionService(repository=repo).calculate_personal_commissions(
            month=12, year=2026, employees=employees)
        return out.iloc[0]

    with patch.object(TrackingSystemService, 'converted_sales', return_value=[CONVERTED]):
        converted = commission(_repo().get_all_sales_data(2026, 12))
    with patch.object(TrackingSystemService, 'converted_sales', return_value=[]):
        oracle = commission(_repo(sales=(), oracle_sales=[_oracle_equivalent()])
                            .get_all_sales_data(2026, 12))
    assert converted['total'] > 0
    assert converted['total'] == oracle['total']
    assert converted['commission_fashion_fp'] == oracle['commission_fashion_fp']
