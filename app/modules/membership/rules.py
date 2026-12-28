"""
Membership policy checks — pure logic, no database access.

The policy (user, 2026-12-25; document "Mô tả việc nâng hạng khách"):

    GOLD    — one bill >= 5,000 USD, or 1-year cumulative spend >= 10,000 USD
    DIAMOND — one bill >= 10,000 USD, or 1-year cumulative spend >= 20,000 USD
    Keeping a tier requires the same conditions.
    Exceptions may be granted by the CEO or a manager.

The tool NEVER changes a tier. It evaluates every customer against the policy
and raises a finding: "this customer's tier should be updated in Retail Pro".

The workflow (user, 2026-12-25): a user approves or rejects each UPGRADE and
DOWNGRADE. RENEW and MISSING_VALID_FROM are approved automatically. One button
then sends IT a single email listing everything to change in POS. A rejected
upgrade or downgrade keeps the tier, and its Valid from moves on 12 months: the
tool records the new date itself (it cannot write to Retail Pro) and lists it
in the email so IT enters it too. The daily sync then sees IT's changes and the
alerts resolve themselves.

Spend window (user, 2026-12-25): for a Gold/Diamond customer, the MEMBERSHIP
YEAR, from Valid from to the review date (Valid from + 1 year), not a fixed
"last 12 months". Valid from is Retail Pro's, rolled forward to its latest
anniversary before VALID_FROM_BASELINE (2026-12-01), unless the tool holds a
newer one. Customers without a membership year use the last 12 months.

Findings
--------
UPGRADE            spend in the window qualifies for a higher tier.
                   ``approval_required`` when only the CUMULATIVE route
                   qualifies: the policy has Chị Trang approve those (a single
                   qualifying bill is upgraded on the shop's report).
RENEW              the membership year (12 months from Valid from) is over and
                   the spend inside it qualifies: keep the tier, update
                   Valid from in Retail Pro.
DOWNGRADE          the membership year is over and the spend inside it does NOT
                   qualify for the tier held: move to the tier they do qualify
                   for (MEMBER if none). Suppressed by an active exception.
AT_RISK            the membership year ends within ``review_notice_days`` (default
                   90 — three months, user 2026-12-25) and the spend since Valid
                   from does not yet qualify. Informational; suppressed by an
                   active exception.
MISSING_VALID_FROM a GOLD/DIAMOND customer without a parseable Valid from — the
                   review date cannot be known. A process slip in POS.
VALID_FROM_UPDATE  the tool rolled Retail Pro's stale Valid from forward (see
                   VALID_FROM_BASELINE) and Retail Pro still shows the old date:
                   IT sets it to the tool's date (user, 2026-12-27). Approved
                   automatically. Not raised beside an UPGRADE, RENEW or
                   DOWNGRADE, which give IT a new Valid from of their own.
UNDATED_CHANGE     not a policy check: a tier change the backfill could not date
                   (changed between the 2023 backup and the snapshot, no usable
                   Valid from). Left as an alert for someone to set the date with
                   a correction (user, 2026-12-25); resolves once corrected.

Either route qualifies — one bill OR the window's total — and the check runs
every day, so a customer is flagged the day after whichever condition is met.
Which route qualified is kept in the evidence (``route``).

Amounts are VND as paid (VAT included), each bill net of items later returned
from it. Thresholds are kept in USD and converted at the configured rate.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional

from .tracking import TIER_RANK, parse_valid_from

VIP_TIERS = ('GOLD', 'DIAMOND')
YEAR_DAYS = 365

# Most Retail Pro Valid from dates were set once, long ago, and never updated,
# so counting a year from them would flag nearly everyone for review. The tool
# rolls such a date forward in whole years to the latest anniversary BEFORE
# this day (user, 2026-12-25; first 1 Jun 2026, moved to 1 Dec 2026 the same
# day): 07/07/2024 -> 07/07/2026 (review 07/07/2027); 01/05/2024 -> 01/05/2026
# (review 01/05/2027); 15/12/2024 -> 15/12/2025 (review 15/12/2026, overdue).
# A date on or after this day is kept as is.
VALID_FROM_BASELINE = date(2026, 12, 1)

# The IT workflow (user, 2026-12-25). A user approves or rejects these:
DECISION_KINDS = ('UPGRADE', 'DOWNGRADE')
# These need no decision. They are approved on creation and go out in the next
# IT email: RENEW (keep the tier, move Valid from on), MISSING_VALID_FROM (IT
# enters the date) and VALID_FROM_UPDATE (IT enters the date the tool rolled to).
AUTO_APPROVED_KINDS = ('RENEW', 'MISSING_VALID_FROM', 'VALID_FROM_UPDATE')
# The tool rolled the date; IT is asked to enter it (user, 2026-12-27: "raise
# ... a to sent to IT to update the retailpro valid from date").
VALID_FROM_UPDATE = 'VALID_FROM_UPDATE'
# Findings that already give IT a new Valid from: no separate update beside them.
_SETS_VALID_FROM = ('UPGRADE', 'RENEW', 'DOWNGRADE')
# Everything else (AT_RISK, UNDATED_CHANGE) is a notice for the user only.

# Rejecting an upgrade or downgrade picks what happens instead (user,
# 2026-12-28, replacing the typed reason): renew the current tier, or move to
# any other tier the user chooses, above or below, not the one suggested
# ("its posible to have a different upgrade option to a different tier from
# the suggestion" ... "same with downgrade").
CHOICE_TIERS = ('MEMBER', 'GOLD', 'DIAMOND')


def reject_tiers(kind: str, current_tier: Optional[str],
                 target_tier: Optional[str] = None) -> List[str]:
    """The tiers a rejection of this UPGRADE / DOWNGRADE may move to instead of
    renewing: any tier but the current and the suggested one."""
    if kind not in ('UPGRADE', 'DOWNGRADE'):
        return []
    return [t for t in CHOICE_TIERS if t not in (current_tier, target_tier)]

# Not a policy finding: a user moved the customer's review date. It goes in the
# next IT email (IT sets Valid from = new review date - 1 year) and only takes
# effect once sent. Saving it closes the customer's open DOWNGRADE / RENEW /
# AT_RISK alerts for now; undoing it brings them back.
REVIEW_MOVED = 'REVIEW_MOVED'
# A moved review date replaces these, when not yet emailed, so a customer has
# one item in the Send to IT pile and none left in the alert list (user,
# 2026-12-25). An APPROVED upgrade is not replaced: the move updates its
# Valid from instead (service.set_review_date).
REVIEW_SUPERSEDES = ('DOWNGRADE', 'RENEW', 'AT_RISK', 'UPGRADE', 'VALID_FROM_UPDATE')

DEFAULT_SETTINGS: Dict[str, Any] = {
    'usd_vnd_rate': 26080,          # Vietcombank USD sell rate, 2026-12-25
    'gold_single_usd': 5000,
    'gold_annual_usd': 10000,
    'diamond_single_usd': 10000,
    'diamond_annual_usd': 20000,
    'review_notice_days': 90,       # three months (user, 2026-12-25)
}


def thresholds_vnd(settings: Dict[str, Any]) -> Dict[str, Dict[str, float]]:
    rate = float(settings['usd_vnd_rate'])
    return {
        'DIAMOND': {'single': settings['diamond_single_usd'] * rate,
                    'annual': settings['diamond_annual_usd'] * rate},
        'GOLD':    {'single': settings['gold_single_usd'] * rate,
                    'annual': settings['gold_annual_usd'] * rate},
    }


def add_one_year(d: date) -> date:
    try:
        return d.replace(year=d.year + 1)
    except ValueError:          # 29 February
        return d.replace(year=d.year + 1, day=28)


def minus_one_year(d: date) -> date:
    """The Valid from that puts the review on ``d``."""
    try:
        return d.replace(year=d.year - 1)
    except ValueError:          # 29 February
        return d.replace(year=d.year - 1, day=28)


def latest_anniversary(valid_from: date, today: date) -> date:
    """
    The last anniversary of ``valid_from`` on or before ``today`` (``valid_from``
    itself while its first year is still running).

    This is the Valid from a renewal, or a rejected upgrade or downgrade, moves
    to: "12 months from the previous date" (user, 2026-12-25), repeated while a
    review is more than a year overdue. Without the repeat, a review missed in
    2025 would move to a date whose own review has also passed, and the same
    downgrade would be raised again the next morning.
    """
    current = valid_from
    while True:
        nxt = add_one_year(current)
        if nxt > today:
            return current
        current = nxt


def roll_valid_from(vf: date, baseline: date = VALID_FROM_BASELINE) -> date:
    """Retail Pro's Valid from rolled forward to its latest anniversary before ``baseline``."""
    if vf >= baseline:
        return vf
    return latest_anniversary(vf, baseline - timedelta(days=1))


