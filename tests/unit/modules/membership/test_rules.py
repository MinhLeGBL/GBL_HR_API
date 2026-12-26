"""
Unit tests for the membership policy checks (membership 1.0.0).

Policy (user, 2026-12-25): GOLD = one bill >= 5K USD or 1-year cumulative
>= 10K USD; DIAMOND = one bill >= 10K USD or 1-year cumulative >= 20K USD;
keeping a tier needs the same. A rate of 1 makes the thresholds read in USD.
"""
from datetime import date, timedelta

import pytest

from app.modules.membership.rules import (
    DEFAULT_SETTINGS,
    add_one_year,
    evaluate_customer,
    exception_covers,
    fingerprint,
    qualified_tier,
    roll_valid_from,
    spend_window,
    tier_progress,
    thresholds_vnd,
    undated_finding,
    window_stats,
)

TODAY = date(2026, 12, 25)
USD = {**DEFAULT_SETTINGS, 'usd_vnd_rate': 1}


def _bill(amount, days_ago=10, doc_no=1):
    return {'bill_date': TODAY - timedelta(days=days_ago), 'amount': amount,
            'doc_no': doc_no, 'store_code': 'S1'}


def _cust(tier, valid_from='01-Jan-26'):
    return {'customer_sid': 1, 'tier': tier, 'valid_from_raw': valid_from}


def _kinds(findings):
    return [(f['kind'], f['target_tier']) for f in findings]


class TestHelpers:

    def test_thresholds_convert_at_rate(self):
        th = thresholds_vnd(DEFAULT_SETTINGS)
        assert th['GOLD'] == {'single': 5000 * 26080, 'annual': 10000 * 26080}
        assert th['DIAMOND']['single'] == 10000 * 26080

    def test_add_one_year_leap_day(self):
        assert add_one_year(date(2024, 2, 29)) == date(2025, 2, 28)
        assert add_one_year(date(2025, 4, 1)) == date(2026, 4, 1)

    def test_window_stats_is_inclusive(self):
        bills = [_bill(100, 0), _bill(300, 5), _bill(900, 6)]
        st = window_stats(bills, TODAY - timedelta(days=5), TODAY)
        assert st['cumulative'] == 400 and st['bill_count'] == 2
        assert st['largest_bill']['amount'] == 300

    @pytest.mark.parametrize('bills,expected', [
        ([], (None, None)),
        ([_bill(4999)], (None, None)),
        ([_bill(5000)], ('GOLD', 'single')),
        ([_bill(4000), _bill(4000), _bill(2000)], ('GOLD', 'cumulative')),
        ([_bill(7000), _bill(3500)], ('GOLD', 'both')),
        ([_bill(10000)], ('DIAMOND', 'single')),
        ([_bill(9000), _bill(9000), _bill(9000)], ('DIAMOND', 'cumulative')),
        ([_bill(10000), _bill(10000)], ('DIAMOND', 'both')),
    ])
    def test_qualified_tier(self, bills, expected):
        st = window_stats(bills, TODAY - timedelta(days=364), TODAY)
        assert qualified_tier(st, thresholds_vnd(USD)) == expected


class TestUpgrade:

    def test_single_bill_upgrade_needs_no_approval(self):
        out = evaluate_customer(_cust('MEMBER', None), [_bill(6000)], USD, TODAY)
        assert _kinds(out) == [('UPGRADE', 'GOLD')]
        assert out[0]['approval_required'] is False and out[0]['route'] == 'single'

    @pytest.mark.parametrize('bills,route', [
        ([_bill(6000)], 'single'),
        ([_bill(4000), _bill(4000), _bill(2500)], 'cumulative'),
        ([_bill(7000), _bill(3500)], 'both'),
    ])
    def test_either_condition_raises_and_is_recorded(self, bills, route):
        out = evaluate_customer(_cust('MEMBER', None), bills, USD, TODAY)
        assert _kinds(out) == [('UPGRADE', 'GOLD')]
        assert out[0]['evidence']['route'] == route

    def test_renew_records_route(self):
        out = evaluate_customer(_cust('GOLD', '01-Dec-25'), [_bill(1000, 40), _bill(5500, 40)], USD, TODAY)
        assert _kinds(out) == [('RENEW', 'GOLD')] and out[0]['evidence']['route'] == 'single'

    def test_cumulative_only_upgrade_needs_approval(self):
        out = evaluate_customer(_cust(None, None), [_bill(4000), _bill(4000), _bill(2500)], USD, TODAY)
        assert _kinds(out) == [('UPGRADE', 'GOLD')]
        assert out[0]['approval_required'] is True

    def test_gold_to_diamond_supersedes_review(self):
        # Membership year is over too, but the upgrade is the only finding.
        out = evaluate_customer(_cust('GOLD', '01-Jan-25'), [_bill(15000)], USD, TODAY)
        assert _kinds(out) == [('UPGRADE', 'DIAMOND')]
        assert out[0]['evidence']['review_date'] == '2026-01-01'

    def test_bills_older_than_a_year_do_not_count(self):
        out = evaluate_customer(_cust('MEMBER', None), [_bill(6000, days_ago=365)], USD, TODAY)
        assert out == []


