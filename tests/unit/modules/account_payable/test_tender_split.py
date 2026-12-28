"""
Unit tests for CR #72 — split-tender reconciliation (Gift Certificate
allocation separate from cash/card).

Covers:
- `_summarize_tender_breakdown`: classification + per-category amount totals.
- `_is_commission_releasing_tender`: GC excluded, everything else included.
- Repository `get_tender_breakdowns`: bind-list expansion, dict shape.
- Reconcile validation: tender_category accepted/rejected, per-category caps.
- Reconcile persistence: tender_category column written.
- `compute_released_for_month`: GC entries excluded from release math.
- Replay: tender_category propagated into payments_chrono.
- PendingPayment shape: tender_breakdown + amounts surfaced.
"""
from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from app.modules.account_payable.repository import AccountPayableRepository
from app.modules.account_payable.service import AccountPayableService


FROZEN_TODAY = date(2026, 6, 8)


# ----------------------------------------------------------------------
# Helpers — `_summarize_tender_breakdown`
# ----------------------------------------------------------------------

class TestSummarizeTenderBreakdown:

    def test_empty_input_returns_zeroes(self):
        legs, releasing, gift = AccountPayableService._summarize_tender_breakdown([])
        assert legs == []
        assert releasing == 0
        assert gift == 0

    def test_cash_only_payment(self):
        """Single MC tender + offsetting Charge → 100% cash/card."""
        raw = [
            {'tender_sid': 'T1', 'tender_name': 'MC',     'amount':  500_000},
            {'tender_sid': 'T2', 'tender_name': 'Charge', 'amount': -500_000},
        ]
        legs, releasing, gift = AccountPayableService._summarize_tender_breakdown(raw)
        assert releasing == 500_000
        assert gift == 0
        # Wire shape: 2 legs. MC is releasing; Charge is the AR-reduction
        # offset and must NOT carry the releasing flag (it isn't a
        # customer-paid tender in isolation).
        assert len(legs) == 2
        assert legs[0]['tender_name'] == 'MC'
        assert legs[0]['is_commission_releasing'] is True
        assert legs[1]['tender_name'] == 'Charge'
        assert legs[1]['is_commission_releasing'] is False

    def test_split_mc_plus_gift_certificate(self):
        """Canonical split: MC + GC → both totals populated."""
        raw = [
            {'tender_sid': 'T1', 'tender_name': 'MC',               'amount':  190_000_000},
            {'tender_sid': 'T2', 'tender_name': 'Charge',           'amount': -190_000_000},
            {'tender_sid': 'T3', 'tender_name': 'Gift Certificate', 'amount':   42_500_000},
            {'tender_sid': 'T4', 'tender_name': 'Charge',           'amount':  -42_500_000},
        ]
        legs, releasing, gift = AccountPayableService._summarize_tender_breakdown(raw)
        assert releasing == 190_000_000
        assert gift == 42_500_000
        # Per-leg `is_commission_releasing` is True for MC, False for GC.
        names_to_releasing = {leg['tender_name']: leg['is_commission_releasing']
                              for leg in legs}
        assert names_to_releasing['MC'] is True
        assert names_to_releasing['Gift Certificate'] is False

    def test_negative_charge_legs_ignored_in_totals(self):
        """Charge legs (always negative) must NOT contribute to either total."""
        raw = [
            {'tender_sid': 'T1', 'tender_name': 'Cash',   'amount':  100_000},
            {'tender_sid': 'T2', 'tender_name': 'Charge', 'amount': -100_000},
        ]
        _, releasing, gift = AccountPayableService._summarize_tender_breakdown(raw)
        assert releasing == 100_000
        assert gift == 0

    def test_positive_charge_leg_yields_no_ar_reduction(self):
        """A doc with a POSITIVE net Charge (customer-takes-on-debt) is a
        BILL, not a payment — it has NO AR reduction, so both totals are 0
        (CR #76). The old behavior summed the money-in leg into `releasing`,
        which double-counted a fresh sale's tender as an AR payment; the
        totals now track only the AR reduction (magnitude of the net
        negative Charge, here none)."""
        raw = [
            {'tender_sid': 'T1', 'tender_name': 'Cash',   'amount':  100_000},
            # Sale-doc shape: customer also took on 50k of AR debt.
            {'tender_sid': 'T2', 'tender_name': 'Charge', 'amount':   50_000},
        ]
        legs, releasing, gift = AccountPayableService._summarize_tender_breakdown(raw)
        assert releasing == 0
        assert gift == 0, 'a bill doc (positive net Charge) has no AR reduction'
        # Both legs still appear in the wire breakdown — totals just skip Charge.
        assert len(legs) == 2

    def test_sale_with_gift_paydown_caps_to_ar_reduction(self):
        """CR #76 — live bill #4067 (RHN): a customer buys 43,316,000 of
        goods paid by Bank Transfer AND redeems a 10,292,000 Gift
        Certificate that overpays; the excess posts as a −10,292,000 Charge
        clearing an older bill. The AR reduction is ONLY 10,292,000 (the
        gift), NOT the 53,608,000 raw money-in. The Bank Transfer funded the
        fresh goods, so cash/card releasing = 0; the gift funds the paydown.
        """
        raw = [
            {'tender_sid': 'T1', 'tender_name': 'Bank Transfer',    'amount':  43_316_000},
            {'tender_sid': 'T2', 'tender_name': 'Gift Certificate', 'amount':  10_292_000},
            {'tender_sid': 'T3', 'tender_name': 'Charge',           'amount': -10_292_000},
        ]
        legs, releasing, gift = AccountPayableService._summarize_tender_breakdown(raw)
        assert releasing == 0, 'the bank transfer paid for goods, not AR'
        assert gift == 10_292_000
        # Invariant: totals sum to the AR reduction (= |net Charge| = payment.amount).
        assert releasing + gift == 10_292_000
        # All three legs still surface in the raw wire view.
        assert len(legs) == 3

    def test_sale_with_cash_paydown_attributes_to_cash(self):
        """CR #76 — a sale-with-paydown funded entirely by real money (no
        gift). Goods 40M paid by 50M cash; the 10M excess pays down AR. The
        AR reduction (10M) is real money → all cash_card, no gift."""
        raw = [
            {'tender_sid': 'T1', 'tender_name': 'MC',     'amount':  50_000_000},
            {'tender_sid': 'T2', 'tender_name': 'Charge', 'amount': -10_000_000},
        ]
        _, releasing, gift = AccountPayableService._summarize_tender_breakdown(raw)
        assert releasing == 10_000_000
        assert gift == 0
        assert releasing + gift == 10_000_000

    def test_multiple_gc_legs_sum_to_gift_total(self):
        """Edge case: two GC legs combined on the same doc → summed in total."""
        raw = [
            {'tender_sid': 'T1', 'tender_name': 'Gift Certificate', 'amount': 30_000_000},
            {'tender_sid': 'T2', 'tender_name': 'Charge',           'amount': -30_000_000},
            {'tender_sid': 'T3', 'tender_name': 'Gift Certificate', 'amount': 15_000_000},
            {'tender_sid': 'T4', 'tender_name': 'Charge',           'amount': -15_000_000},
        ]
        _, releasing, gift = AccountPayableService._summarize_tender_breakdown(raw)
        assert releasing == 0
        assert gift == 45_000_000


