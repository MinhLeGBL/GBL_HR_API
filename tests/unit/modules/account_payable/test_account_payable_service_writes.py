"""
Unit tests for AccountPayableService Phase D (write endpoints).

reconcile / unmatch / set_item_custom_rate. Repository + Postgres are
mocked; tests focus on validation, cumulative-cap math, edit-replace
behavior, and legacy propagation.
"""
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from app.modules.account_payable.service import AccountPayableService


FROZEN_TODAY = date(2026, 6, 2)


# ----------------------------------------------------------------------
# Shared fixtures
# ----------------------------------------------------------------------

@pytest.fixture
def sample_bills():
    """4 bills used by both reconcile and PATCH tests.

    - B1 / B2 are open, both in April 2026 (same post_month) — for
      propagation tests.
    - B3 is open in MAY 2026 — different month, shouldn't propagate.
    - B4 is fully_paid (not eligible for propagation).
    """
    return {
        '1001': {
            'doc_no': 'D-1', 'doc_store_code': 'HBT',
            'customer_sid': '1001', 'customer_name': 'Alice',
            'original_charge': 1_000_000, 'total_paid': 0,
            'remaining_unpaid': 1_000_000, 'status': 'open',
            'created_date': '2026-04-10', 'last_payment_date': None,
            'sale_total_amt': 1_100_000, 'post_month': '2026-04',
            'payments': [],
        },
        '1002': {
            'doc_no': 'D-2', 'doc_store_code': 'HBT',
            'customer_sid': '1001', 'customer_name': 'Alice',
            'original_charge': 500_000, 'total_paid': 0,
            'remaining_unpaid': 500_000, 'status': 'open',
            'created_date': '2026-04-15', 'last_payment_date': None,
            'sale_total_amt': 550_000, 'post_month': '2026-04',
            'payments': [],
        },
        '1003': {
            'doc_no': 'D-3', 'doc_store_code': 'RWR',
            'customer_sid': '1002', 'customer_name': 'Bob',
            'original_charge': 800_000, 'total_paid': 0,
            'remaining_unpaid': 800_000, 'status': 'open',
            'created_date': '2026-05-20', 'last_payment_date': None,
            'sale_total_amt': 880_000, 'post_month': '2026-05',
            'payments': [],
        },
        '1004': {
            'doc_no': 'D-4', 'doc_store_code': 'HBT',
            'customer_sid': '1003', 'customer_name': 'Carol',
            'original_charge': 300_000, 'total_paid': 300_000,
            'remaining_unpaid': 0, 'status': 'fully_paid',
            'created_date': '2026-04-01', 'last_payment_date': '2026-04-20',
            'sale_total_amt': 330_000, 'post_month': '2026-04',
            'payments': [],
        },
    }


@pytest.fixture
def mock_repo(sample_bills):
    repo = MagicMock()
    repo.get_all_bills.return_value = sample_bills
    # v2.6.0: no ledger snapshot -> reconcile's date-order check is skipped.
    repo.fetch_ledger_events.return_value = []
    repo.get_bill_items.return_value = []
    # CR #67: reconcile's _pending_payment_for re-runs get_charge_payments.
    # Default to empty so the embedded payment is None when tests don't set
    # it up explicitly. Tests asserting on the embedded payment override.
    repo.get_charge_payments.return_value = []
    return repo


@pytest.fixture
def service(mock_repo):
    return AccountPayableService(repository=mock_repo)


@pytest.fixture(autouse=True)
def freeze_today():
    with patch('app.modules.account_payable.service._today', return_value=FROZEN_TODAY):
        yield


@pytest.fixture
def mock_pg():
    """Patch get_postgres_connection in the service module + stub out the
    rate-lookup + manual-allocations + void helpers so the cursor isn't
    asked to multiplex shapes across SQL queries.

    Each test customizes:
      - cur.fetchall.return_value → existing reconciliations [(bill_sid, amount)]
      - cur.fetchone.return_value → cap-baseline SUM tuple
      - cur.rowcount               → DELETE rowcount (for 409 detection)
    """
    with patch('app.modules.account_payable.service.get_postgres_connection') as m:
        conn = MagicMock()
        cur = MagicMock()
        cur.fetchall.return_value = []
        cur.fetchone.return_value = (0,)
        cur.rowcount = 0
        conn.cursor.return_value.__enter__.return_value = cur
        m.return_value = conn
        # Patch the auxiliary loaders so the same cursor isn't asked to
        # multiplex row shapes. `_load_manual_allocations` and CR #68's
        # `_load_voids_by_bill_sid` both run inside `_load_bills`.
        with patch(
            'app.modules.account_payable.service.AccountPayableService._load_auto_rates',
            return_value={},
        ), patch(
            'app.modules.account_payable.service.AccountPayableService._load_custom_rates',
            return_value={},
        ), patch(
            'app.modules.account_payable.service.AccountPayableService._load_manual_allocations',
            return_value={},
        ), patch(
            'app.modules.account_payable.service.AccountPayableService._load_voids_by_bill_sid',
            return_value={},
        ):
            yield m, conn, cur