class TestReview:

    def test_renew_when_year_over_and_still_qualifies(self):
        out = evaluate_customer(_cust('GOLD', '01-Dec-25'), [_bill(5500, 40)], USD, TODAY)
        assert _kinds(out) == [('RENEW', 'GOLD')]

    def test_downgrade_to_qualified_tier(self):
        out = evaluate_customer(_cust('DIAMOND', '01-Dec-25'), [_bill(6000, 40)], USD, TODAY)
        assert _kinds(out) == [('DOWNGRADE', 'GOLD')]
        keep = out[0]['evidence']['to_keep']
        assert keep['tier'] == 'DIAMOND' and keep['cumulative_shortfall'] == 14000

    def test_downgrade_to_member_when_nothing_qualifies(self):
        out = evaluate_customer(_cust('GOLD', '01-Dec-25'), [_bill(100)], USD, TODAY)
        assert _kinds(out) == [('DOWNGRADE', 'MEMBER')]

    def test_exception_suppresses_downgrade(self):
        ex = {'tier': 'DIAMOND', 'valid_until': None, 'revoked_at': None}
        assert evaluate_customer(_cust('DIAMOND', '01-Dec-25'), [], USD, TODAY, ex) == []

    def test_lower_exception_does_not_cover(self):
        ex = {'tier': 'GOLD', 'valid_until': None, 'revoked_at': None}
        out = evaluate_customer(_cust('DIAMOND', '01-Dec-25'), [], USD, TODAY, ex)
        assert _kinds(out) == [('DOWNGRADE', 'MEMBER')]

    def test_review_day_itself_counts(self):
        out = evaluate_customer(_cust('GOLD', '25-Dec-25'), [], USD, TODAY)
        assert _kinds(out) == [('DOWNGRADE', 'MEMBER')]

    def test_mid_year_no_finding(self):
        assert evaluate_customer(_cust('GOLD', '01-Jun-26'), [], USD, TODAY) == []


class TestAtRisk:

    def test_at_risk_inside_notice_window(self):
        # Review on 2027-01-10: 16 days away, inside the 30-day notice.
        out = evaluate_customer(_cust('GOLD', '10-Jan-26'), [_bill(1000)], USD, TODAY)
        assert _kinds(out) == [('AT_RISK', 'GOLD')]
        assert out[0]['evidence']['review_date'] == '2027-01-10'
        assert out[0]['evidence']['window_start'] == '2026-01-10'

    def test_not_at_risk_when_spend_since_valid_from_qualifies(self):
        assert evaluate_customer(_cust('GOLD', '10-Jan-26'), [_bill(5000)], USD, TODAY) == []

    def test_notice_window_is_three_months(self):
        # Review 2027-03-10 is 75 days away: inside the default 90-day window.
        assert DEFAULT_SETTINGS['review_notice_days'] == 90
        assert _kinds(evaluate_customer(_cust('GOLD', '10-Mar-26'), [], USD, TODAY)) == [('AT_RISK', 'GOLD')]

    def test_not_at_risk_outside_notice_window(self):
        # Review 2027-05-10 is 136 days away.
        assert evaluate_customer(_cust('GOLD', '10-May-26'), [], USD, TODAY) == []

    def test_exception_suppresses_at_risk(self):
        ex = {'tier': 'GOLD', 'valid_until': date(2027, 6, 1), 'revoked_at': None}
        assert evaluate_customer(_cust('GOLD', '10-Jan-26'), [], USD, TODAY, ex) == []


