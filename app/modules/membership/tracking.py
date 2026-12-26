"""
Membership tier tracking — pure logic, no database access.

Retail Pro keeps a customer's membership tier in ``RPS.CUSTOMER.INFO1``
(MEMBER / GOLD / DIAMOND, plus STAFF) and OVERWRITES it on every change: there
is no tier history anywhere in Oracle (the loyalty tables are empty, invoices do
not carry the tier, the audit log is empty). This module turns periodic reads of
that field into an append-only change history, and rebuilds "the tier each
customer held at the end of each month" from that history.

Model
-----
* A **change event** records ``old_tier -> new_tier`` for one customer, with the
  ``effective_date`` it applies from. ``new_tier = None`` means the customer has
  no tier (shown as "Non-member").
* The tier at a date D is the ``new_tier`` of the customer's latest event with
  ``effective_date <= D``. No event on or before D means **unknown**, never
  "Non-member": before tracking began we simply do not know.
* Events from the daily sync are exact to the day they were detected. Events
  written by a backfill (from an old backup) are flagged ``estimated``.
"""
from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

# Ordered tiers. STAFF sits outside the ladder: a move to or from it is a
# "change", never an upgrade or downgrade.
TIER_RANK: Dict[Optional[str], int] = {None: 0, 'MEMBER': 1, 'GOLD': 2, 'DIAMOND': 3}
VIP_TIERS = ('GOLD', 'DIAMOND')
COUNT_KEYS = ('DIAMOND', 'GOLD', 'MEMBER', 'STAFF', 'OTHER', 'NONE')

_VALID_FROM_FORMATS = ('%d-%b-%y', '%d-%b-%Y', '%d/%m/%Y', '%d/%m/%y', '%Y-%m-%d')


def normalize_tier(raw: Optional[str]) -> Optional[str]:
    """Upper-case and trim a raw INFO1 value; blank means no tier (None)."""
    if raw is None:
        return None
    value = re.sub(r'\s+', ' ', str(raw)).strip().upper()
    return value or None


def parse_valid_from(raw: Optional[str]) -> Optional[date]:
    """Parse the free-text "Valid from" UDF (e.g. ``01-Apr-24``). None if unparseable."""
    if not raw:
        return None
    text = str(raw).strip()
    for fmt in _VALID_FROM_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def classify_change(old_tier: Optional[str], new_tier: Optional[str]) -> Optional[str]:
    """'upgrade' / 'downgrade' / 'change' (involves an off-ladder tier) / None (no change)."""
    if old_tier == new_tier:
        return None
    if old_tier in TIER_RANK and new_tier in TIER_RANK:
        return 'upgrade' if TIER_RANK[new_tier] > TIER_RANK[old_tier] else 'downgrade'
    return 'change'


def diff_tiers(current: Iterable[Dict[str, Any]],
               latest_known: Dict[int, Optional[str]],
               effective_date: date,
               source: str = 'sync') -> List[Dict[str, Any]]:
    """
    Compare the tiers read from Oracle now with the latest recorded tier per customer.

    Args:
        current: rows with ``customer_sid``, ``tier`` (normalised) and ``valid_from_raw``.
        latest_known: {customer_sid: latest recorded new_tier}. A customer absent
            from it has never been recorded.
        effective_date: the date the detected changes apply from (the sync date).
        source: label stored on each event.

    Returns:
        One event per customer whose tier differs from the record. A customer who
        was never recorded and has no tier produces nothing (non-members are not
        logged until they have held a tier).
    """
    events: List[Dict[str, Any]] = []
    for row in current:
        sid = row['customer_sid']
        tier = row['tier']
        known = sid in latest_known
        old = latest_known.get(sid)
        if known and old == tier:
            continue
        if not known and tier is None:
            continue
        events.append({
            'customer_sid':   sid,
            'old_tier':       old,
            'new_tier':       tier,
            'effective_date': effective_date,
            'source':         source if known else 'initial',
            'estimated':      False,
            'valid_from_raw': row.get('valid_from_raw'),
        })
    return events


def month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def tier_as_of(events: List[Dict[str, Any]], as_of: date) -> tuple:
    """
    (tier, known, estimated) for one customer's events (sorted by effective_date, id).

    ``known`` is False when no event is on or before ``as_of``.
    """
    found = None
    for ev in events:
        if ev['effective_date'] <= as_of:
            found = ev
        else:
            break
    if found is None:
        return None, False, False
    return found['new_tier'], True, bool(found.get('estimated'))


