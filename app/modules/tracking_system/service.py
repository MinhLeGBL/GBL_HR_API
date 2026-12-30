"""Tracking system — a hidden page behind an employee-number gate.

HOW ACCESS WORKS
----------------
The page is reached only through a command typed into the frontend's header
search; nothing lists it. That keeps it out of sight, but it is not the
protection — the command ships in the frontend bundle (as a hash) and the API
URL is guessable. The protection is here:

  1. The caller is signed in (`token_required` on every route).
  2. They type an employee number, and it must be THEIR OWN — the
     `employee_code` of the employee record linked to their account — so knowing
     a colleague's code is worthless.
  3. That code must be on the allowlist, `tracking_system_access`. There is no
     UI for it on purpose; it is edited by hand with SQL:

         INSERT INTO tracking_system_access (employee_code, note)
         VALUES ('GH135', 'why this person has access');
         DELETE FROM tracking_system_access WHERE employee_code = 'GH135';

A successful unlock returns a short-lived signed token (type
`tracking_unlock`, bound to the user's sid). Every gated request re-checks the
allowlist, so deleting a row revokes access on the next request rather than
when the token expires.

Employee numbers are short and guessable, so failed attempts are rate-limited
per user. The counter lives in Postgres, not in memory, because production runs
several gunicorn workers and an in-memory counter would be split between them.
Every attempt, good or bad, is kept in `tracking_system_unlock_attempts`.

WHAT IS TRACKED
---------------
Payments for merchandise that are not recorded in Oracle. Two lists, each
filled by importing from Oracle and typing the real figure:

  In  — one row per ITEM AND YEAR. Tracking cost = (entered unit cost −
        landed unit cost) × qty. Landed cost is UDF1_STRING (see queries.py).
        `year` NULL = the cost applies to all units ever received; a year =
        only to the units received that year (the Excel import's Year column),
        so one item can carry a different cost per year.
  Out — one row per BILL LINE. Tracking revenue = entered revenue − Oracle
        net line revenue ex-VAT. The entered amount is unofficial, so it
        carries no VAT; Oracle's figure is taken ex-VAT to compare like with
        like.

  Not in Retail Pro (1.3.0) — an item bought outside Retail Pro, entered by
        hand on the In tab (its whole cost is tracking cost), and sold off the
        books on the Out tab on a bill the system numbers (OFF-5).

Item details, landed cost and Oracle revenue are SNAPSHOTTED at import, so a
recorded entry does not drift when Oracle is edited later. Importing the same
item and year (In) or line (Out) again updates that row rather than adding another.
"""
import hmac
import logging
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

import jwt

from app.core.database import get_oracle_connection, get_postgres_connection
from config.database import JWT_CONFIG
from .queries import TrackingQueries

logger = logging.getLogger(__name__)

UNLOCK_TOKEN_TYPE = 'tracking_unlock'
UNLOCK_TTL = timedelta(hours=8)
MAX_FAILED_ATTEMPTS = 5
FAILED_WINDOW = timedelta(minutes=15)

# One message for every refusal reason, so a wrong guess cannot tell
# "not your code" apart from "your code, but not on the list".
INVALID_CODE_MESSAGE = 'Incorrect code'


SEARCH_MIN_LEN = 2
SEARCH_MAX_LEN = 50
ITEM_SEARCH_LIMIT = 25
LINE_SEARCH_LIMIT = 100
MAX_IMPORT_ROWS = 1000
ORACLE_IN_CHUNK = 500     # Oracle caps an IN list at 1000
YEAR_MIN, YEAR_MAX = 2000, 2100


MAX_CODE_LEN = 50
# pg_advisory_xact_lock(int, int) namespace for unlock attempts ('trk' + 0).
_UNLOCK_LOCK_NS = 0x74726B00


def _norm(code: Any) -> str:
    """Trimmed, upper-cased code. Anything but a string normalises to '' (= no code)."""
    return code.strip().upper() if isinstance(code, str) else ''


def _ascii_digits(text: str) -> bool:
    """str.isdigit() alone accepts '²' and other Unicode digits that int() rejects."""
    return text.isascii() and text.isdigit()


def parse_landed_cost(raw: Any) -> Optional[float]:
    """UDF1_STRING → a positive unit cost, or None.

    The field is free text. Observed: plain integers ('10582853'), and junk
    ('  -  ', 'undefined'). Commas and spaces are treated as thousands
    separators; more than one '.' means '.' is too (Vietnamese grouping).
    """
    if raw is None:
        return None
    s = re.sub(r'[\s,]', '', str(raw))
    if s.count('.') > 1:
        s = s.replace('.', '')
    if not re.fullmatch(r'\d+(\.\d+)?', s):
        return None
    value = float(s)
    return value if value > 0 else None


def _number(value: Any) -> Optional[Decimal]:
    """A finite Decimal from JSON input, or None. Booleans are not numbers."""
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _sid(value: Any) -> Optional[int]:
    """An Oracle SID from JSON. SIDs are 18 digits — past 2**53, so a browser
    holding one as a Number has already rounded it. They travel as STRINGS;
    an int is accepted too (server-side callers, tests)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and _ascii_digits(value):
        return int(value)
    return None


# Columns holding Oracle SIDs, sent to the client as strings (see `_sid`).
_SID_KEYS = ('item_sid', 'line_id', 'bill_id', 'doc_id', 'employee_sid')


def _year(value: Any) -> Optional[int]:
    """A receipt year from JSON (int or digit string), or None if out of range."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and _ascii_digits(value.strip()):
        value = int(value.strip())
    if isinstance(value, int) and YEAR_MIN <= value <= YEAR_MAX:
        return value
    return None


def _f(value: Any) -> Optional[float]:
    return None if value is None else float(value)


_BILL_RE = re.compile(r'^(?:([A-Za-z]{2,6})\s*-?\s*)?(\d{1,9})$')
_DOC_RE = re.compile(r'^(?:(RTV|SLIP)\s*-?\s*(?:([A-Z]{2,6})\s*-?\s*)?)?(\d{1,9})$', re.IGNORECASE)

# The earliest date a converted sale may carry: custom reports start at
# 2024-01-01 (`MIN_FROM_DATE`), so anything earlier could never be reported.
CONVERTED_SALE_MIN_DATE = date(2024, 1, 1)

# Where sold goods were parked by transfer slip (user, 2026-12-29: "some item
# are transfered to LOA and kept there even though they are sale"). Only
# slips INTO this store can be converted to a sale.
HOLD_STORE = 'LOA'

CONVERT_SOURCES = ('rtv', 'slip')

# 1.3.0: an item that does not exist in Retail Pro, bought and sold off the
# books (user, 2026-12-29). Recorded on the In tab with product fields picked
# from Retail Pro's own lists; sold on the Out tab on a bill the system
# numbers. Both labels come from the row id, so they are unique and never
# reused. The item's UPC is generated, 'M000012' (user, 2026-12-30): Retail
# Pro's INVN_SBS_ITEM.UPC is NUMBER(18,0), so a UPC with a letter in it can
# never be a Retail Pro one, and it is the item's code everywhere (reports'
# item_sid included). The bill is 'OFF-5'; no store code is OFF, so it cannot
# be mistaken for a Retail Pro bill.
MANUAL_UPC_PREFIX = 'M'
MANUAL_UPC_DIGITS = 6
OFFBOOK_BILL_PREFIX = 'OFF'
# Where the items count as received in a reconciled Imports report: 1,070 of
# Retail Pro's 1,081 posted receipts are at HQ.
MANUAL_RECEIVE_STORE = 'HQ'
MANUAL_MIN_DATE = date(2020, 1, 1)
# VAT in a tag price, kept per item so a later rate change leaves it alone
# (8% on 99.8% of the last year's receipt lines).
DEFAULT_VAT_PERC = Decimal('8')
MAX_MANUAL_QTY = 100000
MAX_BILL_LINES = 100
_SEASON_RE = re.compile(r'^[A-Z]{2}\d{2}$')
# 'M000012', 'm12' or a bare 12 all name item 12 in an off-book search.
_MANUAL_UPC_RE = re.compile(rf'^{MANUAL_UPC_PREFIX}?\s*(\d{{1,9}})$', re.IGNORECASE)


def manual_upc(item_id: Any) -> str:
    """The generated UPC of an item not in Retail Pro: 'M' + its id, 6 digits
    at least ('M000012'; id 1234567 is 'M1234567')."""
    return f'{MANUAL_UPC_PREFIX}{int(item_id):0{MANUAL_UPC_DIGITS}d}'


def offbook_bill(bill_id: Any) -> str:
    return f'{OFFBOOK_BILL_PREFIX}-{int(bill_id)}'


def parse_bill_no(q: str) -> Optional[tuple]:
    """'RWP-556', 'rwp 556', 'RWP556' → ('RWP', 556); '556' → (None, 556); else None.

    A bare number is ambiguous on purpose: DOC_NO repeats across stores, so it
    matches that number in every store.
    """
    m = _BILL_RE.match(q.strip())
    if not m:
        return None
    store = m.group(1).upper() if m.group(1) else None
    return store, int(m.group(2))


def parse_doc_no(q: str) -> Optional[tuple]:
    """A document number typed in "Convert to sale" → (source, store, number).

    'RTV-2055' → ('rtv', None, 2055); 'SLIP-RWR-2494' → ('slip', 'RWR', 2494);
    'SLIP-2494' → ('slip', None, 2494); bare '2494' → (None, None, 2494), any
    kind. A store goes with slips only; else None.
    """
    m = _DOC_RE.match(q.strip())
    if not m:
        return None
    source = m.group(1).lower() if m.group(1) else None
    store = m.group(2).upper() if m.group(2) else None
    if store and source != 'slip':
        return None
    return source, store, int(m.group(3))


def doc_label(source: Optional[str], doc_no: Any, doc_store: Optional[str]) -> Optional[str]:
    """The bill label of a converted line: 'RTV-2029', 'SLIP-RWR-2494'."""
    if doc_no is None:
        return None
    if source == 'slip':
        return f'SLIP-{doc_store}-{int(doc_no)}' if doc_store else f'SLIP-{int(doc_no)}'
    return f'RTV-{int(doc_no)}'


