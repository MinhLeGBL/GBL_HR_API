"""
Membership — data access.

Oracle (read-only): current tiers, phones, bills, monthly spend.
PostgreSQL (owned by this module):
  membership_customers   latest Oracle read, one row per customer, replaced each sync
  membership_history     APPEND-ONLY tier change events. A correction is a NEW row;
                         the row it replaces gets `superseded_by` set and is kept
  membership_settings    the policy thresholds (one row)
  membership_alerts      policy findings: decided by a user, then sent to IT
  membership_exceptions  tiers held by CEO/manager exception
  membership_runs        log of every sync / evaluation
  membership_it_emails   every IT email: who sent it, to whom, and what it listed
  membership_valid_from_overrides
                         the Valid from the TOOL holds after a renewal or a
                         rejected upgrade/downgrade, until Retail Pro catches up
"""
import json
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from app.core.database import get_oracle_connection, get_postgres_connection
from .queries import MembershipQueries
from .rules import (AUTO_APPROVED_KINDS, DECISION_KINDS, DEFAULT_SETTINGS, REVIEW_MOVED,
                    REVIEW_SUPERSEDES, VALID_FROM_UPDATE, vf_key)
from .tracking import diff_tiers, normalize_tier

# Serialises writers of the history (daily job, "Sync now", backfill,
# corrections): each reads the latest tier per customer and appends the
# difference, so two at once would append the same change twice.
_SYNC_LOCK_KEY = 74_201_225

_EVENT_COLUMNS = ('id', 'customer_sid', 'old_tier', 'new_tier', 'effective_date',
                  'detected_at', 'source', 'estimated', 'valid_from_raw', 'note',
                  'created_by', 'superseded_by', 'date_unknown')
_ALERT_COLUMNS = ('id', 'customer_sid', 'kind', 'current_tier', 'target_tier',
                  'approval_required', 'evidence', 'fingerprint', 'status',
                  'status_note', 'created_at', 'updated_at', 'updated_by',
                  'resolved_at', 'resolution', 'decided_by', 'decided_at',
                  'new_valid_from', 'it_email_id', 'decided_tier')
# Alerts a user has decided (or that were approved automatically) and that
# have not gone out in an IT email yet.
QUEUED_STATUSES = ('approved', 'rejected')
# A closed alert whose finding comes back is raised again only when the system
# closed it (the condition went away), never after a user's decision.
_REOPENABLE = ('no_longer_applies', 'tier_updated', 'date_set')
# A user's rejection lasts this long. A customer whose fingerprint never moves
# (a Member or untiered customer: no membership year, no Valid from to renew)
# would otherwise never be flagged for that tier again.
DECLINE_DAYS = 365
# Statuses the nightly check may still close: anything not yet final.
_LIVE_STATUSES = ('open', 'approved', 'rejected', 'waiting')
_IT_EMAIL_COLUMNS = ('id', 'created_at', 'created_by', 'recipients', 'subject', 'status',
                     'counts', 'items', 'result', 'error', 'sent_at')
_EXCEPTION_COLUMNS = ('id', 'customer_sid', 'tier', 'granted_by', 'reason',
                      'valid_until', 'created_by', 'created_at', 'revoked_at',
                      'revoked_by')
SETTING_KEYS = tuple(DEFAULT_SETTINGS)


def _rows(cur, columns=None) -> List[Dict[str, Any]]:
    cols = columns or [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]



def _expired(resolved_at: Optional[datetime], today: date) -> bool:
    """True when a rejection resolved at ``resolved_at`` is DECLINE_DAYS old."""
    if resolved_at is None:
        return False
    d = resolved_at.date() if isinstance(resolved_at, datetime) else resolved_at
    return d <= today - timedelta(days=DECLINE_DAYS)

class SyncLooksWrong(RuntimeError):
    """Retail Pro returned no customers, or far fewer than last time: the sync
    is refused rather than empty membership_customers (which would close every
    live alert in the next check)."""


class HistoryNotEmpty(RuntimeError):
    """The backfill found history already recorded, under the lock."""


# A sync must bring back at least this share of the customers held now.
SYNC_MIN_SHARE = 0.5


