"""
Membership backfill — ONE-TIME seed of membership_history (membership 1.0.0).

Retail Pro keeps no tier history, so the past can only be reconstructed from:
  1. the 2023-12-06 customer backup REPORTUSER.CUSTOMER_BKDEC062023 (INFO1 then);
  2. the "Valid from" field (UDF1_STRING): the date the current tier was applied.
     It dates changes since the backup, and for Gold/Diamond customers NOT in the
     backup the tier below (Diamond<-Gold<-Member) is assumed before it. The
     backup wins where both speak (same tier then and now = a renewal);
  3. a full CSV snapshot of RPS.CUSTOMER taken before tracking began
     (membership_snapshot_<YYYY-MM-DDTHHMM>.csv in the workspace root).

Everything before the snapshot is marked `estimated`; the snapshot itself is
the first exact observation. Changes with no usable date are not invented.

Refuses to write if membership_history already holds any row — run it
BEFORE the first sync. Dry-run by default.

Usage:
    FLASK_ENV=remote PYTHONPATH=. .venv/bin/python scripts/jobs/membership_backfill.py \
        --snapshot ../membership_snapshot_2026-12-25T1336.csv            # dry run
    ... --apply                                                          # write
"""
import argparse
import csv
import os
import re
import sys
from collections import Counter
from datetime import date, datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from dotenv import load_dotenv  # noqa: E402

env = os.getenv('FLASK_ENV', 'production')
if os.path.exists(f'.env.{env}'):
    load_dotenv(f'.env.{env}')
else:
    load_dotenv()

from app.modules.membership.tracking import build_backfill_events, normalize_tier  # noqa: E402
from app.modules.membership.repository import HistoryNotEmpty, MembershipRepository  # noqa: E402

BACKUP_TABLE = 'REPORTUSER.CUSTOMER_BKDEC062023'
BACKUP_DATE = date(2023, 12, 6)


def _parse_dt(value):
    if not value:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.strptime(value[:19], fmt).date()
        except ValueError:
            continue
    return None


def read_snapshot(path):
    m = re.search(r'(\d{4}-\d{2}-\d{2})T\d{4}', os.path.basename(path))
    if not m:
        raise SystemExit(f'Cannot read the snapshot date from the file name: {path}')
    snap_date = date.fromisoformat(m.group(1))
    rows = []
    with open(path, newline='') as f:
        for r in csv.DictReader(f):
            name = (r.get('name') or '').strip().upper()
            if name in ('SYSADMIN', 'TOURIST', 'TOURIST.'):
                continue
            rows.append({
                'customer_sid':   int(r['sid']),
                'tier':           normalize_tier(r.get('info1')),
                'valid_from_raw': (r.get('valid_from') or '').strip() or None,
                'created':        _parse_dt(r.get('created_datetime')),
            })
    return snap_date, rows


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[1])
    ap.add_argument('--snapshot', required=True, help='membership_snapshot_*.csv')
    ap.add_argument('--apply', action='store_true', help='write to membership_history')
    args = ap.parse_args()

    repo = MembershipRepository()
    snap_date, snapshot = read_snapshot(args.snapshot)
    baseline = repo.fetch_backup_tiers(BACKUP_TABLE)
    result = build_backfill_events(baseline, BACKUP_DATE, snapshot, snap_date)
    events = result['events']

    by_source = Counter(e['source'] for e in events)
    print(f'Backup {BACKUP_TABLE} ({BACKUP_DATE}): {sum(1 for t in baseline.values() if t)} with a tier')
    print(f'Snapshot {snap_date}: {len(snapshot):,} customers, '
          f'{sum(1 for r in snapshot if r["tier"]):,} with a tier')
    print(f'Events: {len(events):,} — ' + ', '.join(f'{k} {v:,}' for k, v in sorted(by_source.items())))
    years = Counter(e['effective_date'].year for e in events if e['source'] == 'valid_from')
    print(f'  dated changes by year: {dict(sorted(years.items()))}')
    print(f'  customers given the tier below before "Valid from" (not in the backup): {result["assumed"]:,}')
    print(f'  changes with no usable date (kept on the backup tier until {snap_date}): {result["undated"]:,}')

    if not args.apply:
        print('\nDry run — nothing written. Re-run with --apply to write.')
        return
    existing = repo.count_events()
    if existing:
        raise SystemExit(f'membership_history already holds {existing:,} rows — refusing to backfill.')
    try:
        n = repo.insert_backfill_events(events)     # checks again, under the lock
    except HistoryNotEmpty as e:
        raise SystemExit(str(e))
    print(f'\nWritten: {n:,} events.')


if __name__ == '__main__':
    main()