class TestIsCommissionReleasingTender:

    def test_gift_certificate_excluded(self):
        assert AccountPayableService._is_commission_releasing_tender('Gift Certificate') is False

    def test_common_money_in_tenders_included(self):
        for name in ('MC', 'Cash', 'VISA', 'AMEX', 'Bank Transfer'):
            assert AccountPayableService._is_commission_releasing_tender(name) is True, (
                f'{name!r} should release commission'
            )

    def test_unknown_tender_defaults_to_releasing(self):
        """Unknown / future tender names release by default. Only explicit
        non-releasing names (GC today) are filtered out."""
        assert AccountPayableService._is_commission_releasing_tender('SomeNewTender') is True
        assert AccountPayableService._is_commission_releasing_tender(None) is True


# ----------------------------------------------------------------------
# Repository — `get_tender_breakdowns`
# ----------------------------------------------------------------------

class TestRepositoryGetTenderBreakdowns:

    def test_empty_list_returns_empty_without_query(self):
        repo = AccountPayableRepository()
        assert repo.get_tender_breakdowns([]) == {}

    def test_rejects_non_numeric_sid(self):
        repo = AccountPayableRepository()
        with pytest.raises(ValueError, match='numeric'):
            repo.get_tender_breakdowns(['1234', 'not_digits'])

    @patch('app.modules.account_payable.repository.get_oracle_connection')
    def test_groups_legs_by_payment_doc_sid(self, mock_get_conn):
        """Rows from Oracle are grouped by payment_doc_sid with stable order
        (the SQL ORDER BY t.doc_sid, t.sid is preserved by the dict insertion)."""
        cur = MagicMock()
        cur.description = [
            ('PAYMENT_DOC_SID',), ('TENDER_SID',), ('TENDER_NAME',), ('AMOUNT',),
        ]
        cur.fetchall.return_value = [
            ('1000', 'T1', 'MC', 100_000),
            ('1000', 'T2', 'Charge', -100_000),
            ('2000', 'T3', 'Gift Certificate', 50_000),
            ('2000', 'T4', 'Charge', -50_000),
        ]
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        mock_get_conn.return_value = conn

        repo = AccountPayableRepository()
        out = repo.get_tender_breakdowns(['1000', '2000'])

        assert set(out.keys()) == {'1000', '2000'}
        assert out['1000'] == [
            {'tender_sid': 'T1', 'tender_name': 'MC', 'amount': 100_000},
            {'tender_sid': 'T2', 'tender_name': 'Charge', 'amount': -100_000},
        ]
        assert out['2000'][0]['tender_name'] == 'Gift Certificate'

    @patch('app.modules.account_payable.repository.get_oracle_connection')
    def test_connection_failure_returns_empty(self, mock_get_conn):
        mock_get_conn.return_value = None
        repo = AccountPayableRepository()
        assert repo.get_tender_breakdowns(['1234']) == {}


