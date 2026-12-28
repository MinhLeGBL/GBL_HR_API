"""
Membership service — tier tracking + policy checks (module 1.0.0).

Retail Pro keeps the tier in CUSTOMER.INFO1 and overwrites it in place, so this
module is the only record of tier history. It also checks every customer
against the membership policy and raises alerts. Users approve or reject them,
then send IT one email listing what to change in Retail Pro. It never
changes a tier itself: the Oracle account is read-only, and by the user's
instruction the tool notifies, it does not automate.
"""
import logging
import math
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from app.core.database import get_postgres_connection
from . import it_email
from .repository import QUEUED_STATUSES, SETTING_KEYS, MembershipRepository, SyncLooksWrong
from .rules import (CHOICE_TIERS, DECISION_KINDS, DEFAULT_SETTINGS, VIP_TIERS, add_one_year, tier_progress,
                    evaluate_customer, fingerprint, latest_anniversary, minus_one_year,
                    strongest_exception,
                    qualified_tier, roll_valid_from, spend_window, thresholds_vnd,
                    undated_finding, undated_key, window_stats, reject_tiers, YEAR_DAYS)
from .tracking import build_year_view, classify_change, normalize_tier, parse_valid_from

# Business dates are Vietnamese. The server and its timers run in UTC.
_LOCAL_TZ = ZoneInfo('Asia/Ho_Chi_Minh')
MIN_YEAR = 2023
KNOWN_TIERS = ('MEMBER', 'GOLD', 'DIAMOND', 'STAFF')
ALERT_STATUSES = ('open', 'approved', 'rejected', 'waiting', 'dismissed', 'resolved')
# The status filters the page offers on top of the plain statuses.
# 'active' leaves out what is decided and waiting to be sent: those show only
# under 'queued' (Ready to send), never in both (user, 2026-12-25).
STATUS_GROUPS = {'active': ['open', 'waiting'],
                 'queued': list(QUEUED_STATUSES)}
MAX_IT_RECIPIENTS = 20
# A moved review date must be after today and at most this far ahead (a typo guard).
MAX_REVIEW_MOVE_DAYS = 3 * 366
# Dry-run mail (logged, not sent) is only allowed against a local database.
_DRYRUN_SEND_ENVS = ('development', 'testing')
logger = logging.getLogger(__name__)
# An IT email still 'sending' after this long, with no record that it went
# out, is treated as never sent and its alerts go back in the queue.
_STUCK_EMAIL_MINUTES = 30
# IT email sections that give the tool a new Valid from (finish_email stores
# it): an item with none is not sent.
_NEEDS_NEW_VF = ('renew', 'extend', 'review', 'valid_from')
_EMAIL_RE = re.compile(r'^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$')
# Bills are read from the earliest spend window start (a membership year still
# waiting for its review can begin more than a year ago), but never further
# back than this.
_MAX_LOOKBACK_DAYS = 3 * 366
# No sync for this long means the daily job has stopped.
STALE_SYNC_HOURS = 36


# Before this hour (local) a sync dates what it sees to the PREVIOUS day. The
# daily job runs at 02:00 +07 (user, 2026-12-25), when the shops are closed, so
# a change it sees was made the day before — and an edit on the last day of a
# month stays in that month.
_DAY_ROLLOVER_HOUR = 6
# The 2023-12-06 backup: the last date an undated change's old tier is known.
_BACKUP_DATE = date(2023, 12, 6)


def local_today() -> date:
    return datetime.now(_LOCAL_TZ).date()


def sync_effective_date(now: Optional[datetime] = None) -> date:
    """The date a tier change seen at ``now`` is recorded under."""
    now = now or datetime.now(_LOCAL_TZ)
    return now.date() - timedelta(days=1) if now.hour < _DAY_ROLLOVER_HOUR else now.date()


def _iso(v):
    return v.isoformat() if hasattr(v, 'isoformat') else v