# ----------------------------------------------------------------------
# reconcile — validation
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# reconcile — happy paths
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# reconcile — cap + edit + 409
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# reconcile — CR #67 partial / empty / released-edit
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# unmatch
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# set_item_custom_rate — validation + clear path
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# set_item_custom_rate — clear path
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# Classifier — unit tests for _classify_item_bucket
# ----------------------------------------------------------------------

class TestClassifierBucket:

    def test_hand_carry(self):
        bucket = AccountPayableService._classify_item_bucket(
            {'vendor_code': 'CGI', 'upc': 'HC1', 'department': 'WRTW',
             'is_jewelry': 0, 'category': 'BAG', 'discount_rate': 0.0},
            hand_carry_upcs={'HC1'}, creation_month='2026-05',
        )
        assert bucket == ('hand_carry', None)

    def test_suitcase_returns_none(self):
        bucket = AccountPayableService._classify_item_bucket(
            {'vendor_code': 'TVL', 'upc': 'X', 'department': 'BAGS',
             'is_jewelry': 0, 'category': 'TRAVEL', 'discount_rate': 0.0},
            hand_carry_upcs=set(), creation_month='2026-05',
        )
        assert bucket is None

    def test_home_decor(self):
        bucket = AccountPayableService._classify_item_bucket(
            {'vendor_code': 'IKE', 'upc': 'X', 'department': 'HOME',
             'is_jewelry': 0, 'category': 'DECOR', 'discount_rate': 0.0},
            hand_carry_upcs=set(), creation_month='2026-05',
        )
        assert bucket == ('home_decor', None)

    def test_hea_pre_cutoff_is_other(self):
        bucket = AccountPayableService._classify_item_bucket(
            {'vendor_code': 'HEA', 'upc': 'X', 'department': 'COSM',
             'is_jewelry': 0, 'category': 'CREAM', 'discount_rate': 0.0},
            hand_carry_upcs=set(), creation_month='2026-03',
        )
        assert bucket == ('other', None)

    def test_hea_post_cutoff_is_fashion(self):
        bucket = AccountPayableService._classify_item_bucket(
            {'vendor_code': 'HEA', 'upc': 'X', 'department': 'COSM',
             'is_jewelry': 0, 'category': 'CREAM', 'discount_rate': 0.0},
            hand_carry_upcs=set(), creation_month='2026-04',
        )
        assert bucket == ('fashion', 'fp')

    def test_vhernier(self):
        bucket = AccountPayableService._classify_item_bucket(
            {'vendor_code': 'VHN', 'upc': 'J1', 'department': 'JWLY',
             'is_jewelry': 1, 'category': 'NECKLACE', 'discount_rate': 0.0},
            hand_carry_upcs=set(), creation_month='2026-05',
        )
        assert bucket == ('vhernier', None)

    def test_fashion_fp_vs_md_by_discount(self):
        fp = AccountPayableService._classify_item_bucket(
            {'vendor_code': 'GUC', 'upc': 'X', 'department': 'WRTW',
             'is_jewelry': 0, 'category': 'SHIRT', 'discount_rate': 0.15},
            hand_carry_upcs=set(), creation_month='2026-05',
        )
        md = AccountPayableService._classify_item_bucket(
            {'vendor_code': 'GUC', 'upc': 'Y', 'department': 'WRTW',
             'is_jewelry': 0, 'category': 'SHIRT', 'discount_rate': 0.45},
            hand_carry_upcs=set(), creation_month='2026-05',
        )
        assert fp == ('fashion', 'fp')
        assert md == ('fashion', 'md')


# ----------------------------------------------------------------------
# Legacy propagation
# ----------------------------------------------------------------------