def spend_window(tier: Optional[str], valid_from: Optional[date], today: date) -> tuple:
    """
    (start, end, kind): the bills the policy counts (user, 2026-12-25).

    A Gold/Diamond customer with a Valid from: the MEMBERSHIP YEAR, from Valid
    from to the day before the review date (Valid from + 1 year), or to today
    while that year is still running ('period'). Bills after the review date
    belong to the next year, which starts once Valid from is renewed.
    Anyone else (no tier yet, Member, no Valid from): the last 12 months ('rolling').
    """
    if tier in VIP_TIERS and valid_from is not None and valid_from <= today:
        return valid_from, min(today, add_one_year(valid_from) - timedelta(days=1)), 'period'
    return today - timedelta(days=YEAR_DAYS - 1), today, 'rolling'


def window_stats(bills: Iterable[Dict[str, Any]], start: date, end: date) -> Dict[str, Any]:
    """Largest single bill and cumulative spend for bills dated in [start, end]."""
    inside = [b for b in bills if start <= b['bill_date'] <= end]
    best = max(inside, key=lambda b: b['amount'], default=None)
    return {
        'start':        start,
        'end':          end,
        'cumulative':   sum(b['amount'] for b in inside),
        'bill_count':   len(inside),
        'largest_bill': best,
    }


