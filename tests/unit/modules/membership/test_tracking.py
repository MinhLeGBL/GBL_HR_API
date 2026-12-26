"""
Unit tests for membership tier tracking — pure logic (membership 1.0.0;
moved from crm 1.3.0). No database.
"""
from datetime import date

import pytest

from app.modules.membership.tracking import (
    build_backfill_events,
    build_year_view,
    classify_change,
    diff_tiers,
    normalize_tier,
    parse_valid_from,
    tier_as_of,
)


def _ev(sid, old, new, d, estimated=False, source='sync', id_=0):
    return {'id': id_, 'customer_sid': sid, 'old_tier': old, 'new_tier': new,
            'effective_date': d, 'estimated': estimated, 'source': source,
            'detected_at': None, 'valid_from_raw': None, 'note': None}


# ===========================================================================
# Pure logic
# ===========================================================================

class TestNormalizeAndParse:

    @pytest.mark.parametrize('raw,expected', [
        ('DIAMOND', 'DIAMOND'), (' gold ', 'GOLD'), ('Member', 'MEMBER'),
        ('', None), ('   ', None), (None, None), ('gold  vip', 'GOLD VIP'),
    ])
    def test_normalize_tier(self, raw, expected):
        assert normalize_tier(raw) == expected

    @pytest.mark.parametrize('raw,expected', [
        ('01-Apr-24', date(2024, 4, 1)), ('23-Dec-25', date(2025, 12, 23)),
        ('05/07/2024', date(2024, 7, 5)), ('2025-01-01', date(2025, 1, 1)),
        ('Test', None), ('', None), (None, None),
    ])
    def test_parse_valid_from(self, raw, expected):
        assert parse_valid_from(raw) == expected


class TestClassifyChange:

    @pytest.mark.parametrize('old,new,expected', [
        ('MEMBER', 'GOLD', 'upgrade'), ('GOLD', 'DIAMOND', 'upgrade'),
        (None, 'MEMBER', 'upgrade'), ('DIAMOND', 'GOLD', 'downgrade'),
        ('GOLD', None, 'downgrade'), ('MEMBER', 'STAFF', 'change'),
        ('GOLD', 'GOLD', None),
    ])
    def test_classify(self, old, new, expected):
        assert classify_change(old, new) == expected


class TestDiffTiers:

    def test_records_changes_and_skips_unchanged(self):
        current = [
            {'customer_sid': 1, 'tier': 'GOLD', 'valid_from_raw': None},     # unchanged
            {'customer_sid': 2, 'tier': 'DIAMOND', 'valid_from_raw': 'x'},   # upgrade
            {'customer_sid': 3, 'tier': None, 'valid_from_raw': None},       # tier removed
            {'customer_sid': 4, 'tier': 'MEMBER', 'valid_from_raw': None},   # first seen
            {'customer_sid': 5, 'tier': None, 'valid_from_raw': None},       # never had one
        ]
        latest = {1: 'GOLD', 2: 'GOLD', 3: 'MEMBER'}
        events = diff_tiers(current, latest, date(2026, 12, 26))
        by_sid = {e['customer_sid']: e for e in events}
        assert set(by_sid) == {2, 3, 4}
        assert by_sid[2]['old_tier'] == 'GOLD' and by_sid[2]['new_tier'] == 'DIAMOND'
        assert by_sid[2]['source'] == 'sync' and by_sid[2]['valid_from_raw'] == 'x'
        assert by_sid[3]['new_tier'] is None
        assert by_sid[4]['source'] == 'initial' and by_sid[4]['old_tier'] is None
        assert all(e['effective_date'] == date(2026, 12, 26) for e in events)

    def test_second_run_is_idempotent(self):
        current = [{'customer_sid': 1, 'tier': 'GOLD', 'valid_from_raw': None}]
        first = diff_tiers(current, {}, date(2026, 12, 26))
        latest = {e['customer_sid']: e['new_tier'] for e in first}
        assert diff_tiers(current, latest, date(2026, 12, 26)) == []


class TestTierAsOf:

    def test_unknown_before_first_event(self):
        evs = [_ev(1, None, 'GOLD', date(2026, 3, 10))]
        assert tier_as_of(evs, date(2026, 3, 9)) == (None, False, False)
        assert tier_as_of(evs, date(2026, 3, 10)) == ('GOLD', True, False)

    def test_latest_event_wins(self):
        evs = [_ev(1, None, 'GOLD', date(2024, 1, 1), estimated=True),
               _ev(1, 'GOLD', 'DIAMOND', date(2026, 12, 25))]
        assert tier_as_of(evs, date(2025, 6, 30)) == ('GOLD', True, True)
        assert tier_as_of(evs, date(2026, 12, 31)) == ('DIAMOND', True, False)


