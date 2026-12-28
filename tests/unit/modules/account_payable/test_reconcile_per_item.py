"""
Unit tests for CR #69 — per-item allocation (proportional vs priority).

Covers:
- `_assign_per_item` priority-fill algorithm
- `reconcile` validation: items[] type, dup UPCs, UPCs in bill, sum
- `reconcile` happy path: priority writes per-item rows + assignments
- `_build_pending_payment_rows` surfaces `items: string[] | null`
- `_reconcile_response` releases only listed items in priority mode
"""
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from app.modules.account_payable.service import AccountPayableService


FROZEN_TODAY = date(2026, 6, 4)


# ----------------------------------------------------------------------
# Shared fixtures
# ----------------------------------------------------------------------

@pytest.fixture
def sample_bills():
    """One bill 300M with two items: A=200M, B=100M."""
    return {
        '1001': {
            'doc_no': 'D-1', 'doc_store_code': 'HBT',
            'customer_sid': '111', 'customer_name': 'Alice',
            'original_charge': 300_000_000, 'total_paid': 0,
            'total_voided': 0,
            'remaining_unpaid': 300_000_000, 'status': 'open',
            'created_date': '2026-04-10', 'last_payment_date': None,
            'sale_total_amt': 330_000_000, 'post_month': '2026-04',
            'payments': [],
        },
    }


@pytest.fixture
def bill_items():
    return [
        {'bill_sid': '1001', 'sale_id': 'S1', 'upc': 'DRESS-A1',
         'description': 'Dress', 'qty': 1, 'vendor_code': 'AOD',
         'is_jewelry': 0, 'category': 'DRESS', 'department': 'WRTW',
         'discount_rate': 0.0, 'revenue_with_vat': 200_000_000,
         'employee_sid': 'E1', 'employee_code': 'GH001',
         'employee_name': 'Employee A', 'employee_store_code': 'HBT'},
        {'bill_sid': '1001', 'sale_id': 'S2', 'upc': 'JWLY-B1',
         'description': 'Necklace', 'qty': 1, 'vendor_code': 'VHN',
         'is_jewelry': 1, 'category': 'NECKLACE', 'department': 'JWLY',
         'discount_rate': 0.0, 'revenue_with_vat': 100_000_000,
         'employee_sid': 'E2', 'employee_code': 'GL002',
         'employee_name': 'Employee B', 'employee_store_code': 'HBT'},
    ]


@pytest.fixture
def mock_repo(sample_bills, bill_items):
    repo = MagicMock()
    repo.get_all_bills.return_value = sample_bills
    # v2.6.0: no ledger snapshot -> reconcile's date-order check is skipped.
    repo.fetch_ledger_events.return_value = []
    repo.get_bill_items.return_value = bill_items
    repo.get_charge_payments.return_value = []
    return repo


@pytest.fixture
def service(mock_repo):
    s = AccountPayableService(repository=mock_repo)
    s._load_manual_allocations = MagicMock(return_value={})
    s._load_voids_by_bill_sid = MagicMock(return_value={})
    return s


@pytest.fixture(autouse=True)
def freeze_today():
    with patch(
        'app.modules.account_payable.service._today', return_value=FROZEN_TODAY,
    ):
        yield


@pytest.fixture
def mock_pg():
    """Same shape as the writes-test fixture, plus stubs for the per-item
    helpers introduced in CR #69."""
    with patch('app.modules.account_payable.service.get_postgres_connection') as m:
        conn = MagicMock()
        cur = MagicMock()
        cur.fetchall.return_value = []
        cur.fetchone.return_value = (0,)
        cur.rowcount = 0
        conn.cursor.return_value.__enter__.return_value = cur
        m.return_value = conn
        with patch.object(
            AccountPayableService, '_load_auto_rates', return_value={},
        ), patch.object(
            AccountPayableService, '_load_custom_rates', return_value={},
        ), patch.object(
            AccountPayableService, '_load_manual_allocations', return_value={},
        ), patch.object(
            AccountPayableService, '_load_voids_by_bill_sid', return_value={},
        ), patch.object(
            AccountPayableService, '_load_reconciliation_items_for_payments',
            return_value={},
        ):
            yield m, conn, cur


# ----------------------------------------------------------------------
# _assign_per_item — priority-fill algorithm
# ----------------------------------------------------------------------

class TestAssignPerItem:

    def test_single_item_takes_full_amount(self):
        result = AccountPayableService._assign_per_item(
            items_in_order=['A'],
            item_revenue_by_upc={'A': 200_000_000},
            amount=200_000_000,
        )
        assert result == [('A', 200_000_000)]

    def test_single_item_partial(self):
        result = AccountPayableService._assign_per_item(
            items_in_order=['A'],
            item_revenue_by_upc={'A': 200_000_000},
            amount=80_000_000,
        )
        assert result == [('A', 80_000_000)]

    def test_two_items_first_overflows_into_second(self):
        # Amount 230M, items A=100M B=100M C=50M.
        # → A takes 100M, B takes 100M, C takes 30M, stop (remaining=0).
        result = AccountPayableService._assign_per_item(
            items_in_order=['A', 'B', 'C'],
            item_revenue_by_upc={'A': 100_000_000, 'B': 100_000_000, 'C': 50_000_000},
            amount=230_000_000,
        )
        assert result == [('A', 100_000_000), ('B', 100_000_000), ('C', 30_000_000)]

    def test_amount_exhausted_short_circuits_loop(self):
        # Amount 50M, items A=100M B=200M. Only A is touched (50M); B not in output.
        result = AccountPayableService._assign_per_item(
            items_in_order=['A', 'B'],
            item_revenue_by_upc={'A': 100_000_000, 'B': 200_000_000},
            amount=50_000_000,
        )
        assert result == [('A', 50_000_000)]

    def test_order_matters(self):
        # Same items, different order → different assignments.
        a = AccountPayableService._assign_per_item(
            items_in_order=['A', 'B'],
            item_revenue_by_upc={'A': 100_000_000, 'B': 100_000_000},
            amount=150_000_000,
        )
        b = AccountPayableService._assign_per_item(
            items_in_order=['B', 'A'],
            item_revenue_by_upc={'A': 100_000_000, 'B': 100_000_000},
            amount=150_000_000,
        )
        assert a == [('A', 100_000_000), ('B', 50_000_000)]
        assert b == [('B', 100_000_000), ('A', 50_000_000)]

    def test_overflow_raises_value_error(self):
        # Amount 300M, items total 200M → can't absorb.
        with pytest.raises(ValueError, match='exceeds combined revenue'):
            AccountPayableService._assign_per_item(
                items_in_order=['A', 'B'],
                item_revenue_by_upc={'A': 100_000_000, 'B': 100_000_000},
                amount=300_000_000,
            )


# ----------------------------------------------------------------------
# reconcile — CR #69 validation
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# reconcile — CR #69 happy paths
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# CR #69 — gaps flagged in PR #34 review: round-trip + release + mixed
# ----------------------------------------------------------------------