class TestOther:

    def test_missing_valid_from(self):
        out = evaluate_customer(_cust('DIAMOND', 'n/a'), [_bill(20000)], USD, TODAY)
        assert _kinds(out) == [('MISSING_VALID_FROM', None)]

    def test_missing_valid_from_alongside_upgrade(self):
        out = evaluate_customer(_cust('GOLD', None), [_bill(12000)], USD, TODAY)
        assert _kinds(out) == [('UPGRADE', 'DIAMOND'), ('MISSING_VALID_FROM', None)]

    def test_staff_is_outside_the_policy(self):
        assert evaluate_customer(_cust('STAFF', None), [_bill(50000)], USD, TODAY) == []

    def test_member_without_spend_has_no_findings(self):
        assert evaluate_customer(_cust('MEMBER', None), [], USD, TODAY) == []

    @pytest.mark.parametrize('ex,covered', [
        (None, False),
        ({'tier': 'GOLD', 'valid_until': None, 'revoked_at': None}, True),
        ({'tier': 'GOLD', 'valid_until': TODAY, 'revoked_at': None}, True),
        ({'tier': 'GOLD', 'valid_until': TODAY - timedelta(days=1), 'revoked_at': None}, False),
        ({'tier': 'GOLD', 'valid_until': None, 'revoked_at': '2026-12-01'}, False),
    ])
    def test_exception_covers(self, ex, covered):
        assert exception_covers(ex, 'GOLD', TODAY) is covered

    def test_undated_finding(self):
        ev = {'id': 9, 'old_tier': 'DIAMOND', 'new_tier': 'GOLD', 'effective_date': date(2026, 12, 25)}
        f = undated_finding(_cust('GOLD'), ev, date(2023, 12, 6))
        assert (f['kind'], f['current_tier'], f['target_tier']) == ('UNDATED_CHANGE', 'GOLD', 'GOLD')
        assert f['evidence'] == {'event_id': 9, 'old_tier': 'DIAMOND', 'new_tier': 'GOLD',
                                 'known_since': '2023-12-06', 'seen_on': '2026-12-25'}

    def test_fingerprint_changes_with_tier_and_valid_from(self):
        f = {'kind': 'DOWNGRADE', 'target_tier': 'MEMBER'}
        a = fingerprint(_cust('GOLD', '01-Dec-25'), f)
        assert a == 'DOWNGRADE:MEMBER:GOLD:2025-12-01'
        # The tool's own ISO date and Retail Pro's text are the same Valid from.
        assert fingerprint(_cust('GOLD', '2025-12-01'), f) == a
        assert fingerprint(_cust('GOLD', '01-Dec-26'), f) != a
        assert fingerprint(_cust(None, None), {'kind': 'UPGRADE', 'target_tier': 'GOLD'}) == 'UPGRADE:GOLD:-:-'