def build_year_view(year: int,
                    today: date,
                    customers: Dict[int, Dict[str, Any]],
                    events_by_customer: Dict[int, List[Dict[str, Any]]],
                    spend: Dict[int, Dict[int, Dict[str, int]]],
                    tracking_started: Optional[date]) -> Dict[str, Any]:
    """
    Rebuild each customer's tier at every month end of ``year``.

    Args:
        year: calendar year to show.
        today: the current date; the running month is evaluated as of today and
            later months are 'future'.
        customers: {sid: {cust_code, name, phone, tier, valid_from_raw, active}} —
            the latest Oracle read, used for identity and the current tier.
        events_by_customer: {sid: [events sorted by effective_date, id]}.
        spend: {sid: {month: {'revenue': int, 'invoices': int}}} for ``year``.
        tracking_started: first exact (non-estimated) event date, or None.

    Returns:
        {months: [...12 month summaries...], customers: [...rows...]}. A customer
        is listed when they held a tier in at least one known month of the year.
    """
    months: List[Dict[str, Any]] = []
    as_of_by_month: Dict[int, Optional[date]] = {}
    for m in range(1, 13):
        end = month_end(year, m)
        start = date(year, m, 1)
        if start > today:
            as_of_by_month[m] = None
            status = 'future'
        else:
            as_of = min(end, today)
            as_of_by_month[m] = as_of
            if tracking_started is not None and as_of >= tracking_started:
                status = 'tracked'
            else:
                status = 'untracked'  # may still hold estimated data; refined below
        months.append({
            'month': m,
            'as_of': as_of_by_month[m].isoformat() if as_of_by_month[m] else None,
            'status': status,
            'counts': {k: 0 for k in COUNT_KEYS},
            'upgrades': 0,
            'downgrades': 0,
            'changes': 0,
            'known_customers': 0,
        })

    rows: List[Dict[str, Any]] = []
    sids = set(events_by_customer) | {s for s, c in customers.items() if c.get('tier')}
    for sid in sids:
        evs = events_by_customer.get(sid, [])
        tiers: List[Optional[str]] = []
        known_flags: List[bool] = []
        estimated_flags: List[bool] = []
        prev_tier, prev_known = None, False
        if evs:
            prev_tier, prev_known, _ = tier_as_of(evs, date(year, 1, 1) - timedelta(days=1))
        # The tier at the end of last year, when known: January's change is
        # measured against it, so its "from" tier is this.
        prev_year_tier = prev_tier if prev_known else None
        changes: List[Optional[str]] = []
        for m in range(1, 13):
            as_of = as_of_by_month[m]
            if as_of is None or not evs:
                tiers.append(None)
                known_flags.append(False)
                estimated_flags.append(False)
                changes.append(None)
                continue
            tier, known, estimated = tier_as_of(evs, as_of)
            tiers.append(tier)
            known_flags.append(known)
            estimated_flags.append(estimated and known)
            change = classify_change(prev_tier, tier) if (known and prev_known) else None
            changes.append(change)
            prev_tier, prev_known = tier, known
        if not any(k and t is not None for k, t in zip(known_flags, tiers)):
            continue

        ident = customers.get(sid, {})
        cust_spend = spend.get(sid, {})
        rows.append({
            # String: Retail Pro SIDs (~6.9e17) exceed JS Number.MAX_SAFE_INTEGER.
            'customer_sid':  str(sid),
            'cust_code':     ident.get('cust_code'),
            'name':          ident.get('name') or '',
            'phone':         ident.get('phone'),
            'active':        ident.get('active', True),
            'current_tier':  ident.get('tier'),
            'valid_from':    ident.get('valid_from_raw'),
            'tiers':         tiers,
            'known':         known_flags,
            'estimated':     estimated_flags,
            'changes':       changes,
            'prev_year_tier': prev_year_tier,
            'revenue':       [int(cust_spend.get(m, {}).get('revenue', 0)) for m in range(1, 13)],
            'invoices':      [int(cust_spend.get(m, {}).get('invoices', 0)) for m in range(1, 13)],
        })

        for i, month in enumerate(months):
            if not known_flags[i]:
                continue
            month['known_customers'] += 1
            key = _count_key(tiers[i])
            month['counts'][key] += 1
            if estimated_flags[i] and month['status'] == 'untracked':
                month['status'] = 'estimated'
            if changes[i] == 'upgrade':
                month['upgrades'] += 1
            elif changes[i] == 'downgrade':
                month['downgrades'] += 1
            elif changes[i] == 'change':
                month['changes'] += 1

    rows.sort(key=lambda r: (-TIER_RANK.get(r['current_tier'], 0), r['name'].lower()))
    return {'months': months, 'customers': rows}


def _count_key(tier: Optional[str]) -> str:
    if tier is None:
        return 'NONE'
    if tier in ('DIAMOND', 'GOLD', 'MEMBER', 'STAFF'):
        return tier
    return 'OTHER'



# "One tier below" for the Valid-from rule (user, 2026-12-25): the ladder is
# MEMBER -> GOLD -> DIAMOND. Only the VIP tiers use it; a MEMBER's Valid from
# often marks a DOWNGRADE (46 were Gold/Diamond in the 2023 backup), so
# "a tier below" would be wrong for them.
TIER_BELOW: Dict[str, str] = {'DIAMOND': 'GOLD', 'GOLD': 'MEMBER'}


