"""
Oracle data access for the account_payable module.

v3.0.0: the ledger replay moved to `calculation.py` (pure, run only by
Calculate). This layer only reads Oracle:

- `fetch_ledger_events` — every Charge doc of customers active in the
  last 24 months (bills, payments, returns), in posting order.
- `get_bill_items` — DOCUMENT_ITEM rows for a list of docs; item_type 1
  for bills' sold lines, 2 for return docs' returned lines.
- `get_charge_payments` / `get_payment_meta` — payment receipts.
- `get_tender_breakdowns` — every tender leg of a list of payment docs.
- `count_ledger_docs_since` — docs posted after the last Calculate.

Every loader takes `strict`. With `strict=False` (reads) a connection or
query failure returns an empty result, as before. With `strict=True`
(Calculate) it raises `OracleLoadError`, so a run never computes from a
partial load.

IN lists are bound as :s0, :s1, ... and sent in chunks of
`IN_CHUNK_SIZE` (Oracle refuses more than 1000 expressions in a list).
"""
from typing import Any, Dict, List, Optional, Set

from app.core.database import get_oracle_connection
from .queries import AccountPayableQueries

IN_CHUNK_SIZE = 900


class OracleLoadError(RuntimeError):
    """An Oracle read failed during a strict (Calculate) load."""


def _chunks(seq: List[str], size: int = IN_CHUNK_SIZE):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _require_digits(values: List[str], what: str) -> None:
    for s in values:
        if not str(s).isdigit():
            raise ValueError(f'{what} must be numeric strings; got {s!r}')