class TestBuildYearView:

    def _view(self, events, today=date(2026, 12, 25), started=date(2026, 12, 25),
              customers=None, spend=None):
        by = {}
        for e in events:
            by.setdefault(e['customer_sid'], []).append(e)
        return build_year_view(2026, today, customers or {}, by, spend or {}, started)

    def test_month_statuses(self):
        view = self._view([_ev(1, None, 'GOLD', date(2026, 12, 25))])
        statuses = [m['status'] for m in view['months']]
        assert statuses[:11] == ['untracked'] * 11
        assert statuses[11] == 'tracked'
        assert view['months'][11]['as_of'] == '2026-12-25'  # running month = today

    def test_future_months(self):
        view = self._view([_ev(1, None, 'GOLD', date(2026, 1, 5))], today=date(2026, 3, 15),
                          started=date(2026, 1, 5))
        assert [m['status'] for m in view['months']][:4] == ['tracked', 'tracked', 'tracked', 'future']
        assert view['customers'][0]['tiers'][3] is None

    def test_estimated_months_and_counts(self):
        events = [_ev(1, None, 'GOLD', date(2023, 12, 6), estimated=True, source='backup'),
                  _ev(1, 'GOLD', 'DIAMOND', date(2026, 5, 1), estimated=True, source='valid_from'),
                  _ev(1, 'DIAMOND', 'DIAMOND', date(2026, 12, 25), source='snapshot'),
                  _ev(2, None, 'MEMBER', date(2023, 12, 6), estimated=True, source='backup'),
                  _ev(2, 'MEMBER', 'MEMBER', date(2026, 12, 25), source='snapshot')]
        view = self._view(events, customers={1: {'name': 'A', 'tier': 'DIAMOND'},
                                             2: {'name': 'B', 'tier': 'MEMBER'}})
        months = view['months']
        assert months[0]['status'] == 'estimated'
        assert months[0]['counts']['GOLD'] == 1 and months[0]['counts']['MEMBER'] == 1
        assert months[4]['counts']['DIAMOND'] == 1 and months[4]['upgrades'] == 1
        assert months[11]['status'] == 'tracked'
        row = next(r for r in view['customers'] if r['customer_sid'] == '1')
        assert row['tiers'][3] == 'GOLD' and row['tiers'][4] == 'DIAMOND'
        assert row['changes'][4] == 'upgrade'
        assert row['estimated'][4] is True and row['estimated'][11] is False
        # Diamond sorts before Member
        assert [r['customer_sid'] for r in view['customers']] == ['1', '2']

    def test_january_change_compares_with_december(self):
        events = [_ev(1, None, 'GOLD', date(2025, 6, 1)),
                  _ev(1, 'GOLD', 'MEMBER', date(2026, 1, 10))]
        view = self._view(events, started=date(2025, 6, 1))
        assert view['customers'][0]['changes'][0] == 'downgrade'
        assert view['months'][0]['downgrades'] == 1

    def test_customer_without_any_tier_in_year_is_omitted(self):
        events = [_ev(1, None, 'GOLD', date(2025, 1, 1)),
                  _ev(1, 'GOLD', None, date(2025, 6, 1))]
        assert self._view(events, started=date(2025, 1, 1))['customers'] == []

    def test_removed_tier_counts_as_none_and_spend_attached(self):
        events = [_ev(1, None, 'GOLD', date(2026, 1, 1)),
                  _ev(1, 'GOLD', None, date(2026, 3, 1))]
        spend = {1: {2: {'revenue': 5_000_000, 'invoices': 2}}}
        view = self._view(events, started=date(2026, 1, 1), spend=spend,
                          customers={1: {'cust_code': '900009', 'name': 'A', 'phone': '090',
                                         'tier': None, 'valid_from_raw': None, 'active': True}})
        row = view['customers'][0]
        assert row['tiers'][:3] == ['GOLD', 'GOLD', None]
        assert row['changes'][2] == 'downgrade'
        assert view['months'][2]['counts']['NONE'] == 1
        assert row['revenue'][1] == 5_000_000 and row['invoices'][1] == 2
        assert row['cust_code'] == '900009'

    def test_customer_sid_is_a_string(self):
        sid = 690000000000000002  # > Number.MAX_SAFE_INTEGER
        view = self._view([_ev(sid, None, 'GOLD', date(2026, 12, 25))])
        assert view['customers'][0]['customer_sid'] == '690000000000000002'