def qualified_tier(stats: Dict[str, Any], th: Dict[str, Dict[str, float]]) -> tuple:
    """(tier or None, route) — route is 'single', 'cumulative' or 'both'."""
    largest = stats['largest_bill']['amount'] if stats['largest_bill'] else 0
    for tier in ('DIAMOND', 'GOLD'):
        single = largest >= th[tier]['single']
        annual = stats['cumulative'] >= th[tier]['annual']
        if single or annual:
            return tier, ('both' if single and annual else 'single' if single else 'cumulative')
    return None, None


def _rank(tier: Optional[str]) -> int:
    return TIER_RANK.get(tier, 0)


def _evidence(stats: Dict[str, Any], th: Dict[str, Dict[str, float]],
              tier_for_gap: Optional[str] = None) -> Dict[str, Any]:
    bill = stats['largest_bill']
    ev = {
        'window_start':  stats['start'].isoformat(),
        'window_end':    stats['end'].isoformat(),
        'cumulative':    round(stats['cumulative']),
        'bill_count':    stats['bill_count'],
        'largest_bill':  None if not bill else {
            'doc_no': bill.get('doc_no'), 'date': bill['bill_date'].isoformat(),
            'store': bill.get('store_code'), 'amount': round(bill['amount']),
        },
    }
    if tier_for_gap:
        need = th[tier_for_gap]
        ev['to_keep'] = {
            'tier': tier_for_gap,
            'single_needed': round(need['single']),
            'cumulative_needed': round(need['annual']),
            'cumulative_shortfall': round(max(0.0, need['annual'] - stats['cumulative'])),
        }
    return ev


def _progress_to(tier: str, cumulative: float, largest: float,
                 th: Dict[str, Dict[str, float]]) -> Dict[str, Any]:
    need = th[tier]
    single = largest / need['single'] * 100 if need['single'] else 0.0
    total = cumulative / need['annual'] * 100 if need['annual'] else 0.0
    # Either condition qualifies, so progress is the better of the two. Floored,
    # so 100 means the tier is really reached.
    return {'tier': tier, 'pct': int(max(single, total)),
            'single_pct': int(single), 'cumulative_pct': int(total)}