class AccountPayableRepository:
    """Oracle read layer for the account_payable module."""

    def __init__(self, queries: Optional[AccountPayableQueries] = None):
        self.queries = queries or AccountPayableQueries()

    # ------------------------------------------------------------------
    # Shared runner
    # ------------------------------------------------------------------
    def _query(
        self, sql: str, binds: Optional[Dict[str, Any]], *, what: str,
        strict: bool, one: bool = False,
    ) -> Optional[List[Dict[str, Any]]]:
        """Run one query. Returns rows as lower-case-keyed dicts, or None
        on failure when not strict."""
        conn = get_oracle_connection()
        if not conn:
            if strict:
                raise OracleLoadError(f'{what}: no Oracle connection')
            return None
        try:
            with conn.cursor() as cursor:
                cursor.execute(sql, binds or {})
                rows = [cursor.fetchone()] if one else cursor.fetchall()
                columns = [d[0].lower() for d in cursor.description]
        except Exception as e:
            print(f'ERROR querying AP {what}: {e}')
            if strict:
                raise OracleLoadError(f'{what}: {e}') from e
            return None
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return [dict(zip(columns, r)) for r in rows if r is not None]

    def _query_in(
        self, sql_template: str, sids: List[str], extra_binds: Dict[str, Any],
        *, what: str, strict: bool,
    ) -> Optional[List[Dict[str, Any]]]:
        """Run an IN-list query in chunks; None if any chunk fails (non-strict)."""
        out: List[Dict[str, Any]] = []
        for chunk in _chunks([str(s) for s in sids]):
            binds = {f's{i}': s for i, s in enumerate(chunk)}
            sql = sql_template.format(bind_list=', '.join(f':{k}' for k in binds))
            rows = self._query(sql, {**binds, **extra_binds}, what=what, strict=strict)
            if rows is None:
                return None
            out.extend(rows)
        return out

    # ------------------------------------------------------------------
    # Ledger
    # ------------------------------------------------------------------
    def fetch_ledger_events(
        self, strict: bool = False, kept_returns: Optional[Set[str]] = None,
    ) -> List[Dict[str, Any]]:
        """ORACLE_ALL_CHARGE_LEDGER rows, with returns and exchanges against
        a bill folded in (3.3.0 — returned items leave their bill, an
        exchange's new items are a bill of their own; see
        `calculation.fold_returns`). SIDs are stringified (18-digit
        Oracle SIDs exceed float precision)."""
        from . import calculation as calc
        rows = self._query(
            self.queries.ORACLE_ALL_CHARGE_LEDGER, None, what='ledger', strict=strict,
        )
        out: List[Dict[str, Any]] = []
        for row in rows or []:
            for k in ('customer_sid', 'doc_sid', 'ref_sale_sid', 'doc_no'):
                if row.get(k) is not None:
                    row[k] = str(row[k])
            row['account_funded'] = int(row.get('account_funded') or 0)
            out.append(row)
        if not out:
            return out
        return calc.fold_returns(out, self.get_ref_linked_docs(strict=strict),
                                 kept_returns=kept_returns)

    def get_ref_linked_docs(self, strict: bool = False) -> List[Dict[str, Any]]:
        """Posted docs whose REF_SALE_SID is a charge bill (returns and
        exchanges): {doc_sid, doc_no, ..., ref_sale_sid, account_net,
        charge_legs, return_lines, charge_net, returned_value, sold_value,
        other_tenders}."""
        rows = self._query(
            self.queries.ORACLE_REF_LINKED_DOCS, None, what='ref-linked docs', strict=strict,
        )
        out: List[Dict[str, Any]] = []
        for row in rows or []:
            for k in ('customer_sid', 'doc_sid', 'ref_sale_sid', 'doc_no'):
                if row.get(k) is not None:
                    row[k] = str(row[k])
            for k in ('account_net', 'charge_legs', 'return_lines', 'charge_net',
                      'returned_value', 'sold_value', 'other_tenders'):
                row[k] = int(row.get(k) or 0)
            out.append(row)
        return out

    def count_ledger_docs_since(self, since: Any) -> Optional[int]:
        """Ledger docs posted after `since` (a datetime). None on failure."""
        if since is None:
            return None
        rows = self._query(
            self.queries.ORACLE_LEDGER_DOCS_SINCE, {'since': since},
            what='ledger docs since', strict=False,
        )
        if not rows:
            return None
        return int(rows[0].get('n') or 0)

    # ------------------------------------------------------------------
    # Line items
    # ------------------------------------------------------------------
    def get_bill_items(
        self, bill_sids: List[str], item_type: int = 1, strict: bool = False,
    ) -> List[Dict[str, Any]]:
        """DOCUMENT_ITEM rows for the given docs.

        `item_type` 1 = sold lines (bills), 2 = returned lines (return
        docs; qty and revenue come back negative). `bill_sid` on each row
        is the doc's own SID.

        Keys: bill_sid, sale_id, upc, description, qty, vendor_code,
        is_jewelry, category, department, discount_rate, revenue_with_vat,
        employee_sid, employee_code, employee_name, employee_store_code.
        """
        if not bill_sids:
            return []
        _require_digits(bill_sids, 'bill_sids')
        if item_type not in (1, 2):
            raise ValueError(f'item_type must be 1 or 2; got {item_type!r}')
        rows = self._query_in(
            self.queries.ORACLE_BILL_ITEMS_BY_SID, list(bill_sids),
            {'item_type': item_type}, what='bill items', strict=strict,
        )
        out: List[Dict[str, Any]] = []
        for row in rows or []:
            row['bill_sid'] = str(row['bill_sid'])
            row['sale_id'] = str(row['sale_id']) if row.get('sale_id') is not None else None
            row['employee_sid'] = (
                str(row['employee_sid']) if row.get('employee_sid') is not None else None
            )
            # Matches `payable_bill_rates.upc` (commission strips on insert).
            row['upc'] = str(row['upc']).strip() if row.get('upc') is not None else None
            out.append(row)
        return out

    # ------------------------------------------------------------------
    # Payment receipts
    # ------------------------------------------------------------------
    def get_charge_payments(self, strict: bool = False) -> List[Dict[str, Any]]:
        """Charge payment receipts (receipt_type 0, negative Charge), one row
        per doc with the summed magnitude. Same customer scope as the ledger
        (charge bill in the last 24 months), payments of any age."""
        rows = self._query(
            self.queries.ORACLE_CHARGE_PAYMENTS, None, what='charge payments', strict=strict,
        )
        out: List[Dict[str, Any]] = []
        for row in rows or []:
            row['payment_doc_sid'] = str(row['payment_doc_sid'])
            for k in ('payment_doc_no', 'customer_sid', 'ref_sale_sid'):
                row[k] = str(row[k]) if row.get(k) is not None else None
            row['amount'] = int(row.get('amount') or 0)
            out.append(row)
        return out

    def get_payment_meta(self, payment_doc_sid: str) -> Optional[Dict[str, Any]]:
        """One payment's metadata (amount = summed Charge magnitude), or None."""
        if not str(payment_doc_sid).isdigit():
            raise ValueError(f'payment_doc_sid must be numeric; got {payment_doc_sid!r}')
        rows = self._query(
            self.queries.ORACLE_PAYMENT_BY_SID, {'payment_doc_sid': str(payment_doc_sid)},
            what='payment meta', strict=False, one=True,
        )
        if not rows:
            return None
        meta = rows[0]
        meta['doc_sid'] = str(meta['doc_sid'])
        for k in ('doc_no', 'customer_sid', 'ref_sale_sid'):
            meta[k] = str(meta[k]) if meta.get(k) is not None else None
        meta['amount'] = int(meta.get('amount') or 0)
        return meta

    # ------------------------------------------------------------------
    # CR #72 — tender breakdown per payment doc
    # ------------------------------------------------------------------
    def get_tender_breakdowns(
        self, payment_doc_sids: List[str], strict: bool = False,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """{payment_doc_sid: [{tender_sid, tender_name, amount}]} — every
        tender leg, signed (Charge legs negative)."""
        if not payment_doc_sids:
            return {}
        _require_digits(payment_doc_sids, 'payment_doc_sids')
        rows = self._query_in(
            self.queries.ORACLE_TENDER_BREAKDOWN_BY_SIDS, list(payment_doc_sids), {},
            what='tender breakdown', strict=strict,
        )
        out: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows or []:
            out.setdefault(str(row['payment_doc_sid']), []).append({
                'tender_sid':  str(row['tender_sid']),
                'tender_name': row['tender_name'],
                'amount':      int(row.get('amount') or 0),
            })
        return out