def _date(value: Any) -> Optional[date]:
    """An ISO yyyy-mm-dd string from JSON, or None."""
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _search_binds(q: str) -> Dict[str, str]:
    return {'upc_prefix': f'{q}%', 'alu_like': f'%{q.upper()}%'}


def _rows(cur) -> List[Dict[str, Any]]:
    cols = [d[0].lower() for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


class TrackingSystemService:

    def __init__(self):
        self.secret_key = JWT_CONFIG['secret_key']
        self.algorithm = JWT_CONFIG['algorithm']

    # ------------------------------------------------------------------ schema

    def init_database(self) -> Dict[str, Any]:
        """Create the allowlist and the attempt log. Idempotent."""
        conn = get_postgres_connection()
        if conn is None:
            return {'success': False, 'error': 'Failed to connect to database'}
        try:
            with conn.cursor() as cur:
                cur.execute('''
                    CREATE TABLE IF NOT EXISTS tracking_system_access (
                        employee_code VARCHAR(50) PRIMARY KEY,
                        note          TEXT,
                        created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                ''')
                cur.execute('''
                    CREATE TABLE IF NOT EXISTS tracking_system_unlock_attempts (
                        id           BIGSERIAL PRIMARY KEY,
                        user_sid     BIGINT NOT NULL
                                     REFERENCES users(sid) ON DELETE CASCADE,
                        success      BOOLEAN NOT NULL,
                        attempted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                ''')
                cur.execute('''
                    CREATE INDEX IF NOT EXISTS ix_tracking_unlock_attempts_user_time
                    ON tracking_system_unlock_attempts (user_sid, attempted_at)
                ''')
                cur.execute('''
                    CREATE TABLE IF NOT EXISTS tracking_in_items (
                        id                BIGSERIAL PRIMARY KEY,
                        item_sid          BIGINT NOT NULL,
                        upc               VARCHAR(50),
                        alu               VARCHAR(100),
                        description       TEXT,
                        brand             VARCHAR(255),
                        department        VARCHAR(50),
                        season            VARCHAR(50),
                        year              SMALLINT,
                        qty               NUMERIC(18, 2) NOT NULL,
                        entered_unit_cost NUMERIC(18, 2) NOT NULL,
                        landed_unit_cost  NUMERIC(18, 2) NOT NULL,
                        created_by        BIGINT REFERENCES users(sid) ON DELETE SET NULL,
                        created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_by        BIGINT REFERENCES users(sid) ON DELETE SET NULL,
                        updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                ''')
                # One row per item AND year. NULL year (all units) is a value
                # of its own here, hence COALESCE: a plain UNIQUE treats NULLs
                # as distinct and would allow two all-time rows for one item.
                # The two statements before it upgrade a table created when
                # the key was the item alone.
                cur.execute('ALTER TABLE tracking_in_items ADD COLUMN IF NOT EXISTS year SMALLINT')
                cur.execute('ALTER TABLE tracking_in_items '
                            'DROP CONSTRAINT IF EXISTS tracking_in_items_item_sid_key')
                cur.execute('''
                    CREATE UNIQUE INDEX IF NOT EXISTS ux_tracking_in_items_item_year
                    ON tracking_in_items (item_sid, (COALESCE(year, 0)))
                ''')
                cur.execute('''
                    CREATE TABLE IF NOT EXISTS tracking_out_lines (
                        id                BIGSERIAL PRIMARY KEY,
                        line_id           BIGINT NOT NULL UNIQUE,
                        bill_id           BIGINT,
                        bill_no           VARCHAR(50),
                        bill_date         DATE,
                        store             VARCHAR(20),
                        item_sid          BIGINT,
                        upc               VARCHAR(50),
                        alu               VARCHAR(100),
                        description       TEXT,
                        brand             VARCHAR(255),
                        department        VARCHAR(50),
                        season            VARCHAR(50),
                        qty               NUMERIC(18, 2) NOT NULL,
                        oracle_revenue    NUMERIC(18, 2) NOT NULL,
                        entered_revenue   NUMERIC(18, 2) NOT NULL,
                        created_by        BIGINT REFERENCES users(sid) ON DELETE SET NULL,
                        created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_by        BIGINT REFERENCES users(sid) ON DELETE SET NULL,
                        updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                ''')
                # 1.2.0: a line that left the books without a sale but was
                # really sold: a return-to-supplier line (`source` 'rtv',
                # `line_id` = VOU_ITEM.SID) or a transfer-slip line into the
                # hold store ('slip', SLIP_ITEM.SID). Always the whole line.
                # The store and salesperson are the user's choice, not
                # Oracle's: the sale is credited there in the reconciled
                # custom report and in commission. Document, item and price
                # columns are a snapshot of Oracle at import, for the list;
                # reports re-read the item.
                cur.execute('''
                    CREATE TABLE IF NOT EXISTS tracking_converted_sales (
                        id                BIGSERIAL PRIMARY KEY,
                        source            VARCHAR(10) NOT NULL CHECK (source IN ('rtv', 'slip')),
                        line_id           BIGINT NOT NULL,
                        doc_id            BIGINT,
                        doc_no            BIGINT,
                        doc_date          DATE,
                        doc_store         VARCHAR(20),
                        doc_to_store      VARCHAR(20),
                        sale_date         DATE NOT NULL,
                        store             VARCHAR(20) NOT NULL,
                        employee_sid      BIGINT NOT NULL,
                        employee_username VARCHAR(100),
                        employee_name     VARCHAR(255),
                        item_sid          BIGINT NOT NULL,
                        upc               VARCHAR(50),
                        alu               VARCHAR(100),
                        description       TEXT,
                        brand             VARCHAR(255),
                        department        VARCHAR(50),
                        season            VARCHAR(50),
                        qty               NUMERIC(18, 2) NOT NULL,
                        retail_price      NUMERIC(18, 2) NOT NULL,
                        retail_ex_vat     NUMERIC(18, 2) NOT NULL,
                        entered_revenue   NUMERIC(18, 2) NOT NULL,
                        created_by        BIGINT REFERENCES users(sid) ON DELETE SET NULL,
                        created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_by        BIGINT REFERENCES users(sid) ON DELETE SET NULL,
                        updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (source, line_id)
                    )
                ''')
                cur.execute('''
                    CREATE INDEX IF NOT EXISTS ix_tracking_converted_sales_sale_date
                    ON tracking_converted_sales (sale_date)
                ''')
                # 1.3.0: items not in Retail Pro (In tab). Brand, department
                # and season are picked from Retail Pro's lists, so reports
                # group them beside Oracle's items. `retail_price` is the tag
                # price per unit incl. `vat_perc`; NULL = not known, and a sale
                # of it then counts as full price.
                cur.execute('''
                    CREATE TABLE IF NOT EXISTS tracking_manual_items (
                        id                BIGSERIAL PRIMARY KEY,
                        upc               VARCHAR(50) NOT NULL UNIQUE,
                        alu               VARCHAR(100),
                        description       TEXT NOT NULL,
                        vendor_code       VARCHAR(20) NOT NULL,
                        brand             VARCHAR(255) NOT NULL,
                        department        VARCHAR(50) NOT NULL,
                        season            VARCHAR(50) NOT NULL,
                        qty               INTEGER NOT NULL CHECK (qty > 0),
                        unit_cost         NUMERIC(18, 2) NOT NULL CHECK (unit_cost >= 0),
                        retail_price      NUMERIC(18, 2) CHECK (retail_price >= 0),
                        vat_perc          NUMERIC(5, 2) NOT NULL DEFAULT 8,
                        received_date     DATE NOT NULL,
                        created_by        BIGINT REFERENCES users(sid) ON DELETE SET NULL,
                        created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_by        BIGINT REFERENCES users(sid) ON DELETE SET NULL,
                        updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                ''')
                # Off-book bills (Out tab): one per save, numbered by its id.
                # Lines may not outlive their bill, and an item that has been
                # sold may not be deleted (RESTRICT).
                cur.execute('''
                    CREATE TABLE IF NOT EXISTS tracking_offbook_bills (
                        id                BIGSERIAL PRIMARY KEY,
                        sale_date         DATE NOT NULL,
                        store             VARCHAR(20) NOT NULL,
                        employee_sid      BIGINT NOT NULL,
                        employee_username VARCHAR(100),
                        employee_name     VARCHAR(255),
                        created_by        BIGINT REFERENCES users(sid) ON DELETE SET NULL,
                        created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                ''')
                cur.execute('''
                    CREATE TABLE IF NOT EXISTS tracking_offbook_lines (
                        id                BIGSERIAL PRIMARY KEY,
                        bill_id           BIGINT NOT NULL
                                          REFERENCES tracking_offbook_bills(id) ON DELETE CASCADE,
                        item_id           BIGINT NOT NULL
                                          REFERENCES tracking_manual_items(id) ON DELETE RESTRICT,
                        qty               INTEGER NOT NULL CHECK (qty > 0),
                        entered_revenue   NUMERIC(18, 2) NOT NULL CHECK (entered_revenue >= 0),
                        created_by        BIGINT REFERENCES users(sid) ON DELETE SET NULL,
                        created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                ''')
                cur.execute('''
                    CREATE INDEX IF NOT EXISTS ix_tracking_offbook_lines_item
                    ON tracking_offbook_lines (item_id)
                ''')
                cur.execute('''
                    CREATE INDEX IF NOT EXISTS ix_tracking_offbook_lines_bill
                    ON tracking_offbook_lines (bill_id)
                ''')
                cur.execute('''
                    CREATE INDEX IF NOT EXISTS ix_tracking_offbook_bills_sale_date
                    ON tracking_offbook_bills (sale_date)
                ''')
            conn.commit()
            return {'success': True}
        except Exception as e:
            conn.rollback()
            logger.exception('tracking_system init_database failed')
            return {'success': False, 'error': str(e)}
        finally:
            conn.close()

    # ----------------------------------------------------------------- helpers

    @staticmethod
    def _own_employee_code(cur, user_sid: int) -> Optional[str]:
        cur.execute('''
            SELECT e.employee_code
            FROM users u
            JOIN employees e ON e.sid = u.employee_sid
            WHERE u.sid = %s AND u.is_active AND e.is_active
        ''', (user_sid,))
        row = cur.fetchone()
        return row[0] if row else None

    @staticmethod
    def _is_allowed(cur, employee_code: str) -> bool:
        cur.execute(
            'SELECT 1 FROM tracking_system_access WHERE upper(trim(employee_code)) = %s',
            (_norm(employee_code),),
        )
        return cur.fetchone() is not None

    # ------------------------------------------------------------------ unlock

    def unlock(self, user_sid: int, entered_code: Optional[str]) -> Dict[str, Any]:
        """Check the typed employee number; on success return an unlock token."""
        if not _norm(entered_code) or len(_norm(entered_code)) > MAX_CODE_LEN:
            return {'success': False, 'code': 'INVALID_INPUT',
                    'error': 'Enter your employee number'}

        conn = get_postgres_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR',
                    'error': 'Failed to connect to database'}
        try:
            with conn.cursor() as cur:
                # One attempt per user at a time, across all gunicorn workers:
                # without this, N parallel guesses all read "< 5 failures"
                # before any of them is recorded. Released at commit/rollback.
                cur.execute('SELECT pg_advisory_xact_lock(%s, %s)',
                            (_UNLOCK_LOCK_NS, user_sid % 2**31))
                cur.execute('''
                    SELECT count(*) FROM tracking_system_unlock_attempts
                    WHERE user_sid = %s AND NOT success AND attempted_at > %s
                ''', (user_sid, datetime.now(timezone.utc) - FAILED_WINDOW))
                if cur.fetchone()[0] >= MAX_FAILED_ATTEMPTS:
                    return {'success': False, 'code': 'RATE_LIMITED',
                            'error': 'Too many attempts. Try again later.'}

                own = self._own_employee_code(cur, user_sid)
                # Both checks always run, so "right code, not on the list" and
                # "wrong code" cost the same queries and read the same.
                allowed = self._is_allowed(cur, own) if own else False
                matches = bool(own) and hmac.compare_digest(
                    _norm(entered_code).encode('utf-8'), _norm(own).encode('utf-8'))
                ok = matches and allowed

                cur.execute(
                    'INSERT INTO tracking_system_unlock_attempts (user_sid, success) '
                    'VALUES (%s, %s)',
                    (user_sid, ok),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            logger.exception('tracking_system unlock failed')
            return {'success': False, 'code': 'SERVER_ERROR',
                    'error': 'Unlock failed'}
        finally:
            conn.close()

        if not ok:
            logger.warning('tracking_system: refused unlock for user %s', user_sid)
            return {'success': False, 'code': 'INVALID_CODE',
                    'error': INVALID_CODE_MESSAGE}

        expires = datetime.now(timezone.utc) + UNLOCK_TTL
        token = jwt.encode(
            {'sid': user_sid, 'type': UNLOCK_TOKEN_TYPE, 'exp': expires},
            self.secret_key, algorithm=self.algorithm,
        )
        logger.info('tracking_system: unlocked for user %s', user_sid)
        return {'success': True, 'unlock_token': token,
                'expires_at': expires.isoformat()}

    # ------------------------------------------------------------------ verify

    def verify_unlock(self, user_sid: int, token: Optional[str]) -> bool:
        """True when `token` is a live unlock token for this user AND the
        user's own employee code is still on the allowlist."""
        if not token:
            return False
        try:
            payload = jwt.decode(token, self.secret_key, algorithms=[self.algorithm])
        except jwt.InvalidTokenError:
            return False
        if payload.get('type') != UNLOCK_TOKEN_TYPE or payload.get('sid') != user_sid:
            return False

        conn = get_postgres_connection()
        if conn is None:
            return False
        try:
            with conn.cursor() as cur:
                own = self._own_employee_code(cur, user_sid)
                return bool(own) and self._is_allowed(cur, own)
        except Exception:
            logger.exception('tracking_system verify_unlock failed')
            return False
        finally:
            conn.close()

    # ======================================================= other features

    def is_user_allowed(self, user_sid: int) -> bool:
        """True when the user's own employee code is on the allowlist.

        No unlock token: for other features that show tracked figures to the
        same people, where the gate is the account itself (the user's call,
        2026-11-26, for custom reports' reconciliation). The tracker page
        keeps its own employee-number unlock. Any failure answers False.
        """
        conn = get_postgres_connection()
        if conn is None:
            return False
        try:
            with conn.cursor() as cur:
                own = self._own_employee_code(cur, user_sid)
                return bool(own) and self._is_allowed(cur, own)
        except Exception:
            logger.exception('tracking_system is_user_allowed failed')
            return False
        finally:
            conn.close()

    def reconciliation_deltas(self) -> Optional[Dict[str, Dict[Any, float]]]:
        """Every tracked difference, for adding to the system's figures.

            {'out': {line_id: entered_revenue - oracle_revenue},
             'in':  {(item_sid, year or None): entered_unit_cost - landed_unit_cost},
             'converted': [converted or off-book sale, see `converted_sales`],
             'manual': [receipt of an item not in Retail Pro, see `_manual_receipts`]}

        `out` is per bill line, exactly the tracking revenue the Out tab
        shows (a return line is negative here, as on that tab). `converted` are
        sales Oracle does not have at all, and `manual` receipts it does not
        have: the caller ADDS both. `in` is per
        UNIT: the caller multiplies by the units it counts. None when the
        database cannot answer, so a caller can refuse rather than show
        system figures as if reconciled.
        """
        conn = get_postgres_connection()
        if conn is None:
            return None
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT line_id, entered_revenue - oracle_revenue '
                            'FROM tracking_out_lines')
                out = {int(lid): float(d) for lid, d in cur.fetchall()}
                cur.execute('SELECT item_sid, year, entered_unit_cost - landed_unit_cost '
                            'FROM tracking_in_items')
                in_ = {(int(sid), int(yr) if yr is not None else None): float(d)
                       for sid, yr, d in cur.fetchall()}
                converted = self._converted_sales(cur) + self._offbook_sales(cur)
                manual = self._manual_receipts(cur)
            return {'out': out, 'in': in_, 'converted': converted, 'manual': manual}
        except Exception:
            logger.exception('tracking_system reconciliation_deltas failed')
            return None
        finally:
            conn.close()

    _CONVERTED_SALE_COLS = ('source', 'line_id', 'doc_no', 'doc_store', 'sale_date', 'store',
                            'employee_sid', 'employee_username', 'item_sid', 'qty',
                            'retail_ex_vat', 'entered_revenue')

    @classmethod
    def _converted_sales(cls, cur, date_from: Optional[date] = None,
                         date_to: Optional[date] = None) -> List[Dict[str, Any]]:
        sql = f'SELECT {", ".join(cls._CONVERTED_SALE_COLS)} FROM tracking_converted_sales'
        binds: List[Any] = []
        if date_from is not None and date_to is not None:
            sql += ' WHERE sale_date BETWEEN %s AND %s'
            binds = [date_from, date_to]
        cur.execute(sql + ' ORDER BY sale_date, source, doc_no, id', binds)
        out = []
        for r in cur.fetchall():
            row = dict(zip(cls._CONVERTED_SALE_COLS, r))
            out.append({
                'source': row['source'],
                'line_id': int(row['line_id']),
                'bill': doc_label(row['source'], row['doc_no'], row['doc_store']),
                'sale_date': row['sale_date'].isoformat(),
                'store': row['store'],
                'employee_sid': int(row['employee_sid']),
                'employee_username': row['employee_username'],
                'item_sid': int(row['item_sid']),
                'qty': float(row['qty']),
                'retail_ex_vat': float(row['retail_ex_vat']),
                'entered_revenue': float(row['entered_revenue']),
            })
        return out

    _PRODUCT_KEYS = ('upc', 'alu', 'description', 'brand', 'vendor_code', 'department', 'season')

    @staticmethod
    def _unit_ex_vat(retail_price: Any, vat_perc: Any) -> Optional[float]:
        """A tag price incl. VAT → ex VAT, per unit; None when not known."""
        if retail_price is None:
            return None
        return float(Decimal(retail_price) / (1 + Decimal(vat_perc or 0) / 100))

    @classmethod
    def _offbook_sales(cls, cur, date_from: Optional[date] = None,
                       date_to: Optional[date] = None) -> List[Dict[str, Any]]:
        """Off-book sales lines, shaped like `_converted_sales` rows plus
        `product`. With no tag price the line's retail value is its revenue, so
        it is full price: the reports' 0.7 rule and commission's discount both
        read it that way."""
        sql = ('SELECT l.id, b.id, b.sale_date, b.store, b.employee_sid, b.employee_username, '
               'i.id, l.qty, l.entered_revenue, i.retail_price, i.vat_perc, '
               + ', '.join(f'i.{k}' for k in cls._PRODUCT_KEYS) +
               ' FROM tracking_offbook_lines l'
               ' JOIN tracking_offbook_bills b ON b.id = l.bill_id'
               ' JOIN tracking_manual_items i ON i.id = l.item_id')
        binds: List[Any] = []
        if date_from is not None and date_to is not None:
            sql += ' WHERE b.sale_date BETWEEN %s AND %s'
            binds = [date_from, date_to]
        cur.execute(sql + ' ORDER BY b.sale_date, b.id, l.id', binds)
        out = []
        for r in cur.fetchall():
            (line_id, bill_id, sale_date, store, emp_sid, emp_user, item_id,
             qty, revenue, retail, vat) = r[:11]
            unit = cls._unit_ex_vat(retail, vat)
            out.append({
                'source': 'offbook',
                'line_id': int(line_id),
                'bill': offbook_bill(bill_id),
                'sale_date': sale_date.isoformat(),
                'store': store,
                'employee_sid': int(emp_sid),
                'employee_username': emp_user,
                'item_sid': manual_upc(item_id),
                'qty': float(qty),
                'retail_ex_vat': float(revenue) if unit is None else round(unit * int(qty), 2),
                'entered_revenue': float(revenue),
                'product': dict(zip(cls._PRODUCT_KEYS, r[11:])),
            })
        return out

    @classmethod
    def _manual_receipts(cls, cur) -> List[Dict[str, Any]]:
        """Items not in Retail Pro as receipts, for a reconciled Imports and
        sell-through: {item_sid 'M000012', receiving 'M000012', received_date,
        store, qty, unit_cost, product}. Off-book sales of an item carry the
        same `item_sid`, so sell-through matches them to it."""
        cur.execute('SELECT id, received_date, qty, unit_cost, '
                    + ', '.join(cls._PRODUCT_KEYS) +
                    ' FROM tracking_manual_items ORDER BY received_date, id')
        out = []
        for r in cur.fetchall():
            code = manual_upc(r[0])
            out.append({
                'item_sid': code,
                'receiving': code,
                'received_date': r[1].isoformat(),
                'store': MANUAL_RECEIVE_STORE,
                'qty': int(r[2]),
                'unit_cost': float(r[3]),
                'product': dict(zip(cls._PRODUCT_KEYS, r[4:])),
            })
        return out

    def converted_sales(self, date_from: date, date_to: date) -> Optional[List[Dict[str, Any]]]:
        """Converted sales dated `date_from`..`date_to` (inclusive), for
        commission. Not gated: commission counts them for everyone, by the
        user's rule ("dont separate commission source"). Each row:

            {source, line_id, bill 'RTV-2029' | 'SLIP-RWR-2494',
             sale_date 'YYYY-MM-DD', store, employee_sid, employee_username,
             item_sid, qty, retail_ex_vat, entered_revenue}

        `entered_revenue` is the revenue actually received, with no VAT
        (unofficial, the Out tab's rule). Off-book sales of items not in
        Retail Pro come in the same list, with `source` 'offbook', bill
        'OFF-5', `item_sid` the item's generated UPC 'M000012' (no Retail Pro
        item sid can contain a letter) and a `product` dict to use in place
        of an Oracle read:

            {upc, alu, description, brand, vendor_code, department (DCS code),
             season}

        None when the database cannot answer.
        """
        conn = get_postgres_connection()
        if conn is None:
            return None
        try:
            with conn.cursor() as cur:
                return (self._converted_sales(cur, date_from, date_to)
                        + self._offbook_sales(cur, date_from, date_to))
        except Exception:
            logger.exception('tracking_system converted_sales failed')
            return None
        finally:
            conn.close()

    @staticmethod
    def _clean_query(q: Optional[str]) -> Optional[str]:
        q = (q or '').strip()
        if len(q) < SEARCH_MIN_LEN or len(q) > SEARCH_MAX_LEN:
            return None
        return q

    @staticmethod
    def _item_out(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            'item_sid': str(row['item_sid']),
            'upc': row.get('upc'),
            'alu': row.get('alu'),
            'description': row.get('description'),
            'brand': (row.get('brand') or '').strip() or None,
            'department': row.get('department'),
            'season': row.get('season'),
        }

    def _in_candidate(self, row: Dict[str, Any]) -> Dict[str, Any]:
        out = self._item_out(row)
        out['landed_unit_cost'] = parse_landed_cost(row.get('landed_raw'))
        out['received_qty'] = _f(row.get('received_qty')) or 0.0
        return out

    def _out_candidate(self, row: Dict[str, Any]) -> Dict[str, Any]:
        out = self._item_out(row)
        out.update({
            'line_id': str(row['line_id']),
            'bill_id': str(row['bill_id']) if row.get('bill_id') is not None else None,
            'bill_no': row.get('bill_no'),
            'bill_date': row.get('bill_date'),
            'store': row.get('store'),
            'qty': _f(row.get('qty')) or 0.0,
            'oracle_revenue': round(_f(row.get('oracle_revenue')) or 0.0, 2),
        })
        return out

    def search_items(self, q: Optional[str]) -> Dict[str, Any]:
        """In import: items whose UPC starts with, or ALU contains, `q`."""
        q = self._clean_query(q)
        if q is None:
            return {'success': False, 'code': 'INVALID_INPUT',
                    'error': f'Search needs {SEARCH_MIN_LEN}-{SEARCH_MAX_LEN} characters'}
        conn = get_oracle_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Oracle unavailable'}
        try:
            cur = conn.cursor()
            cur.execute(TrackingQueries.ITEM_SEARCH, {**_search_binds(q), 'lim': ITEM_SEARCH_LIMIT})
            items = [self._in_candidate(r) for r in _rows(cur)]
            return {'success': True, 'items': items, 'truncated': len(items) >= ITEM_SEARCH_LIMIT}
        except Exception:
            logger.exception('tracking_system search_items failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Search failed'}
        finally:
            conn.close()

    def search_lines(self, q: Optional[str]) -> Dict[str, Any]:
        """Out import: sale/return lines, newest first, matching `q` as a bill
        number ('RWP-556' or bare '556'), a UPC prefix or an ALU substring.
        Digits can be either a bill number or the start of a UPC, so both are
        searched and the results merged."""
        q = self._clean_query(q)
        if q is None:
            return {'success': False, 'code': 'INVALID_INPUT',
                    'error': f'Search needs {SEARCH_MIN_LEN}-{SEARCH_MAX_LEN} characters'}
        conn = get_oracle_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Oracle unavailable'}
        try:
            cur = conn.cursor()
            found: Dict[str, Dict[str, Any]] = {}
            truncated = False

            bill = parse_bill_no(q)
            if bill is not None:
                store, doc_no = bill
                cur.execute(TrackingQueries.LINES_FOR_BILL,
                            {'doc_no': doc_no, 'store': store, 'lim': LINE_SEARCH_LIMIT})
                rows = _rows(cur)
                truncated = truncated or len(rows) >= LINE_SEARCH_LIMIT
                for r in rows:
                    c = self._out_candidate(r)
                    found[c['line_id']] = c

            cur.execute(TrackingQueries.ITEM_SIDS_MATCHING,
                        {**_search_binds(q), 'lim': ITEM_SEARCH_LIMIT})
            sids = [int(r[0]) for r in cur.fetchall()]
            if sids:
                binds: Dict[str, Any] = {f's{i}': v for i, v in enumerate(sids)}
                binds['lim'] = LINE_SEARCH_LIMIT
                placeholders = ', '.join(f':s{i}' for i in range(len(sids)))
                cur.execute(TrackingQueries.LINES_FOR_ITEMS.format(item_sids=placeholders), binds)
                rows = _rows(cur)
                truncated = truncated or len(rows) >= LINE_SEARCH_LIMIT
                for r in rows:
                    c = self._out_candidate(r)
                    found.setdefault(c['line_id'], c)

            # Bill matches first (the more specific ask), then newest first.
            bill_ids = set()
            if bill is not None:
                bill_ids = {lid for lid, c in found.items()
                            if c['bill_no'] and c['bill_no'].split('-')[-1] == str(bill[1])
                            and (bill[0] is None or c['bill_no'].upper().startswith(bill[0] + '-'))}
            # Two stable sorts: newest first, then bill matches ahead of UPC/ALU ones.
            lines = sorted(found.values(), key=lambda c: c['bill_date'] or '', reverse=True)
            lines.sort(key=lambda c: c['line_id'] not in bill_ids)
            if len(lines) > LINE_SEARCH_LIMIT:
                lines, truncated = lines[:LINE_SEARCH_LIMIT], True
            return {'success': True, 'lines': lines, 'truncated': truncated}
        except Exception:
            logger.exception('tracking_system search_lines failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Search failed'}
        finally:
            conn.close()

    # ------------------------------------------- lines convertible to a sale

    def _convert_candidate(self, row: Dict[str, Any]) -> Dict[str, Any]:
        out = self._item_out(row)
        source = row.get('source')
        doc_no = int(row['doc_no']) if row.get('doc_no') is not None else None
        out.update({
            'source': source,
            'line_id': str(row['line_id']),
            'doc_id': str(row['doc_id']) if row.get('doc_id') is not None else None,
            'doc_no': doc_no,
            'doc_date': row.get('doc_date'),
            'doc_store': row.get('doc_store'),
            'doc_to_store': row.get('doc_to_store'),
            'doc_note': row.get('doc_note'),
            'bill': doc_label(source, doc_no, row.get('doc_store')),
            'qty': _f(row.get('qty')) or 0.0,
            'retail_price': round(_f(row.get('retail_price')) or 0.0, 2),
            'retail_ex_vat': round(_f(row.get('retail_ex_vat')) or 0.0, 2),
            'from_store': row.get('from_store'),
            'left_on': row.get('left_on'),
            'left_to': row.get('left_to'),
        })
        return out

    def search_convertible(self, q: Optional[str]) -> Dict[str, Any]:
        """Convert to sale: return-to-supplier lines and transfer-slip lines
        into the hold store matching `q`.

        `q` is a document number — 'RTV-2055', 'SLIP-RWR-2494', 'SLIP-2494',
        or a bare '2494' for either kind — or a UPC prefix / ALU substring.
        Bare digits can also start a UPC, so both are searched; a typed
        'RTV…' / 'SLIP…' searches that kind's numbers only. The document's own
        lines come first, then newest first.
        """
        q = self._clean_query(q)
        if q is None:
            return {'success': False, 'code': 'INVALID_INPUT',
                    'error': f'Search needs {SEARCH_MIN_LEN}-{SEARCH_MAX_LEN} characters'}
        conn = get_oracle_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Oracle unavailable'}
        try:
            cur = conn.cursor()
            found: Dict[tuple, Dict[str, Any]] = {}
            truncated = False

            def take(sql, binds, replace=True):
                nonlocal truncated
                cur.execute(sql, {**binds, 'lim': LINE_SEARCH_LIMIT})
                rows = _rows(cur)
                truncated = truncated or len(rows) >= LINE_SEARCH_LIMIT
                for r in rows:
                    c = self._convert_candidate(r)
                    key = (c['source'], c['line_id'])
                    if replace:
                        found[key] = c
                    else:
                        found.setdefault(key, c)

            doc = parse_doc_no(q)
            if doc is not None:
                source, store, no = doc
                if source in (None, 'rtv'):
                    take(TrackingQueries.RTV_LINES_FOR_NO, {'doc_no': no})
                if source in (None, 'slip'):
                    take(TrackingQueries.SLIP_LINES_FOR_NO,
                         {'doc_no': no, 'doc_store': store, 'hold_store': HOLD_STORE})
            # A typed document kind is never a UPC or an ALU fragment worth searching.
            if doc is None or doc[0] is None:
                cur.execute(TrackingQueries.ITEM_SIDS_MATCHING,
                            {**_search_binds(q), 'lim': ITEM_SEARCH_LIMIT})
                sids = [int(r[0]) for r in cur.fetchall()]
                if sids:
                    binds: Dict[str, Any] = {f's{i}': v for i, v in enumerate(sids)}
                    placeholders = ', '.join(f':s{i}' for i in range(len(sids)))
                    take(TrackingQueries.RTV_LINES_FOR_ITEMS.format(item_sids=placeholders),
                         binds, replace=False)
                    take(TrackingQueries.SLIP_LINES_FOR_ITEMS.format(item_sids=placeholders),
                         {**binds, 'hold_store': HOLD_STORE}, replace=False)

            def doc_match(c):
                return (doc is not None and c['doc_no'] == doc[2]
                        and doc[0] in (None, c['source'])
                        and (doc[1] is None or c['doc_store'] == doc[1]))

            # Two stable sorts: newest first, then the typed document's lines first.
            lines = sorted(found.values(), key=lambda c: c['doc_date'] or '', reverse=True)
            lines.sort(key=lambda c: not doc_match(c))
            if len(lines) > LINE_SEARCH_LIMIT:
                lines, truncated = lines[:LINE_SEARCH_LIMIT], True
            return {'success': True, 'lines': lines, 'truncated': truncated,
                    'hold_store': HOLD_STORE}
        except Exception:
            logger.exception('tracking_system search_convertible failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Search failed'}
        finally:
            conn.close()

    def convert_options(self) -> Dict[str, Any]:
        """The stores and salespeople a converted sale can be credited to."""
        conn = get_oracle_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Oracle unavailable'}
        try:
            cur = conn.cursor()
            cur.execute(TrackingQueries.STORES)
            stores = [r[0] for r in cur.fetchall()]
            cur.execute(TrackingQueries.EMPLOYEES)
            employees = [{'employee_sid': str(r['employee_sid']), 'username': r['username'],
                          'name': r['name'], 'base_store': r['base_store']} for r in _rows(cur)]
            return {'success': True, 'stores': stores, 'employees': employees}
        except Exception:
            logger.exception('tracking_system convert_options failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Load failed'}
        finally:
            conn.close()

    @staticmethod
    def _oracle_in(cur, sql: str, key: str, values: List[int]) -> List[Dict[str, Any]]:
        """Run `sql` with `{key}` expanded to bind placeholders, in chunks."""
        rows: List[Dict[str, Any]] = []
        for start in range(0, len(values), ORACLE_IN_CHUNK):
            chunk = values[start:start + ORACLE_IN_CHUNK]
            ph = ', '.join(f':v{i}' for i in range(len(chunk)))
            cur.execute(sql.format(**{key: ph}), {f'v{i}': v for i, v in enumerate(chunk)})
            rows.extend(_rows(cur))
        return rows

    def lookup_upcs(self, upcs: Any) -> Dict[str, Any]:
        """Excel import into In: resolve UPCs to Oracle items in one batch.

        Returns one entry per distinct requested UPC, in request order, with
        every matching item. Normally 0 or 1; three UPCs are on two items each
        locally, and the caller must not guess between them.
        """
        if not isinstance(upcs, list) or not upcs or len(upcs) > MAX_IMPORT_ROWS:
            return {'success': False, 'code': 'INVALID_INPUT',
                    'error': f'Send 1-{MAX_IMPORT_ROWS} UPCs'}
        wanted: List[int] = []
        for u in upcs:
            text = str(u).strip() if isinstance(u, (str, int)) and not isinstance(u, bool) else ''
            if not _ascii_digits(text) or len(text) > 15 or int(text) <= 0:
                return {'success': False, 'code': 'INVALID_INPUT',
                        'error': f'Not a UPC: {u!r}'}
            n = int(text)
            if n not in wanted:
                wanted.append(n)

        conn = get_oracle_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Oracle unavailable'}
        try:
            cur = conn.cursor()
            rows = self._oracle_in(cur, TrackingQueries.ITEMS_BY_UPCS, 'upcs', wanted)
            by_year: Dict[int, Dict[str, float]] = {}
            sids = [int(r['item_sid']) for r in rows]
            if sids:
                for y in self._oracle_in(cur, TrackingQueries.RECEIVED_BY_YEAR, 'sids', sids):
                    by_year.setdefault(int(y['item_sid']), {})[str(int(y['yr']))] = _f(y['qty']) or 0.0
        except Exception:
            logger.exception('tracking_system lookup_upcs failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Lookup failed'}
        finally:
            conn.close()

        by_upc: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            cand = self._in_candidate(r)
            cand['received_by_year'] = by_year.get(int(r['item_sid']), {})
            by_upc.setdefault(str(r['upc']), []).append(cand)
        return {'success': True,
                'results': [{'upc': str(n), 'matches': by_upc.get(str(n), [])} for n in wanted]}

    @staticmethod
    def _oracle_one(sql: str, binds: Dict[str, Any], cur) -> Optional[Dict[str, Any]]:
        cur.execute(sql, binds)
        rows = _rows(cur)
        return rows[0] if rows else None

    # ============================================================ In / Out

    _IN_COLS = ('id', 'item_sid', 'upc', 'alu', 'description', 'brand', 'department',
                'season', 'year', 'qty', 'entered_unit_cost', 'landed_unit_cost', 'updated_at')
    _OUT_COLS = ('id', 'line_id', 'bill_id', 'bill_no', 'bill_date', 'store', 'item_sid',
                 'upc', 'alu', 'description', 'brand', 'department', 'season', 'qty',
                 'oracle_revenue', 'entered_revenue', 'updated_at')

    @staticmethod
    def _serialise(row: Dict[str, Any]) -> Dict[str, Any]:
        out = {}
        for k, v in row.items():
            if k in _SID_KEYS and v is not None:
                v = str(v)
            elif isinstance(v, Decimal):
                v = float(v)
            elif hasattr(v, 'isoformat'):
                v = v.isoformat()
            out[k] = v
        return out

    def list_in(self) -> Dict[str, Any]:
        return self._list('tracking_in_items', self._IN_COLS,
                          'brand, alu, upc, year NULLS FIRST', self._in_row)

    def list_out(self) -> Dict[str, Any]:
        return self._list('tracking_out_lines', self._OUT_COLS,
                          'bill_date DESC, bill_no DESC, id DESC', self._out_row)

    _CONVERTED_COLS = ('id', 'source', 'line_id', 'doc_id', 'doc_no', 'doc_date', 'doc_store',
                       'doc_to_store', 'sale_date', 'store', 'employee_sid', 'employee_username',
                       'employee_name', 'item_sid', 'upc', 'alu', 'description', 'brand',
                       'department', 'season', 'qty', 'retail_price', 'retail_ex_vat',
                       'entered_revenue', 'updated_at')

    def list_converted(self) -> Dict[str, Any]:
        return self._list('tracking_converted_sales', self._CONVERTED_COLS,
                          'sale_date DESC, doc_no DESC, id DESC', self._converted_row)

    def _converted_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        r = self._serialise(row)
        r['doc_no'] = int(row['doc_no']) if row.get('doc_no') is not None else None
        r['bill'] = doc_label(r['source'], r['doc_no'], r['doc_store'])
        return r

    def _in_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        r = self._serialise(row)
        r['tracking_cost'] = round((r['entered_unit_cost'] - r['landed_unit_cost']) * r['qty'], 2)
        return r

    def _out_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        r = self._serialise(row)
        r['tracking_revenue'] = round(r['entered_revenue'] - r['oracle_revenue'], 2)
        return r

    def _list(self, table, cols, order, shape) -> Dict[str, Any]:
        conn = get_postgres_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Database unavailable'}
        try:
            with conn.cursor() as cur:
                cur.execute(f'SELECT {", ".join(cols)} FROM {table} ORDER BY {order}')
                rows = [shape(dict(zip(cols, r))) for r in cur.fetchall()]
            return {'success': True, 'rows': rows}
        except Exception:
            logger.exception('tracking_system list %s failed', table)
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Load failed'}
        finally:
            conn.close()

    def import_in(self, user_sid: int, items: Any) -> Dict[str, Any]:
        """Body rows: {item_sid, qty, entered_unit_cost, year?}. Item details and
        the landed cost are read from Oracle here, never taken from the client.
        `year` absent/null = all-time; otherwise the row is that year's cost."""
        if not isinstance(items, list) or not items or len(items) > MAX_IMPORT_ROWS:
            return {'success': False, 'code': 'INVALID_INPUT',
                    'error': f'Send 1-{MAX_IMPORT_ROWS} items'}
        errors, checked = [], []
        seen: Dict[tuple, int] = {}
        for i, it in enumerate(items):
            it = it if isinstance(it, dict) else {}
            sid, qty, cost = _sid(it.get('item_sid')), _number(it.get('qty')), _number(it.get('entered_unit_cost'))
            raw_year = it.get('year')
            year = None if raw_year in (None, '') else _year(raw_year)
            if sid is None:
                errors.append({'index': i, 'error': 'item_sid must be a SID string'}); continue
            if qty is None or qty <= 0:
                errors.append({'index': i, 'item_sid': str(sid), 'error': 'qty must be greater than 0'}); continue
            if cost is None or cost < 0:
                errors.append({'index': i, 'item_sid': str(sid), 'error': 'entered_unit_cost must be 0 or more'}); continue
            if raw_year not in (None, '') and year is None:
                errors.append({'index': i, 'item_sid': str(sid),
                               'error': f'year must be {YEAR_MIN}-{YEAR_MAX}'}); continue
            if (sid, year) in seen:
                # Two rows for one item and year would silently keep only the last.
                errors.append({'index': i, 'item_sid': str(sid),
                               'error': f'Same item and year as row {seen[(sid, year)] + 1}'}); continue
            seen[(sid, year)] = i
            checked.append((i, sid, qty, cost, year))

        ready = []
        if checked:
            ora = get_oracle_connection()
            if ora is None:
                return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Oracle unavailable'}
            try:
                rows = self._oracle_in(ora.cursor(), TrackingQueries.ITEMS_BY_SIDS, 'sids',
                                       list({sid for _, sid, _, _, _ in checked}))
            except Exception:
                logger.exception('tracking_system import_in Oracle read failed')
                return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Import failed'}
            finally:
                ora.close()
            by_sid = {int(r['item_sid']): r for r in rows}
            for i, sid, qty, cost, year in checked:
                row = by_sid.get(sid)
                if row is None:
                    errors.append({'index': i, 'item_sid': str(sid), 'error': 'Item not found in Oracle'}); continue
                cand = self._in_candidate(row)
                if cand['landed_unit_cost'] is None:
                    errors.append({'index': i, 'item_sid': str(sid), 'error': 'Item has no landed cost in Oracle'}); continue
                ready.append({**cand, 'qty': qty, 'entered_unit_cost': cost, 'year': year})
        errors.sort(key=lambda e: e['index'])

        if errors:
            # All or nothing: a partial import would leave the user guessing
            # which rows landed.
            return {'success': False, 'code': 'INVALID_INPUT', 'error': 'Some rows were rejected',
                    'errors': errors}
        return self._upsert('tracking_in_items', 'item_sid, (COALESCE(year, 0))', ('item_sid', 'year'),
                            ready, user_sid,
                            ('item_sid', 'upc', 'alu', 'description', 'brand', 'department',
                             'season', 'year', 'qty', 'entered_unit_cost', 'landed_unit_cost'))

    def import_out(self, user_sid: int, lines: Any) -> Dict[str, Any]:
        """Body rows: {line_id, entered_revenue}. The bill line is read from Oracle."""
        if not isinstance(lines, list) or not lines or len(lines) > MAX_IMPORT_ROWS:
            return {'success': False, 'code': 'INVALID_INPUT',
                    'error': f'Send 1-{MAX_IMPORT_ROWS} lines'}
        errors, ready = [], []
        seen_lines: Dict[int, int] = {}
        ora = get_oracle_connection()
        if ora is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Oracle unavailable'}
        try:
            cur = ora.cursor()
            for i, ln in enumerate(lines):
                ln = ln if isinstance(ln, dict) else {}
                lid, rev = _sid(ln.get('line_id')), _number(ln.get('entered_revenue'))
                if lid is None:
                    errors.append({'index': i, 'error': 'line_id must be a SID string'}); continue
                if rev is None:
                    errors.append({'index': i, 'line_id': str(lid), 'error': 'entered_revenue must be a number'}); continue
                if lid in seen_lines:
                    errors.append({'index': i, 'line_id': str(lid),
                                   'error': f'Same bill line as row {seen_lines[lid] + 1}'}); continue
                seen_lines[lid] = i
                row = self._oracle_one(TrackingQueries.LINE_BY_ID, {'line_id': lid}, cur)
                if row is None:
                    errors.append({'index': i, 'line_id': str(lid), 'error': 'Bill line not found in Oracle'}); continue
                ready.append({**self._out_candidate(row), 'entered_revenue': rev})
        except Exception:
            logger.exception('tracking_system import_out Oracle read failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Import failed'}
        finally:
            ora.close()

        if errors:
            return {'success': False, 'code': 'INVALID_INPUT', 'error': 'Some rows were rejected',
                    'errors': errors}
        return self._upsert('tracking_out_lines', 'line_id', ('line_id',), ready, user_sid,
                            ('line_id', 'bill_id', 'bill_no', 'bill_date', 'store', 'item_sid',
                             'upc', 'alu', 'description', 'brand', 'department', 'season',
                             'qty', 'oracle_revenue', 'entered_revenue'))

    _LINE_BY_ID = {'rtv': TrackingQueries.RTV_LINE_BY_ID, 'slip': TrackingQueries.SLIP_LINE_BY_ID}

    def import_converted(self, user_sid: int, lines: Any,
                         today: Optional[date] = None) -> Dict[str, Any]:
        """Body rows: {source 'rtv'|'slip', line_id, entered_revenue, store,
        employee_sid, sale_date}.

        Always the WHOLE line (the user's rule). The line, the store and the
        salesperson are all checked against Oracle here; nothing about them is
        taken from the client but the choice. A slip line must go INTO the
        hold store. `sale_date` defaults to the document's date when absent;
        it may not be in the future or before `CONVERTED_SALE_MIN_DATE`.
        Revenue is what was actually received, no VAT.
        """
        today = today or date.today()
        if not isinstance(lines, list) or not lines or len(lines) > MAX_IMPORT_ROWS:
            return {'success': False, 'code': 'INVALID_INPUT',
                    'error': f'Send 1-{MAX_IMPORT_ROWS} lines'}
        errors, ready = [], []
        seen: Dict[tuple, int] = {}
        ora = get_oracle_connection()
        if ora is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Oracle unavailable'}
        try:
            cur = ora.cursor()
            cur.execute(TrackingQueries.STORES)
            stores = {r[0] for r in cur.fetchall()}
            cur.execute(TrackingQueries.EMPLOYEES)
            employees = {int(r['employee_sid']): r for r in _rows(cur)}
            for i, ln in enumerate(lines):
                ln = ln if isinstance(ln, dict) else {}
                source = ln.get('source')
                lid, rev = _sid(ln.get('line_id')), _number(ln.get('entered_revenue'))
                store = ln.get('store').strip().upper() if isinstance(ln.get('store'), str) else None
                emp = _sid(ln.get('employee_sid'))
                raw_date = ln.get('sale_date')
                sale_date = None if raw_date in (None, '') else _date(raw_date)

                def bad(msg):
                    errors.append({'index': i, 'line_id': str(lid) if lid else None, 'error': msg})

                if source not in CONVERT_SOURCES:
                    bad("source must be 'rtv' or 'slip'"); continue
                if lid is None:
                    bad('line_id must be a SID string'); continue
                if rev is None or rev < 0:
                    bad('entered_revenue must be 0 or more'); continue
                if store not in stores:
                    bad('Pick a store'); continue
                if emp is None or emp not in employees:
                    bad('Pick an active salesperson'); continue
                if raw_date not in (None, '') and sale_date is None:
                    bad('sale_date must be yyyy-mm-dd'); continue
                if (source, lid) in seen:
                    bad(f'Same line as row {seen[(source, lid)] + 1}'); continue
                seen[(source, lid)] = i
                binds: Dict[str, Any] = {'line_id': lid}
                if source == 'slip':
                    binds['hold_store'] = HOLD_STORE
                row = self._oracle_one(self._LINE_BY_ID[source], binds, cur)
                if row is None:
                    bad('Return-to-supplier line not found in Oracle' if source == 'rtv'
                        else f'Transfer line into {HOLD_STORE} not found in Oracle'); continue
                cand = self._convert_candidate(row)
                sale_date = sale_date or _date(cand['doc_date'])
                if sale_date is None or sale_date > today or sale_date < CONVERTED_SALE_MIN_DATE:
                    bad(f'sale_date must be between {CONVERTED_SALE_MIN_DATE.isoformat()} and today')
                    continue
                e = employees[emp]
                ready.append({**cand, 'sale_date': sale_date, 'store': store, 'employee_sid': emp,
                              'employee_username': e['username'], 'employee_name': e['name'],
                              'entered_revenue': rev})
        except Exception:
            logger.exception('tracking_system import_converted Oracle read failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Import failed'}
        finally:
            ora.close()

        if errors:
            return {'success': False, 'code': 'INVALID_INPUT', 'error': 'Some rows were rejected',
                    'errors': errors}
        return self._upsert('tracking_converted_sales', 'source, line_id', ('source', 'line_id'),
                            ready, user_sid,
                            ('source', 'line_id', 'doc_id', 'doc_no', 'doc_date', 'doc_store',
                             'doc_to_store', 'sale_date', 'store', 'employee_sid',
                             'employee_username', 'employee_name', 'item_sid', 'upc', 'alu',
                             'description', 'brand', 'department', 'season', 'qty',
                             'retail_price', 'retail_ex_vat', 'entered_revenue'))

    @staticmethod
    def _upsert(table: str, conflict: str, key_cols: tuple, rows: List[Dict[str, Any]],
                user_sid: int, cols: tuple) -> Dict[str, Any]:
        """INSERT ... ON CONFLICT (`conflict`) DO UPDATE. `key_cols` are the
        columns that identify a row, left out of the update."""
        conn = get_postgres_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Database unavailable'}
        updates = ', '.join(f'{c} = EXCLUDED.{c}' for c in cols if c not in key_cols)
        sql = (f'INSERT INTO {table} ({", ".join(cols)}, created_by, updated_by) '
               f'VALUES ({", ".join(["%s"] * (len(cols) + 2))}) '
               f'ON CONFLICT ({conflict}) DO UPDATE SET {updates}, '
               f'updated_by = EXCLUDED.updated_by, updated_at = NOW() '
               f'RETURNING (xmax = 0) AS inserted')
        try:
            inserted = 0
            with conn.cursor() as cur:
                for r in rows:
                    vals = [int(r[c]) if c in _SID_KEYS and r.get(c) is not None else r.get(c)
                            for c in cols]
                    cur.execute(sql, vals + [user_sid, user_sid])
                    inserted += 1 if cur.fetchone()[0] else 0
            conn.commit()
            return {'success': True, 'inserted': inserted, 'updated': len(rows) - inserted}
        except Exception:
            conn.rollback()
            logger.exception('tracking_system upsert into %s failed', table)
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Save failed'}
        finally:
            conn.close()

    def delete(self, kind: str, row_id: int) -> Dict[str, Any]:
        table = {'in': 'tracking_in_items', 'out': 'tracking_out_lines',
                 'converted': 'tracking_converted_sales'}.get(kind)
        if table is None:
            return {'success': False, 'code': 'INVALID_INPUT', 'error': 'Unknown list'}
        conn = get_postgres_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Database unavailable'}
        try:
            with conn.cursor() as cur:
                cur.execute(f'DELETE FROM {table} WHERE id = %s', (row_id,))
                found = cur.rowcount > 0
            conn.commit()
            if not found:
                return {'success': False, 'code': 'NOT_FOUND', 'error': 'Row not found'}
            return {'success': True}
        except Exception:
            conn.rollback()
            logger.exception('tracking_system delete from %s failed', table)
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Delete failed'}
        finally:
            conn.close()

    # ================================================ Not in Retail Pro (1.3.0)
    # An item bought outside Retail Pro (In tab) and sold off the books on a
    # bill the system numbers (Out tab). Both live only here. The reconciled
    # custom report counts the item as received and its sales as sold; commission
    # counts the sales for the salesperson picked, like a converted sale.

    def _manual_lists(self, cur) -> Dict[str, Any]:
        cur.execute(TrackingQueries.BRANDS)
        brands = [{'vendor_code': r['vendor_code'], 'brand': r['brand']} for r in _rows(cur)]
        cur.execute(TrackingQueries.DEPARTMENTS)
        departments = [r[0] for r in cur.fetchall()]
        cur.execute(TrackingQueries.SEASONS)
        seasons = sorted({str(r[0]).strip().upper() for r in cur.fetchall()
                          if r[0] and _SEASON_RE.match(str(r[0]).strip().upper())},
                         key=lambda s: (-int(s[2:]), s[:2]))
        return {'brands': brands, 'departments': departments, 'seasons': seasons}

    def manual_options(self) -> Dict[str, Any]:
        """Pick lists for an item not in Retail Pro: brands (vendor code and
        name), department (DCS) codes and seasons, newest season first."""
        conn = get_oracle_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Oracle unavailable'}
        try:
            return {'success': True, **self._manual_lists(conn.cursor())}
        except Exception:
            logger.exception('tracking_system manual_options failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Load failed'}
        finally:
            conn.close()

    @staticmethod
    def _text(value: Any, limit: int) -> Optional[str]:
        """A trimmed string, '' and None → None. Raises ValueError past `limit`."""
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError
        value = value.strip()
        if len(value) > limit:
            raise ValueError
        return value or None

    def _clean_manual(self, body: Any, lists: Dict[str, Any], today: date) -> tuple:
        """Validate an item body → (fields, None) or (None, error)."""
        if not isinstance(body, dict):
            return None, 'Send an item'
        try:
            description = self._text(body.get('description'), 255)
            alu = self._text(body.get('alu'), 100)
        except ValueError:
            return None, 'Text too long'
        if not description:
            return None, 'Enter a description'
        brands = {b['vendor_code']: b['brand'] for b in lists['brands']}
        vendor_code = body.get('vendor_code')
        if vendor_code not in brands:
            return None, 'Pick a brand'
        department = body.get('department')
        if department not in lists['departments']:
            return None, 'Pick a department'
        season = body.get('season').strip().upper() if isinstance(body.get('season'), str) else ''
        if not _SEASON_RE.match(season):
            return None, 'Pick a season'
        raw_qty = body.get('qty')
        qty = _number(raw_qty)
        if qty is None or qty != qty.to_integral_value() or not 0 < qty <= MAX_MANUAL_QTY:
            return None, f'qty must be a whole number from 1 to {MAX_MANUAL_QTY}'
        cost = _number(body.get('unit_cost'))
        if cost is None or cost < 0:
            return None, 'unit_cost must be 0 or more'
        retail = None
        if body.get('retail_price') not in (None, ''):
            retail = _number(body.get('retail_price'))
            if retail is None or retail < 0:
                return None, 'retail_price must be 0 or more'
        received = _date(body.get('received_date'))
        if received is None or not MANUAL_MIN_DATE <= received <= today:
            return None, f'received_date must be between {MANUAL_MIN_DATE.isoformat()} and today'
        return {'alu': alu, 'description': description,
                'vendor_code': vendor_code, 'brand': brands[vendor_code],
                'department': department, 'season': season, 'qty': int(qty),
                'unit_cost': cost, 'retail_price': retail, 'received_date': received}, None

    def _manual_input(self, body: Any, today: Optional[date]) -> tuple:
        """Oracle's pick lists, then `_clean_manual` → (fields, error result)."""
        ora = get_oracle_connection()
        if ora is None:
            return None, {'success': False, 'code': 'SERVER_ERROR', 'error': 'Oracle unavailable'}
        try:
            lists = self._manual_lists(ora.cursor())
        except Exception:
            logger.exception('tracking_system manual item Oracle read failed')
            return None, {'success': False, 'code': 'SERVER_ERROR', 'error': 'Save failed'}
        finally:
            ora.close()
        fields, error = self._clean_manual(body, lists, today or date.today())
        if error:
            return None, {'success': False, 'code': 'INVALID_INPUT', 'error': error}
        return fields, None

    _MANUAL_COLS = ('id', 'upc', 'alu', 'description', 'vendor_code', 'brand', 'department',
                    'season', 'qty', 'unit_cost', 'retail_price', 'vat_perc', 'received_date',
                    'updated_at')
    # Not the UPC: the system generates it on create and it never changes.
    _MANUAL_WRITE = ('alu', 'description', 'vendor_code', 'brand', 'department', 'season',
                     'qty', 'unit_cost', 'retail_price', 'received_date')
    _SOLD = ('(SELECT COALESCE(SUM(l.qty), 0) FROM tracking_offbook_lines l '
             'WHERE l.item_id = m.id) AS sold_qty')

    def _manual_row(self, row: Dict[str, Any]) -> Dict[str, Any]:
        r = self._serialise(row)
        r['sold_qty'] = int(row.get('sold_qty') or 0)
        # Nothing of it is in Oracle, so its whole cost is tracking cost.
        r['tracking_cost'] = round(r['unit_cost'] * r['qty'], 2)
        return r

    def _manual_select(self, where: str = '') -> str:
        return (f'SELECT {", ".join("m." + c for c in self._MANUAL_COLS)}, {self._SOLD} '
                f'FROM tracking_manual_items m {where}')

    def list_manual(self) -> Dict[str, Any]:
        conn = get_postgres_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Database unavailable'}
        try:
            with conn.cursor() as cur:
                cur.execute(self._manual_select('ORDER BY m.received_date DESC, m.id DESC'))
                cols = self._MANUAL_COLS + ('sold_qty',)
                rows = [self._manual_row(dict(zip(cols, r))) for r in cur.fetchall()]
            return {'success': True, 'rows': rows}
        except Exception:
            logger.exception('tracking_system list_manual failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Load failed'}
        finally:
            conn.close()

    def create_manual(self, user_sid: int, body: Any,
                      today: Optional[date] = None) -> Dict[str, Any]:
        """Body: {description, vendor_code, department, season, qty, unit_cost,
        received_date, alu?, retail_price?}. The brand name is Retail Pro's,
        looked up from the vendor code. The UPC is generated from the new id
        ('M000012'); a `upc` in the body is ignored."""
        fields, error = self._manual_input(body, today)
        if error:
            return error
        conn = get_postgres_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Database unavailable'}
        cols = ('id', 'upc') + self._MANUAL_WRITE + ('vat_perc', 'created_by', 'updated_by')
        try:
            with conn.cursor() as cur:
                # The id first, so the UPC made from it goes in with the row.
                cur.execute("SELECT nextval(pg_get_serial_sequence('tracking_manual_items', 'id'))")
                new_id = int(cur.fetchone()[0])
                upc = manual_upc(new_id)
                cur.execute(f'INSERT INTO tracking_manual_items ({", ".join(cols)}) '
                            f'VALUES ({", ".join(["%s"] * len(cols))})',
                            [new_id, upc] + [fields[c] for c in self._MANUAL_WRITE]
                            + [DEFAULT_VAT_PERC, user_sid, user_sid])
            conn.commit()
            return {'success': True, 'id': new_id, 'upc': upc}
        except Exception:
            conn.rollback()
            logger.exception('tracking_system create_manual failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Save failed'}
        finally:
            conn.close()

    def update_manual(self, user_sid: int, item_id: int, body: Any,
                      today: Optional[date] = None) -> Dict[str, Any]:
        """Same body as `create_manual`. Once sold, qty may not drop below the
        units sold, nor the received date move past the first sale."""
        fields, error = self._manual_input(body, today)
        if error:
            return error
        conn = get_postgres_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Database unavailable'}
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT id FROM tracking_manual_items WHERE id = %s FOR UPDATE',
                            (item_id,))
                if cur.fetchone() is None:
                    conn.rollback()
                    return {'success': False, 'code': 'NOT_FOUND', 'error': 'Item not found'}
                cur.execute('SELECT COALESCE(SUM(l.qty), 0), MIN(b.sale_date) '
                            'FROM tracking_offbook_lines l '
                            'JOIN tracking_offbook_bills b ON b.id = l.bill_id '
                            'WHERE l.item_id = %s', (item_id,))
                sold, first_sale = cur.fetchone()
                if fields['qty'] < int(sold or 0):
                    conn.rollback()
                    return {'success': False, 'code': 'INVALID_INPUT',
                            'error': f'{int(sold)} units are already sold'}
                if first_sale is not None and fields['received_date'] > first_sale:
                    conn.rollback()
                    return {'success': False, 'code': 'INVALID_INPUT',
                            'error': f'It was first sold on {first_sale.isoformat()}'}
                sets = ', '.join(f'{c} = %s' for c in self._MANUAL_WRITE)
                cur.execute(f'UPDATE tracking_manual_items SET {sets}, updated_by = %s, '
                            f'updated_at = NOW() WHERE id = %s',
                            [fields[c] for c in self._MANUAL_WRITE] + [user_sid, item_id])
            conn.commit()
            return {'success': True, 'id': item_id, 'upc': manual_upc(item_id)}
        except Exception:
            conn.rollback()
            logger.exception('tracking_system update_manual failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Save failed'}
        finally:
            conn.close()

    def delete_manual(self, item_id: int) -> Dict[str, Any]:
        """Refused once the item has been sold: delete its sales first."""
        conn = get_postgres_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Database unavailable'}
        try:
            with conn.cursor() as cur:
                cur.execute('SELECT 1 FROM tracking_offbook_lines WHERE item_id = %s LIMIT 1',
                            (item_id,))
                if cur.fetchone() is not None:
                    conn.rollback()
                    return {'success': False, 'code': 'IN_USE',
                            'error': 'This item has off-book sales. Delete them first.'}
                cur.execute('DELETE FROM tracking_manual_items WHERE id = %s', (item_id,))
                found = cur.rowcount > 0
            conn.commit()
            if not found:
                return {'success': False, 'code': 'NOT_FOUND', 'error': 'Row not found'}
            return {'success': True}
        except Exception:
            conn.rollback()
            logger.exception('tracking_system delete_manual failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Delete failed'}
        finally:
            conn.close()

    def search_offbook(self, q: Optional[str]) -> Dict[str, Any]:
        """Items not in Retail Pro to sell: 'M000012', 'M12' or a bare 12 is
        item 12; any text also matches UPC, ALU, description or brand. Only
        items with units left come back."""
        q = self._clean_query(q)
        if q is None:
            return {'success': False, 'code': 'INVALID_INPUT',
                    'error': f'Search needs {SEARCH_MIN_LEN}-{SEARCH_MAX_LEN} characters'}
        m = _MANUAL_UPC_RE.match(q)
        like = '%' + q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
        conn = get_postgres_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Database unavailable'}
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f'SELECT * FROM ({self._manual_select()}) x '
                    'WHERE x.sold_qty < x.qty AND (x.id = %s OR x.upc ILIKE %s OR x.alu ILIKE %s '
                    'OR x.description ILIKE %s OR x.brand ILIKE %s) '
                    'ORDER BY (x.id = %s) DESC, x.received_date DESC, x.id DESC LIMIT %s',
                    [int(m.group(1)) if m else None, like, like, like, like,
                     int(m.group(1)) if m else None, ITEM_SEARCH_LIMIT])
                cols = self._MANUAL_COLS + ('sold_qty',)
                items = [self._manual_row(dict(zip(cols, r))) for r in cur.fetchall()]
            return {'success': True, 'items': items,
                    'truncated': len(items) >= ITEM_SEARCH_LIMIT}
        except Exception:
            logger.exception('tracking_system search_offbook failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Search failed'}
        finally:
            conn.close()

    def create_offbook_bill(self, user_sid: int, body: Any,
                            today: Optional[date] = None) -> Dict[str, Any]:
        """Body: {store, employee_sid, sale_date?, lines: [{item_id, qty,
        entered_revenue}]}. One bill, numbered by the system ('OFF-5'). The
        store and salesperson are checked against Oracle, as for a converted
        sale. `sale_date` defaults to today, and may not be before any of its
        items was received. Revenue is what was received, no VAT. All or
        nothing; units are checked against what is left under a row lock, so
        two people cannot sell the last unit twice."""
        today = today or date.today()
        body = body if isinstance(body, dict) else {}
        lines = body.get('lines')
        if not isinstance(lines, list) or not lines or len(lines) > MAX_BILL_LINES:
            return {'success': False, 'code': 'INVALID_INPUT',
                    'error': f'Send 1-{MAX_BILL_LINES} lines'}
        store = body.get('store').strip().upper() if isinstance(body.get('store'), str) else None
        emp = _sid(body.get('employee_sid'))
        raw_date = body.get('sale_date')
        sale_date = today if raw_date in (None, '') else _date(raw_date)
        if sale_date is None or not MANUAL_MIN_DATE <= sale_date <= today:
            return {'success': False, 'code': 'INVALID_INPUT',
                    'error': f'sale_date must be between {MANUAL_MIN_DATE.isoformat()} and today'}

        errors, wanted = [], []
        seen: Dict[int, int] = {}
        for i, ln in enumerate(lines):
            ln = ln if isinstance(ln, dict) else {}
            item_id, qty, rev = _sid(ln.get('item_id')), _number(ln.get('qty')), _number(ln.get('entered_revenue'))
            if item_id is None:
                errors.append({'index': i, 'error': 'item_id is required'}); continue
            if qty is None or qty != qty.to_integral_value() or not 0 < qty <= MAX_MANUAL_QTY:
                errors.append({'index': i, 'error': 'qty must be a whole number, 1 or more'}); continue
            if rev is None or rev < 0:
                errors.append({'index': i, 'error': 'entered_revenue must be 0 or more'}); continue
            if item_id in seen:
                errors.append({'index': i, 'error': f'Same item as row {seen[item_id] + 1}'}); continue
            seen[item_id] = i
            wanted.append((i, item_id, int(qty), rev))
        if errors:
            return {'success': False, 'code': 'INVALID_INPUT', 'error': 'Some rows were rejected',
                    'errors': errors}

        ora = get_oracle_connection()
        if ora is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Oracle unavailable'}
        try:
            cur = ora.cursor()
            cur.execute(TrackingQueries.STORES)
            stores = {r[0] for r in cur.fetchall()}
            cur.execute(TrackingQueries.EMPLOYEES)
            employees = {int(r['employee_sid']): r for r in _rows(cur)}
        except Exception:
            logger.exception('tracking_system create_offbook_bill Oracle read failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Save failed'}
        finally:
            ora.close()
        if store not in stores:
            return {'success': False, 'code': 'INVALID_INPUT', 'error': 'Pick a store'}
        if emp is None or emp not in employees:
            return {'success': False, 'code': 'INVALID_INPUT', 'error': 'Pick an active salesperson'}
        e = employees[emp]

        conn = get_postgres_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Database unavailable'}
        try:
            with conn.cursor() as cur:
                ids = sorted(seen)
                # Lock in id order, so two saves wait on each other, never deadlock.
                cur.execute('SELECT id, qty, received_date FROM tracking_manual_items '
                            'WHERE id = ANY(%s) ORDER BY id FOR UPDATE', (ids,))
                items = {int(r[0]): (int(r[1]), r[2]) for r in cur.fetchall()}
                cur.execute('SELECT item_id, SUM(qty) FROM tracking_offbook_lines '
                            'WHERE item_id = ANY(%s) GROUP BY item_id', (ids,))
                sold = {int(r[0]): int(r[1]) for r in cur.fetchall()}
                for i, item_id, qty, _ in wanted:
                    if item_id not in items:
                        errors.append({'index': i, 'error': 'Item not found'}); continue
                    have, received = items[item_id]
                    left = have - sold.get(item_id, 0)
                    if qty > left:
                        errors.append({'index': i, 'error': f'Only {left} left of {manual_upc(item_id)}'})
                        continue
                    if sale_date < received:
                        errors.append({'index': i, 'error':
                                       f'{manual_upc(item_id)} was received on {received.isoformat()}'})
                if errors:
                    conn.rollback()
                    return {'success': False, 'code': 'INVALID_INPUT',
                            'error': 'Some rows were rejected', 'errors': errors}
                cur.execute('INSERT INTO tracking_offbook_bills (sale_date, store, employee_sid, '
                            'employee_username, employee_name, created_by) '
                            'VALUES (%s, %s, %s, %s, %s, %s) RETURNING id',
                            (sale_date, store, emp, e['username'], e['name'], user_sid))
                bill_id = cur.fetchone()[0]
                for _, item_id, qty, rev in wanted:
                    cur.execute('INSERT INTO tracking_offbook_lines (bill_id, item_id, qty, '
                                'entered_revenue, created_by) VALUES (%s, %s, %s, %s, %s)',
                                (bill_id, item_id, qty, rev, user_sid))
            conn.commit()
            return {'success': True, 'bill_id': int(bill_id), 'bill': offbook_bill(bill_id),
                    'lines': len(wanted)}
        except Exception:
            conn.rollback()
            logger.exception('tracking_system create_offbook_bill failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Save failed'}
        finally:
            conn.close()

    _OFFBOOK_COLS = ('id', 'bill_id', 'sale_date', 'store', 'employee_sid', 'employee_username',
                     'employee_name', 'item_id', 'upc', 'alu', 'description', 'brand',
                     'department', 'season', 'qty', 'entered_revenue', 'retail_price', 'vat_perc',
                     'created_at')

    def list_offbook(self) -> Dict[str, Any]:
        """Every off-book sale line, newest bill first. `retail_ex_vat` is the
        line's tag value ex VAT, None when the item has no tag price."""
        conn = get_postgres_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Database unavailable'}
        try:
            with conn.cursor() as cur:
                cur.execute(
                    'SELECT l.id, b.id, b.sale_date, b.store, b.employee_sid, b.employee_username, '
                    'b.employee_name, i.id, i.upc, i.alu, i.description, i.brand, i.department, '
                    'i.season, l.qty, l.entered_revenue, i.retail_price, i.vat_perc, l.created_at '
                    'FROM tracking_offbook_lines l '
                    'JOIN tracking_offbook_bills b ON b.id = l.bill_id '
                    'JOIN tracking_manual_items i ON i.id = l.item_id '
                    'ORDER BY b.sale_date DESC, b.id DESC, l.id')
                rows = []
                for r in cur.fetchall():
                    row = dict(zip(self._OFFBOOK_COLS, r))
                    unit = self._unit_ex_vat(row.pop('retail_price'), row.pop('vat_perc'))
                    out = self._serialise(row)
                    out['bill'] = offbook_bill(row['bill_id'])
                    out['retail_ex_vat'] = None if unit is None else round(unit * int(row['qty']), 2)
                    rows.append(out)
            return {'success': True, 'rows': rows}
        except Exception:
            logger.exception('tracking_system list_offbook failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Load failed'}
        finally:
            conn.close()

    def delete_offbook_line(self, line_id: int) -> Dict[str, Any]:
        """Delete one line; a bill left with none goes too (its number is not reused)."""
        conn = get_postgres_connection()
        if conn is None:
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Database unavailable'}
        try:
            with conn.cursor() as cur:
                cur.execute('DELETE FROM tracking_offbook_lines WHERE id = %s RETURNING bill_id',
                            (line_id,))
                hit = cur.fetchone()
                if hit is None:
                    conn.rollback()
                    return {'success': False, 'code': 'NOT_FOUND', 'error': 'Row not found'}
                cur.execute('DELETE FROM tracking_offbook_bills b WHERE b.id = %s AND NOT EXISTS '
                            '(SELECT 1 FROM tracking_offbook_lines l WHERE l.bill_id = b.id)',
                            (hit[0],))
            conn.commit()
            return {'success': True}
        except Exception:
            conn.rollback()
            logger.exception('tracking_system delete_offbook_line failed')
            return {'success': False, 'code': 'SERVER_ERROR', 'error': 'Delete failed'}
        finally:
            conn.close()