class TestBuildBackfillEvents:

    BASE, SNAP = date(2023, 12, 6), date(2026, 12, 25)

    def _run(self, baseline, snapshot):
        return build_backfill_events(baseline, self.BASE, snapshot, self.SNAP)

    @staticmethod
    def _row(sid, tier, vf=None, created=None):
        return {'customer_sid': sid, 'tier': tier, 'valid_from_raw': vf, 'created': created}

    @staticmethod
    def _of(out, sid):
        return [(e['source'], e['old_tier'], e['new_tier'], e['effective_date'])
                for e in out['events'] if e['customer_sid'] == sid]

    def test_backup_change_dated_by_valid_from(self):
        out = self._run({1: 'GOLD'}, [self._row(1, 'DIAMOND', '01-Apr-24')])
        assert self._of(out, 1) == [
            ('backup', None, 'GOLD', self.BASE),
            ('valid_from', 'GOLD', 'DIAMOND', date(2024, 4, 1)),
            ('snapshot', 'DIAMOND', 'DIAMOND', self.SNAP)]

    def test_renewal_backup_wins_over_tier_below_rule(self):
        # Diamond in the backup AND now, Valid from 2024: a renewal, never Gold.
        out = self._run({1: 'DIAMOND'}, [self._row(1, 'DIAMOND', '01-Apr-24')])
        assert self._of(out, 1) == [('backup', None, 'DIAMOND', self.BASE),
                                    ('snapshot', 'DIAMOND', 'DIAMOND', self.SNAP)]
        assert out['assumed'] == 0 and out['undated'] == 0

    def test_backup_downgrade_keeps_backup_tier_until_valid_from(self):
        # Backup Diamond, now Gold: no invented Member step, no tier-below.
        out = self._run({1: 'DIAMOND'}, [self._row(1, 'GOLD', '01-Jan-25')])
        assert [e[2] for e in self._of(out, 1)] == ['DIAMOND', 'GOLD', 'GOLD']

    def test_not_in_backup_diamond_was_gold_before_valid_from(self):
        out = self._run({}, [self._row(1, 'DIAMOND', '11-Mar-26', created=date(2024, 6, 1))])
        assert self._of(out, 1) == [
            ('assumed', None, 'GOLD', date(2024, 6, 1)),
            ('valid_from', 'GOLD', 'DIAMOND', date(2026, 3, 11)),
            ('snapshot', 'DIAMOND', 'DIAMOND', self.SNAP)]
        assert out['assumed'] == 1

    def test_not_in_backup_gold_was_member_before_valid_from(self):
        out = self._run({}, [self._row(1, 'GOLD', '01-Jul-24')])  # no creation date
        assert self._of(out, 1)[:2] == [
            ('assumed', None, 'MEMBER', self.BASE),
            ('valid_from', 'MEMBER', 'GOLD', date(2024, 7, 1))]

    def test_member_valid_from_is_not_used_for_tier_below(self):
        out = self._run({}, [self._row(1, 'MEMBER', '01-Apr-24', created=date(2024, 2, 1))])
        assert self._of(out, 1)[0] == ('created', None, 'MEMBER', date(2024, 2, 1))
        assert out['assumed'] == 0

    def test_created_after_valid_from_starts_at_creation(self):
        out = self._run({}, [self._row(1, 'GOLD', '01-Apr-24', created=date(2024, 5, 1))])
        assert self._of(out, 1)[0] == ('created', None, 'GOLD', date(2024, 5, 1))

    def test_undated_change_and_ignored_values(self):
        out = self._run({1: 'DIAMOND', 2: None},
                        [self._row(1, 'GOLD'),                     # changed, no date
                         self._row(2, None),                       # blank both times
                         self._row(3, None, created=date(2025, 1, 1)),  # never tiered
                         self._row(4, 'GOLD', '01-Apr-22')])       # Valid from before backup
        assert out['undated'] == 1
        assert [e[0] for e in self._of(out, 1)] == ['backup', 'snapshot']
        assert self._of(out, 2) == [] and self._of(out, 3) == []
        assert [e[0] for e in self._of(out, 4)] == ['snapshot']

    def test_undated_change_is_flagged_on_the_snapshot_event(self):
        out = self._run({1: 'DIAMOND', 2: 'GOLD'}, [self._row(1, 'GOLD'), self._row(2, 'DIAMOND', '01-Apr-24')])
        snap = {e['customer_sid']: e for e in out['events'] if e['source'] == 'snapshot'}
        assert snap[1]['date_unknown'] is True and 'unknown date' in snap[1]['note']
        assert (snap[1]['old_tier'], snap[1]['new_tier']) == ('DIAMOND', 'GOLD')
        assert snap[2]['date_unknown'] is False
        assert all(not e['date_unknown'] for e in out['events'] if e['source'] != 'snapshot')

    def test_only_snapshot_is_exact(self):
        out = self._run({1: 'GOLD'}, [self._row(1, 'DIAMOND', '01-Apr-24'),
                                      self._row(2, 'GOLD', '01-Jul-24')])
        assert all(e['estimated'] == (e['source'] != 'snapshot') for e in out['events'])