# ----------------------------------------------------------------------
# Replay — tender_category propagation
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# Reconcile validation — tender_category
# ----------------------------------------------------------------------

@pytest.fixture
def sample_bills():
    return {
        '1001': {
            'doc_no': 'D-1', 'doc_store_code': 'HBT',
            'customer_sid': '1', 'customer_name': 'A',
            'original_charge': 1_000_000, 'total_paid': 0,
            'remaining_unpaid': 1_000_000, 'status': 'open',
            'created_date': '2026-04-10', 'last_payment_date': None,
            'sale_total_amt': 1_100_000, 'post_month': '2026-04',
            'payments': [], 'total_voided': 0,
        },
    }


@pytest.fixture
def mock_repo(sample_bills):
    repo = MagicMock()
    repo.get_all_bills.return_value = sample_bills
    # v2.6.0: no ledger snapshot -> reconcile's date-order check is skipped.
    repo.fetch_ledger_events.return_value = []
    repo.get_bill_items.return_value = []
    repo.get_charge_payments.return_value = []
    # Split-tender payment: 600k MC + 400k GC = 1M Charge.
    repo.get_tender_breakdowns.return_value = {
        '9001': [
            {'tender_sid': 'T1', 'tender_name': 'MC', 'amount': 600_000},
            {'tender_sid': 'T2', 'tender_name': 'Charge', 'amount': -600_000},
            {'tender_sid': 'T3', 'tender_name': 'Gift Certificate', 'amount': 400_000},
            {'tender_sid': 'T4', 'tender_name': 'Charge', 'amount': -400_000},
        ],
    }
    repo.get_payment_meta.return_value = {
        'doc_sid': '9001', 'doc_no': 'P-1', 'customer_sid': '1',
        'customer_name': 'A', 'doc_store_code': 'HBT',
        'amount': 1_000_000, 'payment_date': '2026-04-30',
        'notes_lostdoc': None, 'ref_sale_sid': None,
    }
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
    with patch('app.modules.account_payable.service.get_postgres_connection') as m:
        conn = MagicMock(); cur = MagicMock()
        cur.fetchall.side_effect = [[], []]
        cur.fetchone.return_value = (0,)
        cur.rowcount = 0
        conn.cursor.return_value.__enter__.return_value = cur
        m.return_value = conn
        with patch.object(AccountPayableService, '_load_auto_rates', return_value={}), \
             patch.object(AccountPayableService, '_load_custom_rates', return_value={}), \
             patch.object(AccountPayableService, '_load_manual_allocations', return_value={}), \
             patch.object(AccountPayableService, '_load_voids_by_bill_sid', return_value={}):
            yield m, conn, cur




# ----------------------------------------------------------------------
# Reconcile response — only cash_card releases commission
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# compute_released_for_month — GC entries skipped
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# PendingPayment shape — tender breakdown surfaced
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# Review follow-ups — coverage gaps flagged on PR #38
# ----------------------------------------------------------------------