def apply_override(cust: Dict[str, Any], override: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    The customer as the policy sees them. ``valid_from_raw`` becomes:
      * 'tool'       the Valid from the tool holds after a renewal, a rejected
                     upgrade/downgrade or a moved review date, while Retail Pro
                     still shows the date that decision replaced (once IT enters
                     any other date, Retail Pro wins);
      * 'rolled'     else Retail Pro's date rolled forward to its latest
                     anniversary before VALID_FROM_BASELINE (user, 2026-12-25);
      * 'retail_pro' else Retail Pro's date as is.
    ``rp_valid_from`` always keeps Retail Pro's raw text.
    """
    rp = cust.get('valid_from_raw')
    if override and (rp or None) == (override['previous_raw'] or None):
        return {**cust, 'valid_from_raw': override['valid_from'].isoformat(),
                'valid_from_source': 'tool', 'rp_valid_from': rp}
    vf = parse_valid_from(rp)
    if vf is not None and roll_valid_from(vf) != vf:
        return {**cust, 'valid_from_raw': roll_valid_from(vf).isoformat(),
                'valid_from_source': 'rolled', 'rp_valid_from': rp}
    return {**cust, 'valid_from_source': 'retail_pro', 'rp_valid_from': rp}


def _text(v: Any) -> str:
    """A request field as trimmed text; anything that is not a string is ''."""
    return v.strip() if isinstance(v, str) else ''


def _whole(v: Any) -> int:
    """A whole number from a request field; 5000.5 or True is refused
    (ValueError / TypeError) instead of being cut down silently."""
    if isinstance(v, bool):
        raise TypeError('not a number')
    if isinstance(v, float):
        if not v.is_integer():
            raise ValueError('not a whole number')
        return int(v)
    return int(v)


def _rate(v: Any) -> float:
    """The exchange rate from a request field: a finite number that fits the
    column (NUMERIC(12,2)). 'NaN' would make every threshold NaN, so nobody
    would qualify for anything; 'inf' overflows the column."""
    if isinstance(v, bool):
        raise TypeError('not a number')
    out = float(v)
    if not math.isfinite(out) or abs(out) >= 1e10:
        raise ValueError('not a usable rate')
    return out


_MAX_WHOLE = 2_147_483_647      # INTEGER columns


def bills_since(customers: List[Dict[str, Any]], today: date) -> date:
    """
    The earliest day any of these customers' spend window starts, and never
    later than 12 months back (the customer dialog lists at least that much);
    never earlier than _MAX_LOOKBACK_DAYS.
    """
    starts = [spend_window(c.get('tier'), parse_valid_from(c.get('valid_from_raw')), today)[0]
              for c in customers]
    return max(min(starts + [today - timedelta(days=YEAR_DAYS - 1)]),
               today - timedelta(days=_MAX_LOOKBACK_DAYS))


def spend_row(sid: int, cust: Dict[str, Any], bills: List[Dict[str, Any]], today: date) -> tuple:
    """
    (customer_sid, spend, largest bill, bill count, from, to, kind): the spend
    the policy counts, VAT included and net of returns (user, 2026-12-27:
    "order by the current spending of their current 12 month membership
    period"). A Gold/Diamond customer with a Valid from: the current membership
    year ('period'); anyone else: the last 12 months ('rolling'). The same
    window and figure as the customer dialog. ``cust`` carries any Valid from
    override already; ``bills`` must not hold bills after ``today``.
    """
    start, end, kind = spend_window(cust.get('tier'), parse_valid_from(cust.get('valid_from_raw')), today)
    w = window_stats(bills, start, end)
    largest = w['largest_bill']['amount'] if w['largest_bill'] else 0
    return sid, round(w['cumulative'], 2), round(largest, 2), w['bill_count'], start, end, kind


# The Customers tab's tier filter: a tier, or NONE for customers without one.
CUSTOMER_TIER_FILTERS = ('DIAMOND', 'GOLD', 'MEMBER', 'STAFF', 'NONE')
CUSTOMERS_PAGE_MAX = 100


def _history_change(ev: Dict[str, Any]) -> Optional[str]:
    """'initial' (first record), 'observed' (re-confirmed), or the change kind."""
    if ev['source'] in ('initial', 'backup'):
        return 'initial'
    return classify_change(ev['old_tier'], ev['new_tier']) or 'observed'


def _instead_note(a: Dict[str, Any]) -> Optional[str]:
    """For IT: why a rejected upgrade/downgrade moves to another tier."""
    if a.get('status') != 'rejected' or not a.get('decided_tier'):
        return None
    word = 'Upgrade' if a['kind'] == 'UPGRADE' else 'Downgrade'
    return (f"{word} to {(a.get('target_tier') or '').title()} not approved: "
            f"{a['decided_tier'].title()} instead")


class MembershipService:

    def __init__(self):
        self.repo = MembershipRepository()

    # ------------------------------------------------------------------
    # Daily job
    # ------------------------------------------------------------------
    def sync(self, triggered_by: str = 'system', today: Optional[date] = None,
             allow_initial: bool = False) -> Dict[str, Any]:
        """
        Record every tier change in Retail Pro since the last sync.

        Refuses while membership_history is empty: the one-time backfill
        (scripts/jobs/membership_backfill.py) must run first, because it
        refuses once any row exists, and a first sync would record every
        customer as 'initial' and lose the 2023 backup and Valid from history.
        ``allow_initial=True`` starts tracking without a backfill, on purpose.
        """
        today = today or sync_effective_date()
        started = datetime.now(_LOCAL_TZ)
        if not allow_initial and self.repo.count_events() == 0:
            error = ('Membership history is empty: run scripts/jobs/membership_backfill.py '
                     '--apply before the first sync.')
            self.repo.log_run('sync', triggered_by, started, None, error)
            return {'success': False, 'code': 'NO_BACKFILL', 'error': error}
        try:
            current = self.repo.fetch_current_tiers()
            phones = self.repo.fetch_customer_phones()
            result = self.repo.record_sync(current, phones, today)
        except SyncLooksWrong as e:
            self.repo.log_run('sync', triggered_by, started, None, str(e))
            return {'success': False, 'code': 'SYNC_REFUSED', 'error': str(e)}
        except Exception as e:
            self.repo.log_run('sync', triggered_by, started, None, str(e))
            raise
        kinds: Dict[str, int] = defaultdict(int)
        for ev in result['events']:
            if ev['source'] == 'initial':
                kinds['initial'] += 1
            else:
                kinds[classify_change(ev['old_tier'], ev['new_tier']) or 'none'] += 1
        summary = {
            'date': today.isoformat(), 'customers': result['customers'],
            'changes': len(result['events']), 'initial': kinds['initial'],
            'upgrades': kinds['upgrade'], 'downgrades': kinds['downgrade'],
            'other': kinds['change'],
        }
        self.repo.log_run('sync', triggered_by, started, summary, None)
        return {'success': True, **summary}

    def evaluate(self, triggered_by: str = 'system', today: Optional[date] = None) -> Dict[str, Any]:
        """Check every customer against the policy and reconcile the alerts."""
        today = today or local_today()
        started = datetime.now(_LOCAL_TZ)
        try:
            settings = self.repo.get_settings()
            overrides = self.repo.valid_from_overrides()
            customers = {sid: apply_override(c, overrides.get(sid))
                         for sid, c in self.repo.list_customers().items()}
            bills = self.repo.fetch_bills(bills_since(list(customers.values()), today))
            by_customer: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
            for ex in self.repo.list_exceptions(active_on=today):
                by_customer[int(ex['customer_sid'])].append(ex)
            declined = self.repo.declined_upgrades(today=today)
            findings, spend_rows = [], []
            for sid, cust in customers.items():
                own = self._bills_until(bills.get(sid, []), today)
                findings += self._findings(sid, cust, own, settings, today,
                                           strongest_exception(by_customer.get(sid, []), today),
                                           declined)
                spend_rows.append(spend_row(sid, cust, own, today))
            for ev in self.repo.list_undated_events():
                sid = int(ev['customer_sid'])
                cust = customers.get(sid, {'tier': None, 'valid_from_raw': None})
                f = undated_finding(cust, ev, _BACKUP_DATE)
                findings.append({**f, 'customer_sid': sid, 'fingerprint': undated_key(ev)})
            applied = self.repo.apply_findings(findings, customers, today)
            # The bills are already here: keep each customer's spend for the
            # Customers tab (membership 1.1.0).
            applied['spend_customers'] = self.repo.replace_spend(spend_rows, today)
        except Exception as e:
            self.repo.log_run('evaluate', triggered_by, started, None, str(e))
            raise
        by_kind: Dict[str, int] = defaultdict(int)
        for f in findings:
            by_kind[f['kind']] += 1
        summary = {'date': today.isoformat(), 'findings': len(findings),
                   'by_kind': dict(by_kind), **applied}
        self.repo.log_run('evaluate', triggered_by, started, summary, None)
        return {'success': True, **summary}

    @staticmethod
    def _findings(sid: int, cust: Dict[str, Any], bills: List[Dict[str, Any]],
                  settings: Dict[str, Any], today: date, exception: Optional[Dict[str, Any]],
                  declined: set) -> List[Dict[str, Any]]:
        """
        The policy findings for one customer, with fingerprints. When an
        upgrade to the tier found was rejected in the last 12 months
        (``declined``: (customer_sid, target_tier)), the check runs again
        without it, so neither the upgrade nor the hidden review is lost.
        """
        out = [{**f, 'customer_sid': sid, 'fingerprint': fingerprint(cust, f)}
               for f in evaluate_customer(cust, bills, settings, today, exception)]
        if any(f['kind'] == 'UPGRADE' and (sid, f['target_tier']) in declined for f in out):
            out = [{**f, 'customer_sid': sid, 'fingerprint': fingerprint(cust, f)}
                   for f in evaluate_customer(cust, bills, settings, today, exception,
                                              skip_upgrade=True)]
        return out

    @staticmethod
    def _bills_until(bills: List[Dict[str, Any]], today: date) -> List[Dict[str, Any]]:
        return [b for b in bills if b['bill_date'] <= today]

    def run_daily(self, triggered_by: str = 'system') -> Dict[str, Any]:
        """
        Sync, then evaluate. Evaluation still runs on yesterday's tiers if the
        sync fails, but not before the backfill (there is nothing to check).
        Also finishes IT emails left half-done by an earlier failure.
        """
        out: Dict[str, Any] = {'success': True}
        try:
            out['sync'] = self.sync(triggered_by)
            if not out['sync']['success']:
                out['success'] = False
        except Exception as e:
            out['success'] = False
            out['sync'] = {'success': False, 'error': str(e)}
        if out['sync'].get('code') == 'NO_BACKFILL':
            out['evaluate'] = {'success': False, 'error': 'skipped: no membership history yet'}
            return self._run_failure(out)
        try:
            out['recovered_emails'] = self.recover_stuck_emails()
        except Exception as e:  # noqa: BLE001 — retried on the next run
            out['recovered_emails'] = {'error': str(e)}
        try:
            out['evaluate'] = self.evaluate(triggered_by)
        except Exception as e:
            out['success'] = False
            out['evaluate'] = {'success': False, 'error': str(e)}
        return self._run_failure(out)

    @staticmethod
    def _run_failure(out: Dict[str, Any]) -> Dict[str, Any]:
        """On a failed run, put the first failure's code and error at the top
        (the route turns the code into the HTTP status)."""
        if out['success']:
            return out
        sync, ev = out.get('sync') or {}, out.get('evaluate') or {}
        if sync.get('success') is False:
            out['code'] = sync.get('code') or 'SYNC_FAILED'
            out['error'] = sync.get('error') or 'The sync failed'
        else:
            out['code'] = ev.get('code') or 'EVALUATE_FAILED'
            out['error'] = ev.get('error') or 'The policy check failed'
        return out

    # ------------------------------------------------------------------
    # Status, changes
    # ------------------------------------------------------------------
    def get_status(self) -> Dict[str, Any]:
        info = self.repo.tracking_info()
        runs = self.repo.list_runs(30)
        last_sync = info['last_sync']
        stale = (last_sync is None or
                 datetime.now(last_sync.tzinfo) - last_sync > timedelta(hours=STALE_SYNC_HOURS))
        last_eval = next((r for r in runs if r['kind'] == 'evaluate' and not r['error']), None)
        return {
            'success': True,
            'tracking_started': _iso(info['tracking_started']),
            'last_sync': _iso(last_sync),
            'sync_stale': stale,
            'last_evaluation': _iso(last_eval['finished_at']) if last_eval else None,
            'event_count': info['event_count'],
            'alerts': self.repo.count_alerts(),
            'runs': [{**r, 'started_at': _iso(r['started_at']),
                      'finished_at': _iso(r['finished_at'])} for r in runs],
        }

    def list_changes(self, days: int = 30, today: Optional[date] = None) -> Dict[str, Any]:
        today = today or local_today()
        rows = self.repo.list_recent_changes(today - timedelta(days=days))
        return {'success': True, 'changes': [{
            **r, 'customer_sid': str(r['customer_sid']),
            'change': _history_change(r),
            'effective_date': _iso(r['effective_date']), 'detected_at': _iso(r['detected_at']),
        } for r in rows]}

    # ------------------------------------------------------------------
    # Alerts
    # ------------------------------------------------------------------
    def list_alerts(self, status: str = 'active', kind: Optional[str] = None) -> Dict[str, Any]:
        statuses = STATUS_GROUPS.get(status, [status])
        if any(s not in ALERT_STATUSES for s in statuses):
            return {'success': False, 'error': f'Unknown status: {status}'}
        rows = self.repo.list_alerts(statuses, kind)
        th = thresholds_vnd(self.repo.get_settings())
        # Progress toward renewing and upgrading, at today's thresholds.
        return {'success': True, 'alerts': [
            {**self._alert_out(r), 'progress': tier_progress(
                r.get('evidence'), r.get('current_tier'), th,
                upgrade_to=r.get('target_tier') if r.get('kind') == 'UPGRADE' else None)}
            for r in rows]}

    @staticmethod
    def _alert_out(r: Dict[str, Any]) -> Dict[str, Any]:
        return {**r, 'customer_sid': str(r['customer_sid']),
                'created_at': _iso(r['created_at']), 'updated_at': _iso(r['updated_at']),
                'resolved_at': _iso(r['resolved_at']), 'decided_at': _iso(r.get('decided_at')),
                'new_valid_from': _iso(r.get('new_valid_from'))}

    def count_alerts(self) -> Dict[str, Any]:
        return {'success': True, **self.repo.count_alerts()}

    def update_alert(self, alert_id: int, status: str, note: Optional[str], user: str) -> Dict[str, Any]:
        """Dismiss or reopen a notice (At risk, Date unknown)."""
        if status not in ('open', 'dismissed'):
            return {'success': False, 'error': 'status must be open or dismissed'}
        if status == 'dismissed' and not _text(note):
            return {'success': False, 'error': 'A reason is required to dismiss an alert'}
        if not self.repo.update_alert_status(alert_id, status, _text(note) or None, user):
            return {'success': False, 'code': 'NOT_FOUND',
                    'error': 'Alert not found, closed, or not a notice (approve or reject upgrades '
                             'and downgrades instead)'}
        return {'success': True}

    def decide(self, alert_ids: List[int], decision: str, note: Optional[str], user: str,
               today: Optional[date] = None, tier: Optional[str] = None) -> Dict[str, Any]:
        """
        Approve, reject or undo upgrades/downgrades (one or many).

        approve  -> APPROVED: goes in the next IT email.
        reject   -> what happens instead (user, 2026-12-28; no reason needed,
                    ``note`` is optional):
                    * ``tier`` empty or 'RENEW': renew. The tier is kept and
                      Valid from moves on 12 months (to the latest anniversary
                      on or before today). REJECTED: goes in the next IT email
                      as "keep the tier, update Valid from". With no Valid
                      from to move (no tier yet, or the first year still
                      running) there is nothing for IT: RESOLVED now.
                    * ``tier`` one of ``reject_tiers``: move to it instead (any
                      tier but the current and the suggested one, above or
                      below). REJECTED with
                      decided_tier: goes in the next IT email on the Upgrade
                      or Downgrade sheet. An alert that tier is not allowed
                      for is skipped.
        undo     -> back to OPEN, if not emailed yet.
        """
        today = today or local_today()
        ids = sorted({int(i) for i in alert_ids or []})
        if not ids:
            return {'success': False, 'error': 'Select at least one alert'}
        note = _text(note) or None
        if decision == 'undo':
            n = self.repo.undo_decisions(ids, user) + self.repo.cancel_review_moves(ids, user)
            return {'success': True, 'updated': n, 'skipped': len(ids) - n}
        if decision not in ('approve', 'reject'):
            return {'success': False, 'error': 'decision must be approve, reject or undo'}
        tier = normalize_tier(tier) if isinstance(tier, str) else None
        if tier == 'RENEW':
            tier = None
        if decision == 'reject' and tier is not None and tier not in CHOICE_TIERS:
            return {'success': False, 'error': f'Unknown tier: {tier}'}
        overrides = self.repo.valid_from_overrides()
        decisions = []
        for a in self.repo.get_alerts(ids):
            if a['status'] != 'open' or a['kind'] not in DECISION_KINDS:
                continue
            if decision == 'approve':
                decisions.append({'id': a['id'], 'status': 'approved'})
                continue
            if tier is not None:
                if tier in reject_tiers(a['kind'], a.get('tier_now') or a.get('current_tier'),
                                        a.get('target_tier')):
                    decisions.append({'id': a['id'], 'status': 'rejected', 'decided_tier': tier})
                continue
            cust = apply_override({'valid_from_raw': a.get('valid_from_raw')},
                                  overrides.get(int(a['customer_sid'])))
            vf = parse_valid_from(cust['valid_from_raw'])
            new_vf = latest_anniversary(vf, today) if vf and a.get('tier_now') in VIP_TIERS else None
            if new_vf is None or new_vf == vf:
                decisions.append({'id': a['id'], 'status': 'resolved', 'resolution': 'rejected'})
            else:
                decisions.append({'id': a['id'], 'status': 'rejected', 'new_valid_from': new_vf})
        n = self.repo.record_decisions(decisions, note, user) if decisions else 0
        return {'success': True, 'updated': n, 'skipped': len(ids) - n}

    # ------------------------------------------------------------------
    # The IT email
    # ------------------------------------------------------------------
    def _queue_items(self, today: date) -> List[Dict[str, Any]]:
        overrides = self.repo.valid_from_overrides()
        items = []
        for a in self.repo.list_queue():
            section = it_email.section_of(a['kind'], a['status'], a.get('decided_tier'),
                                          a.get('tier_now') or a.get('current_tier'))
            if section is None:
                continue
            sid = int(a['customer_sid'])
            cust = apply_override({'valid_from_raw': a.get('valid_from_raw')}, overrides.get(sid))
            vf = parse_valid_from(cust['valid_from_raw'])
            new_vf = a.get('new_valid_from')
            if section in ('renew', 'downgrade'):
                # Worked out at send time: the membership year now beginning
                # (a renewal that waited past another anniversary moves to it).
                new_vf = latest_anniversary(vf, today) if vf else None
            elif section == 'valid_from':
                # The date the tool rolled to, as of sending. None once Retail
                # Pro shows it (or any newer date): nothing left to ask.
                new_vf = vf if cust.get('valid_from_source') == 'rolled' else None
            elif section == 'upgrade':
                # A new card starts the day IT is asked, unless the user moved
                # the review date while the upgrade waited to be sent.
                new_vf = a.get('new_valid_from') or today
            if new_vf is None and section in _NEEDS_NEW_VF:
                # Nothing to tell IT (the Valid from no longer parses): leave it
                # out; the nightly check closes it or raises a missing Valid from.
                continue
            items.append({
                'alert_id': a['id'], 'customer_sid': str(sid), 'section': section,
                'review_date': ((a.get('evidence') or {}).get('review_date') if section == 'review'
                                else _iso(add_one_year(new_vf)) if section == 'valid_from' else None),
                'kind': a['kind'], 'cust_code': a.get('cust_code'), 'name': a.get('name'),
                'phone': a.get('phone'), 'current_tier': a.get('tier_now') or a.get('current_tier'),
                # A rejection that chose another tier sends that tier.
                'target_tier': a.get('decided_tier') or a.get('target_tier'), 'valid_from': _iso(vf),
                'rp_valid_from': a.get('valid_from_raw'), 'new_valid_from': _iso(new_vf),
                # What Retail Pro shows now, as the workbook's "Current Valid
                # from" (the tool's own date only when Retail Pro's is unreadable).
                'current_valid_from': _iso(parse_valid_from(a.get('valid_from_raw')) or vf),
                'approval_required': a.get('approval_required'),
                'decided_by': a.get('decided_by'),
                'note': a.get('status_note') or _instead_note(a),
            })
        return items

    @staticmethod
    def _sections(items: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
        out: Dict[str, List[Dict[str, Any]]] = {s: [] for s in it_email.SECTIONS}
        for it in items:
            out[it['section']].append(it)
        return out

    @staticmethod
    def _mail_mode() -> str:
        """
        'smtp' when sending for real; 'dryrun' when it would only be logged,
        which is allowed only against a local database (development/testing).
        Anywhere else a dry run would close alerts and give the tool new Valid
        from dates while IT gets nothing, so it reads as an error and blocks
        sending.
        """
        import os
        from app.core.mail import DryRunMailer, MailError, get_mailer
        try:
            if not isinstance(get_mailer(), DryRunMailer):
                return 'smtp'
        except MailError as e:
            return f'error: {e}'
        if os.getenv('FLASK_ENV') in _DRYRUN_SEND_ENVS:
            return 'dryrun'
        return ('error: mail is in test mode (dry-run), so nothing would reach IT; '
                'set MAIL_BACKEND=smtp on the server')

    def it_email_preview(self, today: Optional[date] = None) -> Dict[str, Any]:
        today = today or local_today()
        sections = self._sections(self._queue_items(today))
        return {'success': True, 'recipients': self.repo.get_settings()['it_recipients'],
                'mail_mode': self._mail_mode(), 'today': today.isoformat(),
                'counts': {k: len(v) for k, v in sections.items()},
                'total': sum(len(v) for v in sections.values()), 'sections': sections}

    def send_it_email(self, user: str, today: Optional[date] = None) -> Dict[str, Any]:
        """Email IT the whole queue in one message, then move each alert on."""
        from app.core.mail import build_message, get_mailer
        from app.core.mail.mailer import mail_identity

        today = today or local_today()
        recipients = self.repo.get_settings()['it_recipients']
        if not recipients:
            return {'success': False, 'code': 'NO_RECIPIENTS',
                    'error': 'No IT recipients set. Add them on the Settings tab.'}
        mode = self._mail_mode()
        if mode.startswith('error'):
            return {'success': False, 'code': 'MAIL_NOT_READY', 'error': mode[len('error: '):]}
        try:
            self.recover_stuck_emails()
        except Exception as e:  # noqa: BLE001 — a stuck email must not block this one
            logger.exception('membership: recovering stuck IT emails failed: %s', e)
        items = self._queue_items(today)
        if not items:
            return {'success': False, 'error': 'Nothing to send: approve or reject alerts first'}
        sections = self._sections(items)
        counts = {k: len(v) for k, v in sections.items()}
        subject = it_email.subject(sections, today)
        email_id = self.repo.claim_queue([i['alert_id'] for i in items], user, recipients,
                                         subject, counts, items)
        if email_id is None:
            return {'success': False, 'code': 'QUEUE_CHANGED',
                    'error': 'The list changed while you were looking at it. Reload and check it again.'}
        try:
            from_addr, from_name = mail_identity()
            message = build_message(
                subject=subject, body=it_email.text_body(sections, user, today),
                html=it_email.html_body(sections, user, today), to=recipients,
                from_addr=from_addr, from_name=from_name,
                attachments=[(it_email.attachment_name(today), it_email.XLSX_MIME,
                              it_email.workbook(sections))])
            result = get_mailer().send(message, recipients)
        except Exception as e:  # noqa: BLE001 — any failure puts the queue back
            self.repo.fail_email(email_id, str(e))
            return {'success': False, 'code': 'SEND_FAILED', 'error': f'Email not sent: {e}'}
        recorded = self._finish_email(email_id, items, user, result)
        if not recorded:
            return {'success': True, 'email_id': email_id, 'result': result, 'counts': counts,
                    'total': len(items), 'recipients': recipients, 'rechecked': {},
                    'recorded': False,
                    'warning': 'The email was sent, but saving that failed. The alerts will be '
                               'moved on automatically at the next send or nightly run.'}
        # A moved review takes effect now that IT has been told: re-check those
        # customers at once, so one whose new review is near shows as AT_RISK.
        rechecked = {}
        for it in items:
            if it['section'] == 'review':
                try:
                    rechecked[it['customer_sid']] = self.evaluate_one(int(it['customer_sid']), today)['findings']
                except Exception as e:  # noqa: BLE001 — the nightly check catches up
                    rechecked[it['customer_sid']] = f'error: {e}'
        return {'success': True, 'email_id': email_id, 'result': result, 'counts': counts,
                'total': len(items), 'recipients': recipients, 'rechecked': rechecked}

    def _finish_email(self, email_id: int, items: List[Dict[str, Any]], user: str,
                      result: str, attempts: int = 3) -> bool:
        """
        Record a sent email (finish_email), retrying a transient failure. If it
        still fails, note that the mail went out so recover_stuck_emails
        finishes it later instead of leaving its alerts claimed for good.
        """
        error = None
        for _ in range(attempts):
            try:
                self.repo.finish_email(email_id, items, user, result)
                return True
            except Exception as e:  # noqa: BLE001 — retried, then recorded for recovery
                error = e
        try:
            self.repo.mark_email_unrecorded(email_id, result, f'sent; recording failed: {error}')
        except Exception:  # noqa: BLE001 — the row stays 'sending'; recovery re-queues it
            pass
        return False

    def recover_stuck_emails(self) -> Dict[str, int]:
        """
        Finish IT emails left 'sending': one that went out (sent_at set) moves
        its alerts on as finish_email would; one with no record of going out,
        older than _STUCK_EMAIL_MINUTES, puts its alerts back in the queue (IT
        may get that list twice, which is harmless).
        """
        finished = requeued = failed = 0
        for row in self.repo.stuck_emails(_STUCK_EMAIL_MINUTES):
            # One by one: an email that cannot be recorded stays 'sending' and
            # is retried next time, without holding up the others.
            try:
                if row['sent_at'] is not None:
                    self.repo.finish_email(row['id'], row['items'] or [], row['created_by'],
                                           row['result'] or 'sent')
                    finished += 1
                else:
                    self.repo.fail_email(row['id'], 'Did not finish sending; put back in the queue')
                    requeued += 1
            except Exception as e:  # noqa: BLE001 — logged; the others still recover
                logger.exception('membership: IT email %s could not be recovered: %s', row['id'], e)
                failed += 1
        return {'finished': finished, 'requeued': requeued, 'failed': failed}

    def list_it_emails(self) -> Dict[str, Any]:
        rows = self.repo.list_it_emails(30)
        return {'success': True, 'emails': [{
            **{k: v for k, v in r.items() if k != 'items'},
            'recipients': [a for a in (r['recipients'] or '').split(',') if a],
            'created_at': _iso(r['created_at']), 'sent_at': _iso(r['sent_at']),
        } for r in rows]}

    # ------------------------------------------------------------------
    # Customers
    # ------------------------------------------------------------------
    def search_customers(self, q: str = '', tier: Optional[str] = None,
                         page: int = 1, page_size: int = 50) -> Dict[str, Any]:
        """
        Every customer, highest spend first, a page at a time (membership
        1.1.0). The spend is what the policy counts: the membership year, or
        the last 12 months without one (``spend_kind``), as of the last policy
        check (``spend_as_of``); null before the first one. ``q`` narrows by
        name / phone / code; ``tier`` by tier ('NONE' = no tier).

        Each row also carries both Valid from dates (membership 1.2.0, user
        2026-12-27), so a user can see where Retail Pro is behind:
          valid_from_tool    the date the policy uses (rolled forward, or held
                             by the tool after a decision sent to IT); Gold and
                             Diamond only, as nobody else has a membership year;
          valid_from_rp      Retail Pro's, parsed (``valid_from_raw`` is its text);
          valid_from_source  'rolled' | 'tool' | 'retail_pro';
          rp_outdated        Retail Pro does not show the tool's date yet.
        And ``progress`` {renew, upgrade}: how far that spend goes toward
        keeping the tier and toward the next one up, as the Alerts tab shows
        it (``tier_progress``, today's thresholds); both null before a check.
        """
        tier = (tier or '').strip().upper() or None
        if tier and tier not in CUSTOMER_TIER_FILTERS:
            return {'success': False, 'code': 'BAD_TIER',
                    'error': f"Unknown tier filter '{tier}'; use one of {', '.join(CUSTOMER_TIER_FILTERS)}"}
        page = max(1, int(page or 1))
        page_size = max(1, min(int(page_size or 50), CUSTOMERS_PAGE_MAX))
        res = self.repo.customers_page((q or '').strip(), tier, page_size, (page - 1) * page_size)

        def money(v):
            return None if v is None else float(v)

        def day(v):
            return v.isoformat() if v else None
        overrides = self.repo.valid_from_overrides() if res['customers'] else {}
        th = thresholds_vnd(self.repo.get_settings()) if res['customers'] else {}
        customers = []
        for r in res['customers']:
            seen = apply_override(r, overrides.get(int(r['customer_sid'])))
            vip = r.get('tier') in VIP_TIERS
            tool_vf = parse_valid_from(seen['valid_from_raw']) if vip else None
            rp_vf = parse_valid_from(r.get('valid_from_raw'))
            customers.append({
                **r, 'customer_sid': str(r['customer_sid']),
                'spend': money(r.get('spend')), 'largest_bill': money(r.get('largest_bill')),
                'spend_from': day(r.get('spend_from')), 'spend_to': day(r.get('spend_to')),
                'valid_from_tool': day(tool_vf), 'valid_from_rp': day(rp_vf),
                'valid_from_source': seen['valid_from_source'] if vip else None,
                'rp_outdated': bool(tool_vf and tool_vf != rp_vf),
                'progress': tier_progress(
                    None if r.get('spend') is None else
                    {'cumulative': r['spend'], 'largest_bill': {'amount': r.get('largest_bill') or 0}},
                    r.get('tier'), th),
            })
        as_of = res['as_of']
        return {'success': True, 'customers': customers, 'total': res['total'],
                'page': page, 'page_size': page_size, 'tier_counts': res['tier_counts'],
                'spend_as_of': as_of.isoformat() if as_of else None}

    def get_customer(self, customer_sid: int, today: Optional[date] = None) -> Dict[str, Any]:
        """Identity, policy standing (live from Oracle), history, exceptions, alerts."""
        today = today or local_today()
        cust = self.repo.get_customer(customer_sid)
        if not cust:
            return {'success': False, 'code': 'NOT_FOUND', 'error': 'Customer not found'}
        cust = apply_override(cust, self.repo.valid_from_overrides().get(customer_sid))
        settings = self.repo.get_settings()
        th = thresholds_vnd(settings)
        since = bills_since([cust], today)
        bills = self._bills_until(self.repo.fetch_bills(since, customer_sid).get(customer_sid, []), today)
        exceptions = self.repo.list_exceptions(customer_sid=customer_sid)
        active_ex = strongest_exception(exceptions, today)
        vf = parse_valid_from(cust['valid_from_raw'])
        w_start, w_end, w_kind = spend_window(cust.get('tier'), vf, today)
        bills_from = min(w_start, today - timedelta(days=YEAR_DAYS - 1))
        window = window_stats(bills, w_start, w_end)
        q_tier, q_route = qualified_tier(window, th)
        rp_vf = parse_valid_from(cust.get('rp_valid_from'))
        standing = {
            # The bills the policy counts: the membership year ('period') or,
            # without one, the last 12 months ('rolling').
            'spend_window': {
                'start': w_start.isoformat(), 'end': w_end.isoformat(), 'kind': w_kind,
                'cumulative': round(window['cumulative']),
                'largest_bill': round(window['largest_bill']['amount']) if window['largest_bill'] else 0,
                'qualifies_for': q_tier, 'route': q_route,
            },
            'valid_from': vf.isoformat() if vf else None,
            'rp_valid_from': rp_vf.isoformat() if rp_vf else cust.get('rp_valid_from'),
            'valid_from_source': cust['valid_from_source'],
            'review_date': add_one_year(vf).isoformat() if vf and cust['tier'] in VIP_TIERS else None,
            'thresholds_vnd': {t: {k: round(v) for k, v in d.items()} for t, d in th.items()},
            'review_notice_days': int(settings['review_notice_days']),
            'findings': [{k: v for k, v in f.items() if k not in ('customer_sid', 'fingerprint')}
                         for f in self._findings(customer_sid, cust, bills, settings, today, active_ex,
                                                 self.repo.declined_upgrades(customer_sid, today))],
        }
        history = self.get_history(customer_sid, include_superseded=True)['history']
        for h in history:
            if h['date_unknown'] and h['superseded_by'] is None:
                standing['findings'].append(undated_finding(cust, {
                    **h, 'effective_date': date.fromisoformat(h['effective_date'])}, _BACKUP_DATE))
        return {
            'success': True,
            # As Retail Pro holds it; the policy's date is standing.valid_from.
            'customer': {**{k: v for k, v in cust.items() if k not in ('rp_valid_from', 'valid_from_source')},
                         'valid_from_raw': cust.get('rp_valid_from'),
                         'customer_sid': str(cust['customer_sid']), 'synced_at': _iso(cust['synced_at'])},
            'standing': standing,
            # From the membership year's start (or 12 months back, if earlier) to today.
            'bills_from': bills_from.isoformat(),
            'bills': [{**b, 'bill_date': b['bill_date'].isoformat(), 'amount': round(b['amount']),
                       'paid': round(b['paid']), 'returned': round(b['returned'])}
                      for b in sorted(bills, key=lambda b: b['bill_date'], reverse=True)
                      if b['bill_date'] >= bills_from],
            'history': history,
            'exceptions': [self._exception_out(e, today) for e in exceptions],
            'alerts': [self._alert_out(a) for a in self.repo.list_alerts(
                list(ALERT_STATUSES), customer_sid=customer_sid)],
        }

    def set_review_date(self, customer_sid: int, payload: Dict[str, Any], user: str,
                        today: Optional[date] = None) -> Dict[str, Any]:
        """
        Move a Gold/Diamond customer's review date to a later day (user,
        2026-12-25). It goes to the Send to IT pile first: IT must set Valid
        from = new review date - 1 year in Retail Pro. A customer has ONE item
        in that pile (user, 2026-12-25):
          * a move already waiting to be sent is updated to the new date;
          * an approved upgrade waiting to be sent keeps the upgrade and takes
            the new Valid from;
          * otherwise a REVIEW_MOVED item is queued, and the customer's unsent
            DOWNGRADE / RENEW / AT_RISK / UPGRADE alerts close for now (undo
            brings them back).
        Once the email is sent the tool holds the new Valid from and re-checks
        the customer, raising AT_RISK if the new review is near and spend short.
        """
        today = today or local_today()
        try:
            new_review = date.fromisoformat(str(payload.get('review_date')))
        except ValueError:
            return {'success': False, 'error': 'review_date must be YYYY-MM-DD'}
        if new_review <= today:
            return {'success': False, 'error': 'The new review date must be after today'}
        if new_review > today + timedelta(days=MAX_REVIEW_MOVE_DAYS):
            return {'success': False, 'error': 'The new review date is more than 3 years ahead'}
        raw = self.repo.get_customer(customer_sid)
        if not raw:
            return {'success': False, 'code': 'NOT_FOUND', 'error': 'Customer not found'}
        cust = apply_override(raw, self.repo.valid_from_overrides().get(customer_sid))
        vf = parse_valid_from(cust.get('valid_from_raw'))
        if cust.get('tier') not in VIP_TIERS or vf is None:
            return {'success': False, 'error': 'Only a Gold or Diamond customer with a Valid from has a review date'}
        previous = add_one_year(vf)
        if new_review == previous:
            return {'success': False, 'error': 'That is already the review date'}
        if self.repo.list_alerts(['waiting'], customer_sid=customer_sid):
            return {'success': False, 'error': 'A change for this customer was already emailed to IT. '
                                               'Wait for it to show in Retail Pro, then move the review date.'}
        new_vf = minus_one_year(new_review)
        evidence = {'review_date': new_review.isoformat(), 'previous_review_date': previous.isoformat(),
                    'valid_from': vf.isoformat(), 'new_valid_from': new_vf.isoformat()}
        note = _text(payload.get('note')) or None
        alert_id, updated = self.repo.move_review(customer_sid, cust['tier'], new_vf, evidence, note, user)
        if alert_id is None:
            return {'success': False, 'error': 'This customer is in an IT email being sent right now. '
                                               'Try again in a moment.'}
        return {'success': True, 'alert_id': alert_id, 'updated': updated, **evidence}

    def evaluate_one(self, customer_sid: int, today: Optional[date] = None) -> Dict[str, Any]:
        """The policy check for ONE customer, reconciling only that customer's alerts."""
        today = today or local_today()
        raw = self.repo.get_customer(customer_sid)
        if not raw:
            return {'findings': [], 'created': 0, 'resolved': 0, 'refreshed': 0}
        cust = apply_override(raw, self.repo.valid_from_overrides().get(customer_sid))
        settings = self.repo.get_settings()
        bills = self._bills_until(self.repo.fetch_bills(
            bills_since([cust], today), customer_sid).get(customer_sid, []), today)
        exception = strongest_exception(
            self.repo.list_exceptions(customer_sid=customer_sid, active_on=today), today)
        findings = self._findings(customer_sid, cust, bills, settings, today, exception,
                                  self.repo.declined_upgrades(customer_sid, today))
        for ev in self.repo.list_undated_events(customer_sid):
            f = undated_finding(cust, ev, _BACKUP_DATE)
            findings.append({**f, 'customer_sid': customer_sid, 'fingerprint': undated_key(ev)})
        applied = self.repo.apply_findings(findings, {customer_sid: cust}, today, customer_sid=customer_sid)
        return {'findings': [f['kind'] for f in findings], **applied}

    @staticmethod
    def _exception_out(e: Dict[str, Any], today: date) -> Dict[str, Any]:
        active = e['revoked_at'] is None and (e['valid_until'] is None or e['valid_until'] >= today)
        return {**e, 'customer_sid': str(e['customer_sid']), 'active': active,
                'valid_until': _iso(e['valid_until']), 'created_at': _iso(e['created_at']),
                'revoked_at': _iso(e['revoked_at'])}

    # ------------------------------------------------------------------
    # History (CRM card + corrections)
    # ------------------------------------------------------------------
    def get_year(self, year: Optional[int] = None, today: Optional[date] = None) -> Dict[str, Any]:
        """Each customer's tier at every month end of ``year``, plus monthly spend."""
        today = today or local_today()
        year = today.year if year is None else year
        if year < MIN_YEAR or year > today.year:
            return {'success': False, 'code': 'INVALID_YEAR',
                    'error': f'year must be between {MIN_YEAR} and {today.year}'}
        info = self.repo.tracking_info()
        if info['event_count'] == 0:
            return {'success': False, 'code': 'NOT_TRACKED',
                    'error': 'Membership tracking has not run yet. Run the membership sync first.'}
        customers = self.repo.list_customers()
        by_customer: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        for ev in self.repo.list_events(up_to=date(year, 12, 31)):
            by_customer[int(ev['customer_sid'])].append(ev)
        spend = self.repo.fetch_monthly_spend(year)
        view = build_year_view(year, today, customers, by_customer, spend, info['tracking_started'])
        return {
            'success': True, 'year': year, 'today': today.isoformat(),
            'tracking_started': _iso(info['tracking_started']),
            'last_sync': _iso(info['last_sync']),
            'months': view['months'], 'customers': view['customers'],
        }

    def get_history(self, customer_sid: int, include_superseded: bool = False) -> Dict[str, Any]:
        """Every recorded tier change for one customer, newest first."""
        events = self.repo.list_events(up_to=date(9999, 12, 31), customer_sid=customer_sid,
                                       include_superseded=include_superseded)
        history = [{
            'id':             ev['id'],
            'old_tier':       ev['old_tier'],
            'new_tier':       ev['new_tier'],
            'change':         _history_change(ev),
            'effective_date': _iso(ev['effective_date']),
            'detected_at':    _iso(ev['detected_at']),
            'source':         ev['source'],
            'estimated':      bool(ev['estimated']),
            'valid_from':     ev['valid_from_raw'],
            'note':           ev['note'],
            'created_by':     ev['created_by'],
            'superseded_by':  ev['superseded_by'],
            'date_unknown':   bool(ev.get('date_unknown')),
        } for ev in reversed(events)]
        return {'success': True, 'customer_sid': str(customer_sid), 'history': history}

    def add_correction(self, customer_sid: int, payload: Dict[str, Any], user: str,
                       today: Optional[date] = None) -> Dict[str, Any]:
        today = today or local_today()
        tier = normalize_tier(payload.get('new_tier'))
        if tier is not None and tier not in KNOWN_TIERS:
            return {'success': False, 'error': f'new_tier must be one of {", ".join(KNOWN_TIERS)} or empty'}
        try:
            eff = date.fromisoformat(str(payload.get('effective_date')))
        except ValueError:
            return {'success': False, 'error': 'effective_date must be YYYY-MM-DD'}
        if eff > today:
            return {'success': False, 'error': 'effective_date cannot be in the future'}
        note = _text(payload.get('note'))
        if not note:
            return {'success': False, 'error': 'A note explaining the correction is required'}
        if not self.repo.get_customer(customer_sid):
            return {'success': False, 'code': 'NOT_FOUND', 'error': 'Customer not found'}
        supersedes = payload.get('supersedes_id')
        try:
            out = self.repo.add_correction(customer_sid, tier, eff, note, user,
                                           int(supersedes) if supersedes is not None else None)
        except (TypeError, ValueError) as e:
            return {'success': False, 'error': str(e)}
        return {'success': True, **out}

    # ------------------------------------------------------------------
    # Exceptions
    # ------------------------------------------------------------------
    def add_exception(self, customer_sid: int, payload: Dict[str, Any], user: str,
                      today: Optional[date] = None) -> Dict[str, Any]:
        today = today or local_today()
        tier = normalize_tier(payload.get('tier'))
        if tier not in VIP_TIERS:
            return {'success': False, 'error': 'tier must be GOLD or DIAMOND'}
        granted_by = _text(payload.get('granted_by'))
        reason = _text(payload.get('reason'))
        if not granted_by or not reason:
            return {'success': False, 'error': 'granted_by and reason are required'}
        until = payload.get('valid_until')
        try:
            until = date.fromisoformat(until) if until else None
        except (TypeError, ValueError):
            return {'success': False, 'error': 'valid_until must be YYYY-MM-DD'}
        if until is not None and until < today:
            return {'success': False, 'error': 'valid_until is in the past'}
        if not self.repo.get_customer(customer_sid):
            return {'success': False, 'code': 'NOT_FOUND', 'error': 'Customer not found'}
        return {'success': True, 'id': self.repo.add_exception(customer_sid, tier, granted_by,
                                                               reason, until, user)}

    def revoke_exception(self, exception_id: int, user: str) -> Dict[str, Any]:
        if not self.repo.revoke_exception(exception_id, user):
            return {'success': False, 'code': 'NOT_FOUND', 'error': 'Exception not found or already revoked'}
        return {'success': True}

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def get_settings(self) -> Dict[str, Any]:
        s = self.repo.get_settings()
        return {'success': True, 'settings': {**{k: s[k] for k in SETTING_KEYS},
                                              'it_recipients': s['it_recipients'],
                                              'updated_at': _iso(s['updated_at']),
                                              'updated_by': s['updated_by']},
                'thresholds_vnd': {t: {k: round(v) for k, v in d.items()}
                                   for t, d in thresholds_vnd(s).items()}}

    def update_settings(self, payload: Dict[str, Any], user: str) -> Dict[str, Any]:
        values: Dict[str, Any] = {}
        for k in SETTING_KEYS:
            if k not in payload:
                return {'success': False, 'error': f'Missing field: {k}'}
            try:
                values[k] = _rate(payload[k]) if k == 'usd_vnd_rate' else _whole(payload[k])
                if k != 'usd_vnd_rate' and abs(values[k]) > _MAX_WHOLE:
                    raise ValueError('too large')
            except (TypeError, ValueError, OverflowError):
                return {'success': False, 'error': f'{k} must be a number'
                        + ('' if k == 'usd_vnd_rate' else ' with no decimals')}
            if values[k] <= 0 and k != 'review_notice_days':
                return {'success': False, 'error': f'{k} must be greater than 0'}
        if not 0 <= values['review_notice_days'] <= 180:
            return {'success': False, 'error': 'review_notice_days must be between 0 and 180'}
        if values['diamond_single_usd'] <= values['gold_single_usd'] or \
                values['diamond_annual_usd'] <= values['gold_annual_usd']:
            return {'success': False, 'error': 'Diamond thresholds must be above Gold thresholds'}
        if 'it_recipients' not in payload:      # a save without the field keeps the list
            values['it_recipients'] = self.repo.get_settings()['it_recipients']
            self.repo.update_settings(values, user)
            return self.get_settings()
        raw = payload.get('it_recipients') or []
        if isinstance(raw, str):
            raw = re.split(r'[,;\s]+', raw)
        if not isinstance(raw, list) or not all(isinstance(a, str) for a in raw):
            return {'success': False, 'error': 'it_recipients must be a list of email addresses'}
        recipients = list(dict.fromkeys(a.strip().lower() for a in raw if a and a.strip()))
        bad = [a for a in recipients if not _EMAIL_RE.match(a)]
        if bad:
            return {'success': False, 'error': f'Not an email address: {", ".join(bad)}'}
        if len(recipients) > MAX_IT_RECIPIENTS:
            return {'success': False, 'error': f'At most {MAX_IT_RECIPIENTS} IT recipients'}
        values['it_recipients'] = recipients
        self.repo.update_settings(values, user)
        return self.get_settings()

    # ------------------------------------------------------------------
    # Database initialisation (scripts/database/init_db.py)
    # ------------------------------------------------------------------
    def init_database(self) -> Dict[str, Any]:
        conn = None
        try:
            conn = get_postgres_connection()
            if not conn:
                return {'success': False, 'error': 'Failed to connect to database'}
            cur = conn.cursor()
            # crm 1.3.0 named these crm_membership_*; that release never
            # deployed, but local databases may hold them. Rename once.
            for old, new in (('crm_membership_customers', 'membership_customers'),
                             ('crm_membership_history', 'membership_history')):
                cur.execute(f"""
                    DO $$ BEGIN
                        IF to_regclass('{old}') IS NOT NULL AND to_regclass('{new}') IS NULL THEN
                            ALTER TABLE {old} RENAME TO {new};
                        END IF;
                    END $$;
                """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS membership_customers (
                    customer_sid    BIGINT PRIMARY KEY,
                    cust_code       TEXT,
                    name            TEXT,
                    phone           TEXT,
                    tier            TEXT,
                    valid_from_raw  TEXT,
                    active          BOOLEAN NOT NULL DEFAULT TRUE,
                    synced_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS membership_history (
                    id              BIGSERIAL PRIMARY KEY,
                    customer_sid    BIGINT NOT NULL,
                    old_tier        TEXT,
                    new_tier        TEXT,
                    effective_date  DATE NOT NULL,
                    detected_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    source          TEXT NOT NULL,
                    estimated       BOOLEAN NOT NULL DEFAULT FALSE,
                    valid_from_raw  TEXT,
                    note            TEXT
                )
            """)
            cur.execute("ALTER TABLE membership_history ADD COLUMN IF NOT EXISTS created_by TEXT")
            cur.execute("ALTER TABLE membership_history ADD COLUMN IF NOT EXISTS superseded_by BIGINT")
            # A change the backfill could not date: raises UNDATED_CHANGE until corrected.
            cur.execute("ALTER TABLE membership_history "
                        "ADD COLUMN IF NOT EXISTS date_unknown BOOLEAN NOT NULL DEFAULT FALSE")
            cur.execute("DROP INDEX IF EXISTS idx_crm_membership_history_cust")
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_membership_history_cust
                    ON membership_history (customer_sid, effective_date, id)
            """)
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS membership_settings (
                    id                  INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
                    usd_vnd_rate        NUMERIC(12,2) NOT NULL DEFAULT {DEFAULT_SETTINGS['usd_vnd_rate']},
                    gold_single_usd     INTEGER NOT NULL DEFAULT {DEFAULT_SETTINGS['gold_single_usd']},
                    gold_annual_usd     INTEGER NOT NULL DEFAULT {DEFAULT_SETTINGS['gold_annual_usd']},
                    diamond_single_usd  INTEGER NOT NULL DEFAULT {DEFAULT_SETTINGS['diamond_single_usd']},
                    diamond_annual_usd  INTEGER NOT NULL DEFAULT {DEFAULT_SETTINGS['diamond_annual_usd']},
                    review_notice_days  INTEGER NOT NULL DEFAULT {DEFAULT_SETTINGS['review_notice_days']},
                    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_by          TEXT
                )
            """)
            cur.execute("INSERT INTO membership_settings (id) VALUES (1) ON CONFLICT DO NOTHING")
            # Who the IT email goes to (comma-separated).
            cur.execute("ALTER TABLE membership_settings "
                        "ADD COLUMN IF NOT EXISTS it_recipients TEXT NOT NULL DEFAULT ''")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS membership_alerts (
                    id                 BIGSERIAL PRIMARY KEY,
                    customer_sid       BIGINT NOT NULL,
                    kind               TEXT NOT NULL,
                    current_tier       TEXT,
                    target_tier        TEXT,
                    approval_required  BOOLEAN NOT NULL DEFAULT FALSE,
                    evidence           JSONB,
                    fingerprint        TEXT NOT NULL,
                    status             TEXT NOT NULL DEFAULT 'open',
                    status_note        TEXT,
                    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_by         TEXT,
                    resolved_at        TIMESTAMPTZ,
                    resolution         TEXT,
                    UNIQUE (customer_sid, fingerprint)
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_membership_alerts_status
                    ON membership_alerts (status, kind)
            """)
            # Approve / reject, then one IT email (user, 2026-12-25).
            # decided_tier: the tier a rejection chose instead (1.3.0).
            for col in ('decided_by TEXT', 'decided_at TIMESTAMPTZ', 'new_valid_from DATE',
                        'it_email_id BIGINT', 'superseded_by_alert BIGINT', 'decided_tier TEXT'):
                cur.execute(f"ALTER TABLE membership_alerts ADD COLUMN IF NOT EXISTS {col}")
            cur.execute("ALTER TABLE membership_alerts DROP CONSTRAINT IF EXISTS membership_alerts_status_check")
            cur.execute("""
                ALTER TABLE membership_alerts ADD CONSTRAINT membership_alerts_status_check
                CHECK (status IN ('open', 'approved', 'rejected', 'waiting', 'dismissed', 'resolved'))
            """)
            # Renewals and missing Valid from need no decision. Alerts raised
            # before this workflow as 'open' join the queue (idempotent: only 'open' rows).
            cur.execute("""
                UPDATE membership_alerts SET status = 'approved', decided_by = 'system',
                       decided_at = NOW()
                WHERE status = 'open' AND kind IN ('RENEW', 'MISSING_VALID_FROM')
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS membership_it_emails (
                    id          BIGSERIAL PRIMARY KEY,
                    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    created_by  TEXT NOT NULL,
                    recipients  TEXT NOT NULL,
                    subject     TEXT NOT NULL,
                    status      TEXT NOT NULL CHECK (status IN ('sending', 'sent', 'failed')),
                    counts      JSONB,
                    items       JSONB,
                    result      TEXT,
                    error       TEXT,
                    sent_at     TIMESTAMPTZ
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS membership_valid_from_overrides (
                    id            BIGSERIAL PRIMARY KEY,
                    customer_sid  BIGINT NOT NULL,
                    valid_from    DATE NOT NULL,
                    previous_raw  TEXT,
                    alert_id      BIGINT,
                    created_by    TEXT NOT NULL,
                    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_membership_vf_overrides_cust
                    ON membership_valid_from_overrides (customer_sid, id)
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS membership_exceptions (
                    id            BIGSERIAL PRIMARY KEY,
                    customer_sid  BIGINT NOT NULL,
                    tier          TEXT NOT NULL CHECK (tier IN ('GOLD', 'DIAMOND')),
                    granted_by    TEXT NOT NULL,
                    reason        TEXT NOT NULL,
                    valid_until   DATE,
                    created_by    TEXT NOT NULL,
                    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    revoked_at    TIMESTAMPTZ,
                    revoked_by    TEXT
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS membership_runs (
                    id            BIGSERIAL PRIMARY KEY,
                    kind          TEXT NOT NULL,
                    triggered_by  TEXT NOT NULL,
                    started_at    TIMESTAMPTZ NOT NULL,
                    finished_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    summary       JSONB,
                    error         TEXT
                )
            """)
            # membership 1.1.0: each customer's spend in the window the policy
            # counts (the membership year, or the last 12 months without one),
            # rewritten by every policy check so the Customers tab can sort on it.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS membership_spend (
                    customer_sid  BIGINT PRIMARY KEY,
                    spend         NUMERIC(16,2) NOT NULL,
                    largest_bill  NUMERIC(16,2) NOT NULL,
                    bills         INTEGER NOT NULL,
                    spend_from    DATE NOT NULL,
                    spend_to      DATE NOT NULL,
                    spend_kind    TEXT NOT NULL,
                    as_of         DATE NOT NULL
                )
            """)
            conn.commit()
            cur.close()
            return {'success': True}
        except Exception as e:
            if conn:
                conn.rollback()
            return {'success': False, 'error': str(e)}
        finally:
            if conn:
                conn.close()