def build_backfill_events(baseline: Dict[int, Optional[str]],
                          baseline_date: date,
                          snapshot: List[Dict[str, Any]],
                          snapshot_date: date) -> Dict[str, Any]:
    """
    Reconstruct history from an old backup, the "Valid from" field and a later
    full snapshot.

    Args:
        baseline: {sid: tier} from the backup (normalised).
        baseline_date: the day the backup was taken.
        snapshot: rows {customer_sid, tier, valid_from_raw, created} — every
            customer as read on ``snapshot_date`` (``created`` is a date or None).
        snapshot_date: the day the snapshot was taken.

    Rules, in order of authority:
      1. **The backup is fact** for ``baseline_date``: one ``backup`` event per
         customer it shows with a tier.
      2. **"Valid from" is the date the current tier was applied.** A usable one
         lies inside (baseline_date, snapshot_date).
         * In the backup with the SAME tier: a renewal. No change — the backup
           wins over the tier-below rule (user, 2026-12-25).
         * In the backup with a different tier: the change backup -> current is
           dated by Valid from (``valid_from``). When the old tier left between
           the backup and Valid from is unknown, so the backup tier is kept
           until Valid from rather than inventing a step.
         * NOT in the backup, current tier GOLD/DIAMOND: the customer held the
           tier below (``TIER_BELOW``) from creation (or the backup date) until
           Valid from (``assumed``), then the current tier (``valid_from``).
      3. Not in the backup without a usable Valid from (or a MEMBER): the
         current tier from the creation date (``created``).
      4. One ``snapshot`` event per customer with a tier (or who lost one) —
         the first exact observation.
    A change with no usable date is never given one: the customer keeps the
    backup tier until the snapshot, whose event is flagged ``date_unknown``
    (an UNDATED_CHANGE alert until corrected), and is counted in ``undated``. Every event
    except the snapshot is estimated.

    Returns:
        {'events': [...], 'undated': n, 'assumed': n}
    """
    events: List[Dict[str, Any]] = []
    undated = 0
    assumed = 0

    def add(sid, old, new, when, source, vf_raw, note, estimated=True, date_unknown=False):
        events.append({'customer_sid': sid, 'old_tier': old, 'new_tier': new,
                       'effective_date': when, 'source': source,
                       'estimated': estimated, 'valid_from_raw': vf_raw, 'note': note,
                       'date_unknown': date_unknown})

    for sid, tier in baseline.items():
        if tier is not None:
            add(sid, None, tier, baseline_date, 'backup', None,
                f'Tier in the {baseline_date.isoformat()} customer backup')

    for row in snapshot:
        sid, tier = row['customer_sid'], row['tier']
        vf_raw = row.get('valid_from_raw')
        vf = parse_valid_from(vf_raw)
        if not (vf and baseline_date < vf < snapshot_date):
            vf = None
        created = row.get('created')
        if not (created and baseline_date < created < snapshot_date):
            created = None
        in_baseline = sid in baseline
        last = baseline.get(sid)
        undated_here = False

        if in_baseline:
            if tier != last:
                if vf:
                    add(sid, last, tier, vf, 'valid_from', vf_raw, 'Dated by the "Valid from" field')
                    last = tier
                else:
                    undated += 1
                    undated_here = True
        elif tier is not None:
            below = TIER_BELOW.get(tier)
            if vf and below:
                start = created or baseline_date
                if start < vf:
                    add(sid, None, below, start, 'assumed', vf_raw,
                        f'Assumed {below} (one tier below) before "Valid from" {vf_raw}')
                    add(sid, below, tier, vf, 'valid_from', vf_raw, 'Dated by the "Valid from" field')
                    assumed += 1
                else:
                    add(sid, None, tier, start, 'created', vf_raw, 'Dated by the customer creation date')
                last = tier
            elif created:
                add(sid, None, tier, created, 'created', vf_raw, 'Dated by the customer creation date')
                last = tier

        if tier is not None or last is not None:
            if undated_here:
                # The change happened somewhere between the backup and the
                # snapshot. It is recorded where it was SEEN, flagged so the
                # daily check raises an UNDATED_CHANGE alert until someone
                # corrects this entry with the real date.
                add(sid, last, tier, snapshot_date, 'snapshot', vf_raw,
                    f'Changed since the {baseline_date.isoformat()} backup on an unknown date; '
                    f'seen in the snapshot taken {snapshot_date.isoformat()}',
                    estimated=False, date_unknown=True)
            else:
                add(sid, last, tier, snapshot_date, 'snapshot', vf_raw,
                    f'Full snapshot taken {snapshot_date.isoformat()}', estimated=False)
    return {'events': events, 'undated': undated, 'assumed': assumed}