def tier_progress(evidence: Optional[Dict[str, Any]], tier: Optional[str],
                  th: Dict[str, Dict[str, float]], upgrade_to: Optional[str] = None) -> Dict[str, Any]:
    """
    How far the spend in an alert's evidence goes toward (user, 2026-12-25):
      renew    keeping the tier held (Gold/Diamond only);
      upgrade  ``upgrade_to`` (an UPGRADE alert's target, which can skip Gold),
               else the next tier up (none above Diamond).
    Each is None when it does not apply, or when the alert carries no spend
    (Date unknown, a moved review date).
    """
    ev = evidence or {}
    if 'cumulative' not in ev:
        return {'renew': None, 'upgrade': None}
    cumulative = float(ev.get('cumulative') or 0)
    largest = float((ev.get('largest_bill') or {}).get('amount') or 0)
    up = upgrade_to if upgrade_to in VIP_TIERS else {None: 'GOLD', 'MEMBER': 'GOLD', 'GOLD': 'DIAMOND'}.get(tier)
    return {
        'renew': _progress_to(tier, cumulative, largest, th) if tier in VIP_TIERS else None,
        'upgrade': _progress_to(up, cumulative, largest, th) if up else None,
    }


def strongest_exception(exceptions: Iterable[Dict[str, Any]], today: date) -> Optional[Dict[str, Any]]:
    """The active exception with the highest tier: a newer Gold exception must
    not hide an older Diamond one that is still valid."""
    active = [e for e in exceptions if exception_covers(e, e.get('tier'), today)]
    return max(active, key=lambda e: _rank(e.get('tier')), default=None)


def exception_covers(exception: Optional[Dict[str, Any]], tier: Optional[str], today: date) -> bool:
    """An active exception at or above ``tier`` lets the customer hold it without qualifying."""
    if not exception or exception.get('revoked_at'):
        return False
    until = exception.get('valid_until')
    if until is not None and until < today:
        return False
    return _rank(exception.get('tier')) >= _rank(tier)


def evaluate_customer(customer: Dict[str, Any],
                      bills: List[Dict[str, Any]],
                      settings: Dict[str, Any],
                      today: date,
                      exception: Optional[Dict[str, Any]] = None,
                      skip_upgrade: bool = False) -> List[Dict[str, Any]]:
    """
    Policy findings for one customer.

    Args:
        customer: {customer_sid, tier (normalised), valid_from_raw}. valid_from_raw
            is the date the policy uses: rolled forward, or the tool's own
            (``service.apply_override``, which also sets ``valid_from_source``
            and ``rp_valid_from``).
        bills: [{bill_date, amount, doc_no, store_code}] — amount net of returns.
        settings: thresholds + rate (see DEFAULT_SETTINGS).
        today: evaluation date.
        exception: the customer's strongest active exception, if any
            (``strongest_exception``).
        skip_upgrade: the upgrade this would raise was already rejected and
            closed (no Valid from to move); the review checks then run as if
            there were no upgrade, so the year still gets a RENEW/DOWNGRADE.

    Returns:
        [{kind, current_tier, target_tier, approval_required, evidence}]
    """
    tier = customer.get('tier')
    if tier not in (None, 'MEMBER', 'GOLD', 'DIAMOND'):
        return []           # STAFF and unknown values are outside the policy

    th = thresholds_vnd(settings)
    findings: List[Dict[str, Any]] = []
    valid_from = parse_valid_from(customer.get('valid_from_raw')) if tier in VIP_TIERS else None
    start, end, _ = spend_window(tier, valid_from, today)
    stats = window_stats(bills, start, end)
    q_tier, q_route = qualified_tier(stats, th)

    def finding(kind, target, gap_tier=None, approval=False, st=None, route=None):
        st = st or stats
        if route is None and kind == 'RENEW':
            route = q_route
        ev = _evidence(st, th, gap_tier)
        if route:
            ev['route'] = route     # stored with the alert: which condition was met
        return {'kind': kind, 'current_tier': tier, 'target_tier': target,
                'approval_required': approval, 'route': route, 'evidence': ev}

    # Upgrade: the spend window qualifies for a higher tier than the one held.
    # Once the review date has passed, bills after it belong to the next
    # membership year (review date -> today), so that running year counts too.
    up_stats, up_tier, up_route = stats, q_tier, q_route
    if valid_from is not None and today >= add_one_year(valid_from):
        nxt = window_stats(bills, add_one_year(valid_from), today)
        n_tier, n_route = qualified_tier(nxt, th)
        if _rank(n_tier) > _rank(up_tier):
            up_stats, up_tier, up_route = nxt, n_tier, n_route
    upgrading = up_tier is not None and _rank(up_tier) > _rank(tier) and not skip_upgrade
    if upgrading:
        findings.append(finding('UPGRADE', up_tier, approval=(up_route == 'cumulative'),
                                st=up_stats, route=up_route))

    if tier not in VIP_TIERS:
        return findings

    if valid_from is None:
        findings.append(finding('MISSING_VALID_FROM', None))
        return findings
    review_date = add_one_year(valid_from)
    covered = exception_covers(exception, tier, today)
    if upgrading:
        pass                # the upgrade supersedes a review of the current tier
    elif today >= review_date:
        # The membership year is over: judge it on the spend inside it.
        if _rank(q_tier) >= _rank(tier):
            findings.append(finding('RENEW', tier))
        elif not covered:
            findings.append(finding('DOWNGRADE', q_tier or 'MEMBER', gap_tier=tier))
    elif today >= review_date - timedelta(days=int(settings['review_notice_days'])) and not covered:
        if _rank(q_tier) < _rank(tier):
            findings.append(finding('AT_RISK', tier, gap_tier=tier))

    # Retail Pro still shows the stale date the tool rolled forward: ask IT to
    # enter the tool's (user, 2026-12-27), unless a finding above already
    # gives IT a new Valid from.
    if (customer.get('valid_from_source') == 'rolled'
            and not any(f['kind'] in _SETS_VALID_FROM for f in findings)):
        findings.append(finding(VALID_FROM_UPDATE, tier))

    for f in findings:
        f['evidence']['valid_from'] = valid_from.isoformat()
        f['evidence']['review_date'] = review_date.isoformat()
        if f['kind'] == VALID_FROM_UPDATE:
            f['evidence']['rp_valid_from'] = customer.get('rp_valid_from')
    return findings