class TestMembershipYear:
    """User, 2026-12-25: Valid from rolls to its latest anniversary before
    1 Dec 2026, and the spend counted is the bills between Valid from and the
    review date, not a fixed last 12 months."""

    @pytest.mark.parametrize('rp,rolled', [
        (date(2024, 7, 7), date(2026, 7, 7)),     # review 7/7/2027
        (date(2024, 5, 1), date(2026, 5, 1)),     # review 1/5/2027
        (date(2024, 12, 15), date(2025, 12, 15)), # review 15/12/2026: overdue
        (date(2019, 3, 15), date(2026, 3, 15)),
        (date(2025, 12, 1), date(2025, 12, 1)),   # anniversary 2026-12-01 is not before the baseline
        (date(2024, 11, 30), date(2026, 11, 30)),
        (date(2026, 12, 10), date(2026, 12, 10)), # set after the baseline: kept
        (date(2024, 2, 29), date(2026, 2, 28)),
    ])
    def test_roll_valid_from(self, rp, rolled):
        assert roll_valid_from(rp) == rolled

    def test_spend_window_is_the_membership_year(self):
        assert spend_window('GOLD', date(2025, 7, 7), TODAY) == (date(2025, 7, 7), date(2026, 7, 6), 'period')
        assert spend_window('GOLD', date(2026, 5, 1), TODAY) == (date(2026, 5, 1), TODAY, 'period')
        assert spend_window('MEMBER', None, TODAY) == (TODAY - timedelta(days=364), TODAY, 'rolling')
        assert spend_window('GOLD', None, TODAY)[2] == 'rolling'

    def test_bills_after_the_review_date_do_not_renew_the_year(self):
        # Year 01-Dec-25 .. 30-Nov-26; the 5.5K bill is on 15-Dec-26.
        out = evaluate_customer(_cust('GOLD', '01-Dec-25'), [_bill(5500, 10)], USD, TODAY)
        assert _kinds(out) == [('DOWNGRADE', 'MEMBER')]

    def test_bills_before_valid_from_do_not_count(self):
        out = evaluate_customer(_cust('GOLD', '01-Dec-25'), [_bill(5500, 400)], USD, TODAY)
        assert _kinds(out) == [('DOWNGRADE', 'MEMBER')]

    def test_a_year_longer_ago_than_365_days_still_counts_whole(self):
        # Year 07-Jul-25 .. 06-Jul-26 is overdue for review; a bill from Aug-25
        # (more than 365 days ago) is inside it.
        out = evaluate_customer(_cust('GOLD', '2025-07-07'), [_bill(5500, 490)], USD, TODAY)
        assert _kinds(out) == [('RENEW', 'GOLD')]
        assert out[0]['evidence']['review_date'] == '2026-07-07'

    def test_cumulative_adds_up_across_the_year(self):
        bills = [_bill(4000, 300), _bill(3000, 200), _bill(3500, 20)]
        out = evaluate_customer(_cust('GOLD', '2025-12-20'), bills, USD, TODAY)
        assert _kinds(out) == [('RENEW', 'GOLD')] and out[0]['evidence']['route'] == 'cumulative'

    def test_at_risk_counts_the_year_so_far(self):
        # Year 01-Mar-26 .. 28-Feb-27, review in 66 days; 4K so far.
        out = evaluate_customer(_cust('GOLD', '2026-03-01'), [_bill(4000, 200)], USD, TODAY)
        assert _kinds(out) == [('AT_RISK', 'GOLD')]
        out = evaluate_customer(_cust('GOLD', '2026-03-01'), [_bill(4000, 200), _bill(6500, 250)], USD, TODAY)
        assert out == []

    def test_upgrade_from_the_running_year_after_the_review(self):
        # The year 01-Dec-25 .. 30-Nov-26 held 6K (keeps GOLD); 12K on 15-Dec-26
        # belongs to the next year and upgrades.
        out = evaluate_customer(_cust('GOLD', '01-Dec-25'), [_bill(6000, 40), _bill(12000, 10)], USD, TODAY)
        assert _kinds(out) == [('UPGRADE', 'DIAMOND')]
        assert out[0]['evidence']['route'] == 'single'


class TestTierProgress:
    """% achieved toward renewing the tier held and toward the next tier up
    (user, 2026-12-25). USD thresholds: GOLD 5K/10K, DIAMOND 10K/20K."""

    TH = thresholds_vnd(USD)

    def _ev(self, cumulative, largest):
        return {'cumulative': cumulative, 'largest_bill': {'amount': largest} if largest else None}

    def test_gold_takes_the_better_route(self):
        p = tier_progress(self._ev(7000, 4000), 'GOLD', self.TH)
        assert p['renew'] == {'tier': 'GOLD', 'pct': 80, 'single_pct': 80, 'cumulative_pct': 70}
        assert p['upgrade'] == {'tier': 'DIAMOND', 'pct': 40, 'single_pct': 40, 'cumulative_pct': 35}

    def test_member_and_no_tier_only_upgrade_to_gold(self):
        for tier in ('MEMBER', None):
            p = tier_progress(self._ev(2500, None), tier, self.TH)
            assert p['renew'] is None and p['upgrade']['tier'] == 'GOLD' and p['upgrade']['pct'] == 25

    def test_diamond_has_no_upgrade(self):
        p = tier_progress(self._ev(30000, 1000), 'DIAMOND', self.TH)
        assert p['upgrade'] is None and p['renew']['pct'] == 150

    def test_upgrade_measures_the_alerts_target(self):
        p = tier_progress(self._ev(50000, 30000), None, self.TH, upgrade_to='DIAMOND')
        assert p['upgrade']['tier'] == 'DIAMOND' and p['upgrade']['pct'] == 300

    def test_floored_so_100_means_reached(self):
        assert tier_progress(self._ev(9999, 0), 'GOLD', self.TH)['renew']['pct'] == 99

    def test_alert_without_spend_has_none(self):
        assert tier_progress({'event_id': 1}, 'GOLD', self.TH) == {'renew': None, 'upgrade': None}
        assert tier_progress(None, 'GOLD', self.TH) == {'renew': None, 'upgrade': None}