class MembershipRepository:

    # ==================================================================
    # Oracle reads
    # ==================================================================
    def _oracle(self, sql: str, params: Optional[Dict[str, Any]] = None) -> list:
        conn = get_oracle_connection()
        try:
            cur = conn.cursor()
            cur.execute(sql, params or {})
            rows = cur.fetchall()
            cur.close()
        finally:
            conn.close()
        return rows

    def fetch_current_tiers(self) -> List[Dict[str, Any]]:
        """Every customer's tier as Retail Pro holds it right now."""
        return [
            {
                'customer_sid':   int(r[0]),
                'cust_code':      str(r[1]) if r[1] is not None else None,
                'name':           (r[2] or '').strip(),
                'tier':           normalize_tier(r[3]),
                'valid_from_raw': (str(r[4]).strip() or None) if r[4] is not None else None,
                'active':         bool(r[5]) if r[5] is not None else True,
            }
            for r in self._oracle(MembershipQueries.CURRENT_TIERS)
        ]

    def fetch_customer_phones(self) -> Dict[int, str]:
        return {int(r[0]): r[1] for r in self._oracle(MembershipQueries.CUSTOMER_PHONE)}

    def fetch_monthly_spend(self, year: int) -> Dict[int, Dict[int, Dict[str, int]]]:
        """{customer_sid: {month: {'revenue', 'invoices'}}} for every customer who bought in ``year``."""
        out: Dict[int, Dict[int, Dict[str, int]]] = {}
        for sid, month, revenue, invoices in self._oracle(MembershipQueries.MONTHLY_SPEND, {
                'year_start': datetime(year, 1, 1), 'year_end': datetime(year + 1, 1, 1)}):
            out.setdefault(int(sid), {})[int(month)] = {
                'revenue': int(revenue or 0), 'invoices': int(invoices or 0)}
        return out

    def fetch_bills(self, since: date, customer_sid: Optional[int] = None) -> Dict[int, List[Dict[str, Any]]]:
        """
        {customer_sid: [{bill_date, amount, paid, returned, doc_no, store_code}]}.
        ``amount`` = paid (VAT included) minus what was later returned from that bill.
        """
        sql = MembershipQueries.CUSTOMER_BILLS
        params: Dict[str, Any] = {'since': datetime(since.year, since.month, since.day)}
        if customer_sid is not None:
            sql = f'SELECT * FROM ({sql}) WHERE customer_sid = :sid'
            params['sid'] = customer_sid
        out: Dict[int, List[Dict[str, Any]]] = {}
        for sid, doc_sid, doc_no, bill_date, store, paid, returned in self._oracle(sql, params):
            d = bill_date.date() if hasattr(bill_date, 'date') else bill_date
            out.setdefault(int(sid), []).append({
                'doc_sid': str(doc_sid), 'doc_no': doc_no, 'store_code': store,
                'bill_date': d, 'paid': float(paid or 0), 'returned': float(returned or 0),
                'amount': float(paid or 0) - float(returned or 0),
            })
        return out

    def fetch_backup_tiers(self, table: str) -> Dict[int, Optional[str]]:
        """{sid: tier} from an old CUSTOMER backup table (owner.table, allow-listed by the caller)."""
        return {int(sid): normalize_tier(tier)
                for sid, tier in self._oracle(f'SELECT SID, INFO1 FROM {table}') if sid is not None}

    # ==================================================================
    # Postgres — history
    # ==================================================================
    def record_sync(self, current: List[Dict[str, Any]], phones: Dict[int, str],
                    effective_date: date, source: str = 'sync') -> Dict[str, Any]:
        """
        In ONE transaction, under the advisory lock: append a change event for
        every customer whose tier differs from the latest recorded one, then
        replace the current-state table. Returns {'events', 'customers'}.
        """
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT pg_advisory_xact_lock(%s)', (_SYNC_LOCK_KEY,))
            cur.execute("""
                SELECT DISTINCT ON (customer_sid) customer_sid, new_tier
                FROM membership_history
                WHERE superseded_by IS NULL
                ORDER BY customer_sid, effective_date DESC, id DESC
            """)
            latest = {int(sid): tier for sid, tier in cur.fetchall()}
            cur.execute('SELECT COUNT(*) FROM membership_customers')
            held = cur.fetchone()[0]
            if held and len(current) < held * SYNC_MIN_SHARE:
                raise SyncLooksWrong(
                    f'Retail Pro returned {len(current):,} customers, but {held:,} are held: '
                    'the sync was refused and nothing was changed. Check the Oracle connection '
                    'and run Sync now again.')
            events = diff_tiers(current, latest, effective_date, source=source)
            if events:
                cur.executemany("""
                    INSERT INTO membership_history
                        (customer_sid, old_tier, new_tier, effective_date,
                         source, estimated, valid_from_raw)
                    VALUES (%(customer_sid)s, %(old_tier)s, %(new_tier)s,
                            %(effective_date)s, %(source)s, %(estimated)s,
                            %(valid_from_raw)s)
                """, events)
            cur.execute('DELETE FROM membership_customers')
            cur.executemany("""
                INSERT INTO membership_customers
                    (customer_sid, cust_code, name, phone, tier, valid_from_raw, active)
                VALUES (%(customer_sid)s, %(cust_code)s, %(name)s, %(phone)s,
                        %(tier)s, %(valid_from_raw)s, %(active)s)
            """, [{**row, 'phone': phones.get(row['customer_sid'])} for row in current])
            conn.commit()
            cur.close()
            return {'events': events, 'customers': len(current)}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def insert_backfill_events(self, events: List[Dict[str, Any]]) -> int:
        """Append reconstructed historical events (backfill script). Refuses
        (HistoryNotEmpty) if any history exists, checked under the lock, so two
        runs at once cannot both write."""
        if not events:
            return 0
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT pg_advisory_xact_lock(%s)', (_SYNC_LOCK_KEY,))
            cur.execute('SELECT COUNT(*) FROM membership_history')
            existing = cur.fetchone()[0]
            if existing:
                raise HistoryNotEmpty(
                    f'membership_history already holds {existing:,} rows — refusing to backfill.')
            cur.executemany("""
                INSERT INTO membership_history
                    (customer_sid, old_tier, new_tier, effective_date,
                     source, estimated, valid_from_raw, note, date_unknown)
                VALUES (%(customer_sid)s, %(old_tier)s, %(new_tier)s,
                        %(effective_date)s, %(source)s, %(estimated)s,
                        %(valid_from_raw)s, %(note)s, %(date_unknown)s)
            """, [{'date_unknown': False, **e} for e in events])
            n = cur.rowcount
            conn.commit()
            cur.close()
            return n
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def add_correction(self, customer_sid: int, new_tier: Optional[str], effective_date: date,
                       note: str, created_by: str, supersedes_id: Optional[int] = None) -> Dict[str, Any]:
        """
        Append a correction event. If ``supersedes_id`` is given, that event (which
        must belong to the same customer and not be superseded already) is marked
        superseded by the new one — its content is never changed.
        ``old_tier`` is the tier the customer held just before ``effective_date``.
        """
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT pg_advisory_xact_lock(%s)', (_SYNC_LOCK_KEY,))
            if supersedes_id is not None:
                cur.execute("""
                    SELECT customer_sid, superseded_by FROM membership_history WHERE id = %s
                    FOR UPDATE
                """, (supersedes_id,))
                row = cur.fetchone()
                if row is None or int(row[0]) != customer_sid:
                    raise ValueError('The entry to replace does not belong to this customer')
                if row[1] is not None:
                    raise ValueError('That entry has already been replaced')
            cur.execute("""
                SELECT new_tier FROM membership_history
                WHERE customer_sid = %s AND superseded_by IS NULL AND effective_date < %s
                  AND (%s::bigint IS NULL OR id <> %s)
                ORDER BY effective_date DESC, id DESC LIMIT 1
            """, (customer_sid, effective_date, supersedes_id, supersedes_id))
            prev = cur.fetchone()
            cur.execute("""
                INSERT INTO membership_history
                    (customer_sid, old_tier, new_tier, effective_date, source,
                     estimated, note, created_by)
                VALUES (%s, %s, %s, %s, 'correction', FALSE, %s, %s)
                RETURNING id
            """, (customer_sid, prev[0] if prev else None, new_tier, effective_date, note, created_by))
            new_id = cur.fetchone()[0]
            if supersedes_id is not None:
                cur.execute('UPDATE membership_history SET superseded_by = %s WHERE id = %s',
                            (new_id, supersedes_id))
            conn.commit()
            cur.close()
            return {'id': new_id}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def list_customers(self) -> Dict[int, Dict[str, Any]]:
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT customer_sid, cust_code, name, phone, tier, valid_from_raw, active, synced_at
                FROM membership_customers
            """)
            rows = _rows(cur)
            cur.close()
        finally:
            conn.close()
        return {int(r['customer_sid']): r for r in rows}

    def get_customer(self, customer_sid: int) -> Optional[Dict[str, Any]]:
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT customer_sid, cust_code, name, phone, tier, valid_from_raw, active, synced_at
                FROM membership_customers WHERE customer_sid = %s
            """, (customer_sid,))
            rows = _rows(cur)
            cur.close()
        finally:
            conn.close()
        return rows[0] if rows else None

    def customers_page(self, q: str, tier: Optional[str], limit: int, offset: int) -> Dict[str, Any]:
        """
        One page of customers, highest spend first (``membership_spend``:
        the membership year, or the last 12 months without one; membership 1.1.0). ``q``: name / phone / customer code contains it, case ignored;
        empty lists everyone. ``tier``: a tier, or 'NONE' for no tier.
        ``tier_counts`` counts the customers ``q`` matches by tier ('NONE' for
        no tier), before the tier filter, so the filter chips can show them.
        """
        where, params = [], []
        if q:
            like = f'%{q}%'
            where.append('(c.name ILIKE %s OR c.phone ILIKE %s OR c.cust_code ILIKE %s)')
            params += [like, like, like]
        q_where = ('WHERE ' + ' AND '.join(where)) if where else ''
        if tier == 'NONE':
            where.append('c.tier IS NULL')
        elif tier:
            where.append('c.tier = %s')
            params.append(tier)
        page_where = ('WHERE ' + ' AND '.join(where)) if where else ''
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"""
                SELECT COALESCE(c.tier, 'NONE'), COUNT(*) FROM membership_customers c
                {q_where} GROUP BY 1
            """, params[:3] if q else [])
            tier_counts = {t: int(n) for t, n in cur.fetchall()}
            cur.execute(f"SELECT COUNT(*) FROM membership_customers c {page_where}", params)
            total = int(cur.fetchone()[0])
            cur.execute(f"""
                SELECT c.customer_sid, c.cust_code, c.name, c.phone, c.tier, c.valid_from_raw,
                       c.active, s.spend, s.largest_bill, s.bills, s.spend_from, s.spend_to,
                       s.spend_kind
                FROM membership_customers c
                LEFT JOIN membership_spend s ON s.customer_sid = c.customer_sid
                {page_where}
                ORDER BY COALESCE(s.spend, 0) DESC,
                         CASE c.tier WHEN 'DIAMOND' THEN 0 WHEN 'GOLD' THEN 1
                                     WHEN 'MEMBER' THEN 2 ELSE 3 END,
                         c.name NULLS LAST, c.customer_sid
                LIMIT %s OFFSET %s
            """, params + [limit, offset])
            rows = _rows(cur)
            cur.execute('SELECT MAX(as_of) FROM membership_spend')
            as_of = cur.fetchone()[0]
            cur.close()
        finally:
            conn.close()
        return {'customers': rows, 'total': total, 'tier_counts': tier_counts, 'as_of': as_of}

    def replace_spend(self, rows: List[tuple], as_of: date) -> int:
        """
        Replace every customer's spend: rows of (customer_sid, spend, largest
        bill, bill count, from, to, kind), as ``spend_row`` builds them. One
        transaction under a lock, so two policy checks at once cannot
        interleave their rows.
        """
        from psycopg2.extras import execute_values
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT pg_advisory_xact_lock(%s)', (_SYNC_LOCK_KEY + 3,))
            cur.execute('DELETE FROM membership_spend')
            if rows:
                execute_values(cur, """
                    INSERT INTO membership_spend (customer_sid, spend, largest_bill, bills,
                                                  spend_from, spend_to, spend_kind, as_of)
                    VALUES %s
                """, [(*r, as_of) for r in rows],
                    page_size=1000)
            conn.commit()
            cur.close()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return len(rows)

    def list_events(self, up_to: date, customer_sid: Optional[int] = None,
                    include_superseded: bool = False) -> List[Dict[str, Any]]:
        """Events with effective_date <= up_to, ordered for replay (sid, date, id)."""
        clauses = ['effective_date <= %s']
        params: List[Any] = [up_to]
        if customer_sid is not None:
            clauses.append('customer_sid = %s')
            params.append(customer_sid)
        if not include_superseded:
            clauses.append('superseded_by IS NULL')
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"""
                SELECT {', '.join(_EVENT_COLUMNS)} FROM membership_history
                WHERE {' AND '.join(clauses)}
                ORDER BY customer_sid, effective_date, id
            """, params)
            rows = _rows(cur, _EVENT_COLUMNS)
            cur.close()
        finally:
            conn.close()
        return rows

    def list_undated_events(self, customer_sid: Optional[int] = None) -> List[Dict[str, Any]]:
        """Tier changes still recorded with an unknown date (not yet corrected)."""
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"""
                SELECT {', '.join(_EVENT_COLUMNS)} FROM membership_history
                WHERE date_unknown AND superseded_by IS NULL
                  AND (%s::bigint IS NULL OR customer_sid = %s)
                ORDER BY customer_sid, id
            """, (customer_sid, customer_sid))
            rows = _rows(cur, _EVENT_COLUMNS)
            cur.close()
        finally:
            conn.close()
        return rows

    def list_recent_changes(self, since: date) -> List[Dict[str, Any]]:
        """Changes the daily sync saw (and corrections) since ``since``, newest first."""
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT h.id, h.customer_sid, h.old_tier, h.new_tier, h.effective_date,
                       h.detected_at, h.source, h.valid_from_raw, h.note, h.created_by,
                       h.superseded_by, c.cust_code, c.name, c.phone
                FROM membership_history h
                LEFT JOIN membership_customers c ON c.customer_sid = h.customer_sid
                WHERE h.source IN ('sync', 'correction') AND h.effective_date >= %s
                ORDER BY h.effective_date DESC, h.id DESC
            """, (since,))
            rows = _rows(cur)
            cur.close()
        finally:
            conn.close()
        return rows

    def count_events(self) -> int:
        return int(self._pg_scalar('SELECT COUNT(*) FROM membership_history') or 0)

    def tracking_info(self) -> Dict[str, Any]:
        """First exact event date, last sync time, and event count."""
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT
                    (SELECT MIN(effective_date) FROM membership_history
                      WHERE NOT estimated AND source <> 'correction'),
                    (SELECT MAX(synced_at) FROM membership_customers),
                    (SELECT COUNT(*) FROM membership_history)
            """)
            started, last_sync, n = cur.fetchone()
            cur.close()
        finally:
            conn.close()
        return {'tracking_started': started, 'last_sync': last_sync, 'event_count': int(n or 0)}

    def _pg_scalar(self, sql: str, params: tuple = ()):
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute(sql, params)
            row = cur.fetchone()
            cur.close()
        finally:
            conn.close()
        return row[0] if row else None

    # ==================================================================
    # Postgres — settings
    # ==================================================================
    def get_settings(self) -> Dict[str, Any]:
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"""
                SELECT {', '.join(SETTING_KEYS)}, it_recipients, updated_at, updated_by
                FROM membership_settings WHERE id = 1
            """)
            rows = _rows(cur)
            cur.close()
        finally:
            conn.close()
        if not rows:
            return {**DEFAULT_SETTINGS, 'it_recipients': [], 'updated_at': None, 'updated_by': None}
        row = rows[0]
        return {**{k: float(row[k]) if k == 'usd_vnd_rate' else int(row[k]) for k in SETTING_KEYS},
                'it_recipients': [a for a in (row['it_recipients'] or '').split(',') if a],
                'updated_at': row['updated_at'], 'updated_by': row['updated_by']}

    def update_settings(self, values: Dict[str, Any], updated_by: str) -> None:
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"""
                UPDATE membership_settings
                SET {', '.join(f'{k} = %({k})s' for k in SETTING_KEYS)},
                    it_recipients = %(it_recipients)s,
                    updated_at = NOW(), updated_by = %(updated_by)s
                WHERE id = 1
            """, {**values, 'it_recipients': ','.join(values.get('it_recipients') or []),
                  'updated_by': updated_by})
            conn.commit()
            cur.close()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ==================================================================
    # Postgres — alerts
    # ==================================================================
    def apply_findings(self, findings: List[Dict[str, Any]], tiers_now: Dict[int, Dict[str, Any]],
                       today: date, customer_sid: Optional[int] = None,
                       unchanged_resolution: str = 'no_longer_applies') -> Dict[str, int]:
        """
        Reconcile the alert table with the latest evaluation, in one transaction:
          * a finding whose fingerprint has no alert yet -> a new alert, OPEN
            for a user to decide, or APPROVED straight away for the kinds that
            need no decision (RENEW, MISSING_VALID_FROM);
          * a finding whose alert was closed by the system (the condition went
            away: _REOPENABLE resolutions) -> that alert REOPENS as if new. A
            finding a user dismissed or rejected, or one already sent to IT,
            is not raised again;
          * a live alert (open, decided, or sent to IT) whose fingerprint is
            no longer found -> RESOLVED, as 'tier_updated' when the customer's
            tier or Valid from changed, else 'no_longer_applies'. A decided
            alert that has not been sent is closed too: IT must not be told
            to make a change that no longer applies;
          * a live alert still found gets its evidence refreshed.
        ``findings`` items carry customer_sid and fingerprint.

        With ``customer_sid`` only that customer's alerts are reconciled (the
        re-check after a user moves a review date); ``unchanged_resolution`` then
        names why an alert closed when the tier and Valid from did not change.
        """
        found = {(f['customer_sid'], f['fingerprint']): f for f in findings}
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT pg_advisory_xact_lock(%s)', (_SYNC_LOCK_KEY + 1,))
            cur.execute("""
                SELECT id, customer_sid, fingerprint, status, current_tier, resolution, resolved_at
                FROM membership_alerts
                WHERE %s::bigint IS NULL OR customer_sid = %s
            """, (customer_sid, customer_sid))
            existing, expired = {}, set()
            for aid, sid, fp, status, cur_tier, resolution, resolved_at in cur.fetchall():
                existing[(int(sid), fp)] = (aid, status, cur_tier, resolution)
                if resolution == 'rejected' and _expired(resolved_at, today):
                    expired.add(aid)
            created = resolved = refreshed = reopened = 0
            # A customer with a moved review date waiting to be sent has that one
            # item in the pile; their findings wait for the re-check after the
            # email (user, 2026-12-25: never in the alert list and the pile both).
            moving = {sid for (sid, fp), (_a, status, _t, _r) in existing.items()
                      if fp.startswith(f'{REVIEW_MOVED}:') and status == 'approved'}
            for key, f in found.items():
                if key[0] in moving and not (key in existing and existing[key][1] in _LIVE_STATUSES):
                    continue        # no new or reopened alert beside the queued move
                auto = f['kind'] in AUTO_APPROVED_KINDS
                if key in existing:
                    aid, status, _, resolution = existing[key]
                    if status in _LIVE_STATUSES:
                        cur.execute('UPDATE membership_alerts SET evidence = %s WHERE id = %s',
                                    (json.dumps(f['evidence']), aid))
                        refreshed += 1
                    elif status == 'resolved' and (resolution in _REOPENABLE or aid in expired):
                        # The condition came back (an exception expired, spend
                        # changed), or a user's rejection is over DECLINE_DAYS
                        # old: raise it again, as a fresh alert.
                        cur.execute("""
                            UPDATE membership_alerts
                            SET status = %s, resolution = NULL, resolved_at = NULL,
                                evidence = %s, current_tier = %s, target_tier = %s,
                                approval_required = %s, status_note = NULL,
                                decided_by = %s, decided_at = CASE WHEN %s THEN NOW() END,
                                new_valid_from = NULL, it_email_id = NULL,
                                superseded_by_alert = NULL, decided_tier = NULL,
                                updated_at = NOW(), updated_by = 'system'
                            WHERE id = %s
                        """, ('approved' if auto else 'open', json.dumps(f['evidence']),
                              f['current_tier'], f['target_tier'], f['approval_required'],
                              'system' if auto else None, auto, aid))
                        reopened += 1
                    continue
                cur.execute("""
                    INSERT INTO membership_alerts
                        (customer_sid, kind, current_tier, target_tier, approval_required,
                         evidence, fingerprint, status, decided_by, decided_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s,
                            CASE WHEN %s THEN NOW() END)
                """, (f['customer_sid'], f['kind'], f['current_tier'], f['target_tier'],
                      f['approval_required'], json.dumps(f['evidence']), f['fingerprint'],
                      'approved' if auto else 'open', 'system' if auto else None, auto))
                created += 1
            for key, (aid, status, cur_tier, _res) in existing.items():
                if status not in _LIVE_STATUSES or key in found:
                    continue
                sid, fp = key
                if fp.startswith(f'{REVIEW_MOVED}:'):
                    continue        # a user's request, not a finding: never resolved here
                if fp.startswith('UNDATED_CHANGE:'):
                    # Only a correction of the undated entry removes this finding.
                    resolution = 'date_set'
                elif (fp.startswith(f'{VALID_FROM_UPDATE}:')
                      and tiers_now.get(sid, {}).get('valid_from_source') == 'retail_pro'):
                    # The date the tool rolled to went away because Retail Pro
                    # now shows a current one: IT entered it.
                    resolution = 'tier_updated'
                else:
                    now = tiers_now.get(sid, {})
                    fp_tier, fp_vf = fp.split(':')[2], fp.split(':', 3)[3]
                    changed = ((now.get('tier') or '-') != fp_tier
                               or vf_key(now.get('valid_from_raw'))
                               != vf_key(None if fp_vf == '-' else fp_vf))
                    resolution = 'tier_updated' if changed else unchanged_resolution
                cur.execute("""
                    UPDATE membership_alerts
                    SET status = 'resolved', resolved_at = NOW(), updated_at = NOW(),
                        resolution = %s, updated_by = 'system'
                    WHERE id = %s
                """, (resolution, aid))
                resolved += 1
            conn.commit()
            cur.close()
            return {'created': created, 'resolved': resolved, 'refreshed': refreshed,
                    'reopened': reopened}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def list_alerts(self, statuses: List[str], kind: Optional[str] = None,
                    customer_sid: Optional[int] = None) -> List[Dict[str, Any]]:
        clauses = ['a.status = ANY(%s)']
        params: List[Any] = [statuses]
        if kind:
            clauses.append('a.kind = %s')
            params.append(kind)
        if customer_sid is not None:
            clauses.append('a.customer_sid = %s')
            params.append(customer_sid)
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"""
                SELECT {', '.join('a.' + c for c in _ALERT_COLUMNS)},
                       c.cust_code, c.name, c.phone, c.tier AS tier_now
                FROM membership_alerts a
                LEFT JOIN membership_customers c ON c.customer_sid = a.customer_sid
                WHERE {' AND '.join(clauses)}
                ORDER BY a.created_at DESC, a.id DESC
            """, params)
            rows = _rows(cur)
            cur.close()
        finally:
            conn.close()
        return rows

    def count_alerts(self) -> Dict[str, int]:
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT status, kind, COUNT(*) FROM membership_alerts
                WHERE status IN ('open', 'approved', 'rejected', 'waiting')
                  AND it_email_id IS NULL OR status = 'waiting'
                GROUP BY status, kind
            """)
            rows = cur.fetchall()
            cur.close()
        finally:
            conn.close()
        out: Dict[str, int] = {'open': 0, 'approved': 0, 'rejected': 0, 'waiting': 0}
        for status, kind, n in rows:
            out[status] += int(n)
            out[f'{status}_{kind}'] = int(n)
        return out

    def update_alert_status(self, alert_id: int, status: str, note: Optional[str],
                            updated_by: str) -> bool:
        """
        open <-> dismissed, for the notices (AT_RISK, UNDATED_CHANGE). Upgrades and
        downgrades are approved or rejected instead (``record_decisions``).
        """
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                UPDATE membership_alerts
                SET status = %s, status_note = %s, updated_at = NOW(), updated_by = %s,
                    resolved_at = CASE WHEN %s = 'dismissed' THEN NOW() ELSE NULL END,
                    resolution = CASE WHEN %s = 'dismissed' THEN 'dismissed' ELSE NULL END
                WHERE id = %s AND status IN ('open', 'dismissed')
                  AND NOT (kind = ANY(%s))
            """, (status, note, updated_by, status, status, alert_id,
                  list(DECISION_KINDS + AUTO_APPROVED_KINDS)))
            ok = cur.rowcount == 1
            conn.commit()
            cur.close()
            return ok
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get_alerts(self, alert_ids: List[int]) -> List[Dict[str, Any]]:
        """The alerts with these ids, with the customer's current Retail Pro tier and Valid from."""
        if not alert_ids:
            return []
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"""
                SELECT {', '.join('a.' + c for c in _ALERT_COLUMNS)},
                       c.cust_code, c.name, c.phone, c.tier AS tier_now, c.valid_from_raw
                FROM membership_alerts a
                LEFT JOIN membership_customers c ON c.customer_sid = a.customer_sid
                WHERE a.id = ANY(%s)
            """, (list(alert_ids),))
            rows = _rows(cur)
            cur.close()
        finally:
            conn.close()
        return rows

    def record_decisions(self, decisions: List[Dict[str, Any]], note: Optional[str],
                         user: str) -> int:
        """
        Approve or reject OPEN upgrades/downgrades, in one transaction. Each item
        is {id, status ('approved' | 'rejected' | 'resolved'), new_valid_from,
        resolution, decided_tier}. 'resolved' is a rejection with nothing for IT
        to do (no Valid from to move); decided_tier is the tier a rejection
        chose instead of renewing. Returns how many alerts changed; an alert that was
        no longer open (decided by someone else meanwhile) is skipped.
        """
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            n = 0
            for d in decisions:
                cur.execute("""
                    UPDATE membership_alerts
                    SET status = %s, new_valid_from = %s, resolution = %s,
                        resolved_at = CASE WHEN %s = 'resolved' THEN NOW() END,
                        status_note = %s, decided_by = %s, decided_at = NOW(),
                        decided_tier = %s, updated_by = %s, updated_at = NOW()
                    WHERE id = %s AND status = 'open' AND kind = ANY(%s)
                """, (d['status'], d.get('new_valid_from'), d.get('resolution'), d['status'],
                      note, user, d.get('decided_tier'), user, d['id'], list(DECISION_KINDS)))
                n += cur.rowcount
            conn.commit()
            cur.close()
            return n
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def undo_decisions(self, alert_ids: List[int], user: str) -> int:
        """Back to OPEN: a user's decision that has not been emailed yet."""
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                UPDATE membership_alerts
                SET status = 'open', new_valid_from = NULL, resolution = NULL,
                    status_note = NULL, decided_by = NULL, decided_at = NULL,
                    decided_tier = NULL, updated_by = %s, updated_at = NOW()
                WHERE id = ANY(%s) AND status = ANY(%s) AND kind = ANY(%s)
                  AND it_email_id IS NULL
            """, (user, list(alert_ids), list(QUEUED_STATUSES), list(DECISION_KINDS)))
            n = cur.rowcount
            conn.commit()
            cur.close()
            return n
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def list_queue(self) -> List[Dict[str, Any]]:
        """Decided alerts not yet sent to IT, with the customer's identity."""
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"""
                SELECT {', '.join('a.' + c for c in _ALERT_COLUMNS)},
                       c.cust_code, c.name, c.phone, c.tier AS tier_now, c.valid_from_raw
                FROM membership_alerts a
                LEFT JOIN membership_customers c ON c.customer_sid = a.customer_sid
                WHERE a.status = ANY(%s) AND a.it_email_id IS NULL
                ORDER BY c.name, a.id
            """, (list(QUEUED_STATUSES),))
            rows = _rows(cur)
            cur.close()
        finally:
            conn.close()
        return rows

    def claim_queue(self, alert_ids: List[int], user: str, recipients: List[str],
                    subject: str, counts: Dict[str, int],
                    items: List[Dict[str, Any]]) -> Optional[int]:
        """
        Start an IT email: record it as 'sending' and mark its alerts with its
        id, in one transaction. Returns the email id, or None when any alert is
        no longer queued (decided again, closed, or claimed by a send that
        started a moment earlier) — the caller then reloads instead of sending
        a list that is out of date, or sending the same list twice.
        """
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT pg_advisory_xact_lock(%s)', (_SYNC_LOCK_KEY + 2,))
            cur.execute("""
                SELECT id FROM membership_alerts
                WHERE id = ANY(%s) AND status = ANY(%s) AND it_email_id IS NULL
                FOR UPDATE
            """, (list(alert_ids), list(QUEUED_STATUSES)))
            if len(cur.fetchall()) != len(set(alert_ids)):
                conn.rollback()
                cur.close()
                return None
            cur.execute("""
                INSERT INTO membership_it_emails
                    (created_by, recipients, subject, status, counts, items)
                VALUES (%s, %s, %s, 'sending', %s, %s) RETURNING id
            """, (user, ','.join(recipients), subject, json.dumps(counts),
                  json.dumps(items, default=str)))
            email_id = cur.fetchone()[0]
            cur.execute('UPDATE membership_alerts SET it_email_id = %s WHERE id = ANY(%s)',
                        (email_id, list(alert_ids)))
            conn.commit()
            cur.close()
            return email_id
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def finish_email(self, email_id: int, items: List[Dict[str, Any]], user: str,
                     result: str) -> None:
        """
        The email went out. In one transaction:
          * approved upgrades/downgrades and missing Valid from -> WAITING, until
            the nightly sync sees IT's change and resolves them;
          * renewals -> RESOLVED 'sent_to_it', and rejections -> RESOLVED
            'rejected'. For both the tool now holds the new Valid from
            (membership_valid_from_overrides) until Retail Pro shows a change.
        ``items`` carry alert_id, customer_sid, section, new_valid_from and
        rp_valid_from (Retail Pro's raw value when the email was sent).
        """
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            for it in items:
                if it['section'] in ('renew', 'extend', 'review'):
                    resolution = 'rejected' if it['section'] == 'extend' else 'sent_to_it'
                    cur.execute("""
                        UPDATE membership_alerts
                        SET status = 'resolved', resolution = %s, resolved_at = NOW(),
                            new_valid_from = %s, updated_by = %s, updated_at = NOW()
                        WHERE id = %s
                    """, (resolution, it['new_valid_from'], user, it['alert_id']))
                    if not it.get('new_valid_from'):
                        continue    # nothing to hold (never queued so; kept safe for old rows)
                    cur.execute("""
                        INSERT INTO membership_valid_from_overrides
                            (customer_sid, valid_from, previous_raw, alert_id, created_by)
                        VALUES (%s, %s, %s, %s, %s)
                    """, (it['customer_sid'], it['new_valid_from'], it.get('rp_valid_from'),
                          it['alert_id'], user))
                else:
                    cur.execute("""
                        UPDATE membership_alerts
                        SET status = 'waiting', updated_by = %s, updated_at = NOW()
                        WHERE id = %s
                    """, (user, it['alert_id']))
            cur.execute("""
                UPDATE membership_it_emails
                SET status = 'sent', result = %s, sent_at = NOW() WHERE id = %s
            """, (result, email_id))
            conn.commit()
            cur.close()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def mark_email_unrecorded(self, email_id: int, result: str, error: str) -> None:
        """
        The email went out but finish_email failed: note that it was sent
        (sent_at, result) while it stays 'sending', so recovery finishes it
        instead of putting its alerts back in the queue.
        """
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                UPDATE membership_it_emails SET sent_at = NOW(), result = %s, error = %s
                WHERE id = %s AND status = 'sending'
            """, (result, error, email_id))
            conn.commit()
            cur.close()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def stuck_emails(self, older_than_minutes: int) -> List[Dict[str, Any]]:
        """
        IT emails left 'sending': those with sent_at went out (finish them);
        those without, older than ``older_than_minutes``, never finished
        sending (put their alerts back).
        """
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT id, created_by, items, result, sent_at
                FROM membership_it_emails
                WHERE status = 'sending'
                  AND (sent_at IS NOT NULL OR created_at < NOW() - make_interval(mins => %s))
                ORDER BY id
            """, (older_than_minutes,))
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            cur.close()
        finally:
            conn.close()
        for r in rows:
            if isinstance(r['items'], str):
                r['items'] = json.loads(r['items'])
        return rows

    def declined_upgrades(self, customer_sid: Optional[int] = None,
                          today: Optional[date] = None) -> set:
        """(customer_sid, target_tier) of UPGRADE alerts a user rejected, closed
        within the last DECLINE_DAYS: an upgrade to that tier is not raised again
        for the 12 months. Keyed on the target, not the fingerprint, because a
        rejection sent to IT moves the Valid from, which changes the fingerprint
        while the same bills still qualify (PR #95 review 3). An older rejection
        is over, so it is not returned.

        A rejection that downgraded instead (decided_tier, 1.3.0) counts too
        once it went to IT: its alert closes as 'tier_updated' when IT makes
        the change, and the same bills must not raise the upgrade again from
        the lower tier."""
        today = today or date.today()
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT customer_sid, target_tier, COALESCE(resolved_at, decided_at)
                FROM membership_alerts
                WHERE kind = 'UPGRADE'
                  AND ((status = 'resolved' AND resolution = 'rejected')
                       OR (decided_tier IS NOT NULL AND it_email_id IS NOT NULL
                           AND status IN ('waiting', 'resolved')))
                  AND (%s::bigint IS NULL OR customer_sid = %s)
            """, (customer_sid, customer_sid))
            out = {(int(sid), tier) for sid, tier, at in cur.fetchall() if not _expired(at, today)}
            cur.close()
        finally:
            conn.close()
        return out

    def fail_email(self, email_id: int, error: str) -> None:
        """The email did not go out: put its alerts back in the queue."""
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute('UPDATE membership_alerts SET it_email_id = NULL WHERE it_email_id = %s',
                        (email_id,))
            cur.execute("UPDATE membership_it_emails SET status = 'failed', error = %s WHERE id = %s",
                        (error, email_id))
            conn.commit()
            cur.close()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def move_review(self, customer_sid: int, tier: str, new_valid_from: date,
                    evidence: Dict[str, Any], note: Optional[str], user: str
                    ) -> Tuple[Optional[int], Optional[str]]:
        """
        Put a moved review date in the Send to IT pile, keeping ONE item per
        customer there (user, 2026-12-25). In one transaction:
          * a move already waiting to be sent is updated   -> (its id, 'review');
          * else an approved upgrade waiting to be sent takes the new Valid
            from (it stays an upgrade)                      -> (its id, 'upgrade');
          * else a REVIEW_MOVED alert is queued, APPROVED by ``user``, and the
            customer's unsent REVIEW_SUPERSEDES alerts close as 'review_moved'
            (linked by ``superseded_by_alert`` so an undo brings them back)
                                                            -> (new id, None).
        (None, None) when that item is in an email being sent right now.
        """
        moved_note = f"Review moved to {evidence['review_date']}" + (f': {note}' if note else '')
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute('SELECT pg_advisory_xact_lock(%s)', (_SYNC_LOCK_KEY + 1,))
            cur.execute("""
                SELECT id, kind, it_email_id FROM membership_alerts
                WHERE customer_sid = %s AND status = 'approved' AND kind IN (%s, 'UPGRADE')
                ORDER BY (kind = %s) DESC, id DESC
                LIMIT 1
            """, (customer_sid, REVIEW_MOVED, REVIEW_MOVED))
            pending = cur.fetchone()
            if pending and pending[2] is not None:
                conn.rollback()
                cur.close()
                return None, None
            if pending and pending[1] == REVIEW_MOVED:
                cur.execute("""
                    UPDATE membership_alerts
                    SET evidence = %s, new_valid_from = %s, status_note = %s,
                        decided_by = %s, decided_at = NOW(), updated_by = %s, updated_at = NOW()
                    WHERE id = %s
                """, (json.dumps(evidence), new_valid_from, note, user, user, pending[0]))
                result = (pending[0], 'review')
            elif pending:
                cur.execute("""
                    UPDATE membership_alerts
                    SET new_valid_from = %s, status_note = %s, updated_by = %s, updated_at = NOW()
                    WHERE id = %s
                """, (new_valid_from, moved_note, user, pending[0]))
                result = (pending[0], 'upgrade')
            else:
                cur.execute("""
                    INSERT INTO membership_alerts
                        (customer_sid, kind, current_tier, target_tier, approval_required, evidence,
                         fingerprint, status, status_note, decided_by, decided_at, new_valid_from,
                         updated_by)
                    VALUES (%s, %s, %s, %s, FALSE, %s,
                            %s || ':' || %s || ':' || to_char(clock_timestamp(), 'YYYYMMDDHH24MISSUS'),
                            'approved', %s, %s, NOW(), %s, %s)
                    RETURNING id
                """, (customer_sid, REVIEW_MOVED, tier, tier, json.dumps(evidence), REVIEW_MOVED,
                      evidence['review_date'], note, user, new_valid_from, user))
                new_id = cur.fetchone()[0]
                cur.execute("""
                    UPDATE membership_alerts
                    SET status = 'resolved', resolution = 'review_moved', resolved_at = NOW(),
                        superseded_by_alert = %s, updated_by = %s, updated_at = NOW()
                    WHERE customer_sid = %s AND kind = ANY(%s)
                      AND status IN ('open', 'approved', 'rejected') AND it_email_id IS NULL
                """, (new_id, user, customer_sid, list(REVIEW_SUPERSEDES)))
                result = (new_id, None)
            conn.commit()
            cur.close()
            return result
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def cancel_review_moves(self, alert_ids: List[int], user: str) -> int:
        """
        Undo moved review dates not yet emailed: each closes as 'cancelled', and
        the alerts it closed come back (open, or approved by the system for
        renewals; a user's earlier decision on a downgrade must be made again).
        """
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                UPDATE membership_alerts
                SET status = 'resolved', resolution = 'cancelled', resolved_at = NOW(),
                    updated_by = %s, updated_at = NOW()
                WHERE id = ANY(%s) AND kind = %s AND status = 'approved' AND it_email_id IS NULL
                RETURNING id
            """, (user, list(alert_ids), REVIEW_MOVED))
            cancelled = [r[0] for r in cur.fetchall()]
            if cancelled:
                cur.execute("""
                    UPDATE membership_alerts
                    SET status = CASE WHEN kind = ANY(%s) THEN 'approved' ELSE 'open' END,
                        decided_by = CASE WHEN kind = ANY(%s) THEN 'system' END,
                        decided_at = CASE WHEN kind = ANY(%s) THEN NOW() END,
                        resolution = NULL, resolved_at = NULL, new_valid_from = NULL,
                        status_note = NULL, superseded_by_alert = NULL,
                        updated_by = %s, updated_at = NOW()
                    WHERE superseded_by_alert = ANY(%s)
                """, (list(AUTO_APPROVED_KINDS), list(AUTO_APPROVED_KINDS),
                      list(AUTO_APPROVED_KINDS), user, cancelled))
            conn.commit()
            cur.close()
            return len(cancelled)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def list_it_emails(self, limit: int = 30) -> List[Dict[str, Any]]:
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"""
                SELECT {', '.join(_IT_EMAIL_COLUMNS)} FROM membership_it_emails
                ORDER BY created_at DESC, id DESC LIMIT %s
            """, (limit,))
            rows = _rows(cur, _IT_EMAIL_COLUMNS)
            cur.close()
        finally:
            conn.close()
        return rows

    def valid_from_overrides(self) -> Dict[int, Dict[str, Any]]:
        """
        {customer_sid: {valid_from, previous_raw}}: the newest Valid from the tool
        holds for each customer. The service applies one only while Retail Pro
        still shows ``previous_raw``; once IT enters a date, Retail Pro wins.
        """
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT DISTINCT ON (customer_sid) customer_sid, valid_from, previous_raw
                FROM membership_valid_from_overrides
                ORDER BY customer_sid, id DESC
            """)
            rows = cur.fetchall()
            cur.close()
        finally:
            conn.close()
        return {int(sid): {'valid_from': vf, 'previous_raw': prev} for sid, vf, prev in rows}

    # ==================================================================
    # Postgres — exceptions
    # ==================================================================
    def list_exceptions(self, customer_sid: Optional[int] = None,
                        active_on: Optional[date] = None) -> List[Dict[str, Any]]:
        clauses, params = ['TRUE'], []
        if customer_sid is not None:
            clauses.append('customer_sid = %s')
            params.append(customer_sid)
        if active_on is not None:
            clauses.append('revoked_at IS NULL AND (valid_until IS NULL OR valid_until >= %s)')
            params.append(active_on)
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"""
                SELECT {', '.join(_EXCEPTION_COLUMNS)} FROM membership_exceptions
                WHERE {' AND '.join(clauses)} ORDER BY created_at DESC, id DESC
            """, params)
            rows = _rows(cur, _EXCEPTION_COLUMNS)
            cur.close()
        finally:
            conn.close()
        return rows

    def add_exception(self, customer_sid: int, tier: str, granted_by: str, reason: str,
                      valid_until: Optional[date], created_by: str) -> int:
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO membership_exceptions
                    (customer_sid, tier, granted_by, reason, valid_until, created_by)
                VALUES (%s, %s, %s, %s, %s, %s) RETURNING id
            """, (customer_sid, tier, granted_by, reason, valid_until, created_by))
            new_id = cur.fetchone()[0]
            conn.commit()
            cur.close()
            return new_id
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def revoke_exception(self, exception_id: int, revoked_by: str) -> bool:
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                UPDATE membership_exceptions SET revoked_at = NOW(), revoked_by = %s
                WHERE id = %s AND revoked_at IS NULL
            """, (revoked_by, exception_id))
            ok = cur.rowcount == 1
            conn.commit()
            cur.close()
            return ok
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ==================================================================
    # Postgres — run log
    # ==================================================================
    def log_run(self, kind: str, triggered_by: str, started_at: datetime,
                summary: Optional[Dict[str, Any]], error: Optional[str]) -> None:
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO membership_runs (kind, triggered_by, started_at, finished_at, summary, error)
                VALUES (%s, %s, %s, NOW(), %s, %s)
            """, (kind, triggered_by, started_at, json.dumps(summary, default=str) if summary else None, error))
            conn.commit()
            cur.close()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def list_runs(self, limit: int = 30) -> List[Dict[str, Any]]:
        conn = get_postgres_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT id, kind, triggered_by, started_at, finished_at, summary, error
                FROM membership_runs ORDER BY started_at DESC, id DESC LIMIT %s
            """, (limit,))
            rows = _rows(cur)
            cur.close()
        finally:
            conn.close()
        return rows