def undated_finding(customer: Dict[str, Any], event: Dict[str, Any],
                    since: Optional[date] = None) -> Dict[str, Any]:
    """
    An alert for a tier change with no known date (``membership_history.date_unknown``).
    ``event`` is the history entry that records it; ``since`` the last date the
    old tier is known (the backup). Correcting that entry resolves the alert.
    """
    return {
        'kind': 'UNDATED_CHANGE', 'current_tier': customer.get('tier'),
        'target_tier': event['new_tier'], 'approval_required': False, 'route': None,
        'evidence': {
            'event_id': event['id'], 'old_tier': event['old_tier'], 'new_tier': event['new_tier'],
            'known_since': since.isoformat() if since else None,
            'seen_on': event['effective_date'].isoformat(),
        },
    }


def undated_key(event: Dict[str, Any]) -> str:
    """
    Identity of an UNDATED_CHANGE alert: the history entry it is about, and
    nothing else. Unlike ``fingerprint`` it leaves out the customer's tier and
    Valid from, so a later renewal or tier change does not close the alert as
    'date_set' (nobody set a date) or undo a dismissal (PR #95 review 3).
    """
    return f"UNDATED_CHANGE:{event['id']}"


def fingerprint(customer: Dict[str, Any], f: Dict[str, Any]) -> str:
    """
    Identity of a finding for de-duplication. An alert with the same fingerprint
    is the SAME alert: it is not raised again after being dismissed. Including
    the current tier and Valid from means any change IT makes in Retail Pro
    produces a new fingerprint, so a later condition is raised afresh.
    """
    return ':'.join([f['kind'], f['target_tier'] or '-', customer.get('tier') or '-',
                     vf_key(customer.get('valid_from_raw'))])


def vf_key(raw: Optional[str]) -> str:
    """
    Valid from as compared in fingerprints: the parsed date when it parses, so
    the tool's own ``2026-04-01`` and Retail Pro's ``01-Apr-26`` are the same
    date; else the raw text; '-' when blank.
    """
    vf = parse_valid_from(raw)
    return vf.isoformat() if vf else ((raw or '').strip() or '-')
