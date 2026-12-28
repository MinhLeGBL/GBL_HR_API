"""
Oracle + PostgreSQL SQL queries for the account_payable module (CR #60).

The Oracle side reuses the Charge-tender ledger pull from
`CommissionRepository.get_unpaid_bill_amounts` but unscoped (running
balance, not month-scoped) and with extra columns the AP UI needs
(`doc_store_code`, `notes_lostdoc`, joined `customer_name`). The
allocation logic itself only auto-applies REF_SALE_SID matches and
manual `payable_reconciliations` rows — FIFO was removed in v2.0.0
after evidence of mis-allocation against payment notes.

The PostgreSQL side reads/writes:
- `payable_reconciliations` — manual payment→bill linkages
- `payable_item_custom_rates` — per-item release-rate overrides
"""


class AccountPayableQueries:
    """Container for account-payable SQL queries.

    Each query is a placeholder for now; implementation tasks will fill
    them in. Kept as a class for parity with other modules
    (`CommissionQueries`, `HandCarryQueries`).
    """

    # Postgres DDL — `payable_reconciliations` linkage table.
    # Created idempotently from `init_database()`.
    #
    # CR #72 — `tender_category` discriminates the slice of the payment's
    # tender legs this allocation draws from. 'cash_card' (real money in)
    # releases commission via CR #66; 'gift_certificate' clears the bill
    # but contributes 0 to release (boss-approved discount).
    # The UNIQUE key includes `tender_category` so the operator can target
    # the same bill from BOTH categories on a split-tender payment.
    CREATE_RECONCILIATIONS_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_reconciliations (
            id              BIGSERIAL PRIMARY KEY,
            payment_doc_sid VARCHAR(40) NOT NULL,
            bill_sid        VARCHAR(40) NOT NULL,
            amount_applied  BIGINT NOT NULL,
            tender_category VARCHAR(20) NOT NULL DEFAULT 'cash_card',
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            created_by      INT REFERENCES users(sid),
            UNIQUE (payment_doc_sid, bill_sid, tender_category)
        )
    """
    CREATE_RECONCILIATIONS_BILL_INDEX = """
        CREATE INDEX IF NOT EXISTS idx_payable_recon_bill
            ON payable_reconciliations(bill_sid)
    """
    CREATE_RECONCILIATIONS_PAYMENT_INDEX = """
        CREATE INDEX IF NOT EXISTS idx_payable_recon_payment
            ON payable_reconciliations(payment_doc_sid)
    """

    # CR #72 — migration for tables created before the column existed.
    # Idempotent: ADD COLUMN IF NOT EXISTS + DROP/ADD constraint pair.
    # The DROP targets the auto-generated PG name for the old 2-col UNIQUE.
    ADD_RECONCILIATIONS_TENDER_CATEGORY_COLUMN = """
        ALTER TABLE payable_reconciliations
            ADD COLUMN IF NOT EXISTS tender_category
                VARCHAR(20) NOT NULL DEFAULT 'cash_card'
    """
    DROP_RECONCILIATIONS_OLD_UNIQUE = """
        ALTER TABLE payable_reconciliations
            DROP CONSTRAINT IF EXISTS
                payable_reconciliations_payment_doc_sid_bill_sid_key
    """
    ADD_RECONCILIATIONS_TENDER_UNIQUE = """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'payable_reconciliations_payment_bill_tender_key'
            ) THEN
                ALTER TABLE payable_reconciliations
                    ADD CONSTRAINT payable_reconciliations_payment_bill_tender_key
                        UNIQUE (payment_doc_sid, bill_sid, tender_category);
            END IF;
        END
        $$
    """

    # CR #70 — `payable_payment_remakes` history table. Each tag inserts a
    # new row with `untagged_at NULL`; untag UPDATEs the active row to set
    # `untagged_at` so the tag's history is preserved for finance audit.
    #
    # Active tag for a payment = the most-recent row where
    # `untagged_at IS NULL`. The partial index speeds up active-tag lookups
    # (the common read path); full table scans only happen for audit
    # queries that want the full history.
    CREATE_PAYMENT_REMAKES_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_payment_remakes (
            id              BIGSERIAL    PRIMARY KEY,
            payment_doc_sid VARCHAR(40)  NOT NULL,
            tagged_at       TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
            tagged_by       VARCHAR(255) NOT NULL,
            untagged_at     TIMESTAMPTZ  NULL,
            untagged_by     VARCHAR(255) NULL
        )
    """
    # 3.7.0 — returns a person marked "returned after the bill was paid"
    # (user, 2026-12-23: by default a returned item leaves its bill — the
    # latest status — but a known late return can be kept on the bill by
    # hand). The bill keeps the item's value; the money is the customer's.
    CREATE_RETURN_OVERRIDES_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_return_overrides (
            return_doc_sid  VARCHAR(40)  PRIMARY KEY,
            bill_sid        VARCHAR(40)  NOT NULL,
            reason          TEXT         NOT NULL,
            set_by          VARCHAR(255) NOT NULL,
            set_at          TIMESTAMPTZ  NOT NULL DEFAULT NOW()
        )
    """
    CREATE_PAYMENT_REMAKES_ACTIVE_INDEX = """
        CREATE INDEX IF NOT EXISTS idx_payable_payment_remakes_active
            ON payable_payment_remakes(payment_doc_sid)
            WHERE untagged_at IS NULL
    """

    # CR #69 — per-item allocation rows. Each reconciliation may have zero
    # rows (proportional mode — split paid amount across bill items by
    # revenue weight) or one+ rows (priority mode — assign to specific
    # items in click order). `amount_assigned` is the result of the
    # priority-fill algorithm computed at write time so commission release
    # doesn't need to recompute.
    #
    # `reconciliation_id` FKs `payable_reconciliations.id` (the field is
    # named `id` historically, not `reconciliation_id` as the CR spec
    # writes — the FK works either way).
    # ON DELETE CASCADE: when the parent reconciliation is dropped (via
    # reconcile's "edit" path or an unmatch), item rows go with it.
    CREATE_RECONCILIATION_ITEMS_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_reconciliation_items (
            reconciliation_id BIGINT       NOT NULL
                              REFERENCES payable_reconciliations(id)
                              ON DELETE CASCADE,
            upc               VARCHAR(50)  NOT NULL,
            order_index       INTEGER      NOT NULL,
            amount_assigned   BIGINT       NOT NULL CHECK (amount_assigned >= 0),
            PRIMARY KEY (reconciliation_id, upc)
        )
    """
    CREATE_RECONCILIATION_ITEMS_UPC_INDEX = """
        CREATE INDEX IF NOT EXISTS idx_payable_reco_items_upc
            ON payable_reconciliation_items(upc)
    """

    # ────────────────────────────────────────────────────────────────────
    # Oracle — Charge-tender ledger for AP (unscoped, running balance).
    # ────────────────────────────────────────────────────────────────────
    # Reuses the same chronological-event shape as commission's
    # ORACLE_UNPAID_BILLS_BY_MONTH, but with:
    # - No target-month filter (returns the full ledger so AP can compute
    #   the current running balance for every customer).
    # - 24-month activity cutoff on the customer set: any customer who has
    #   placed at least one Charge bill in the past 24 months. Captures
    #   real open AR without scanning the entire Oracle history; older
    #   bills from inactive customers are effectively bad debt.
    # - Joined `customer_name` (CUSTOMER.FIRST_NAME, trimmed — Vietnamese
    #   last-first convention puts the full name in FIRST_NAME; see
    #   crm/queries.py for the same convention).
    # - `doc_store_code` and `notes_lostdoc` so the AP service can surface
    #   them for the Bills tab and the payments queue without a second query.
    #
    # Ordering: by customer + invc_post_date + doc_no so the per-customer
    # ledger replay can run in a single pass.
    #
    # CR #71: `SUM(t.amount)` + `GROUP BY` collapses split-tender docs into
    # ONE event per `doc_sid`. Real-world payments routinely have multiple
    # `Charge` tender rows (e.g. payment doc 1088: -190M from MC + -42.5M
    # from Gift Certificate, summing to -232.5M). Without aggregation, the
    # replay sees these as TWO separate payment events with the same
    # `doc_sid`, and Pass 2 (manual) re-applies the operator's
    # `payable_reconciliations` row once per event — double-counting the
    # allocation. Match the aggregation pattern used by
    # `ORACLE_PAYMENT_BY_SID` and `ORACLE_CHARGE_PAYMENTS`.
    ORACLE_ALL_CHARGE_LEDGER = """
        WITH active_customers AS (
            SELECT DISTINCT d.bt_cuid AS customer_sid
            FROM rps.document d
            JOIN rps.tender t ON t.doc_sid = d.sid
                              AND t.tender_name = 'Charge'
                              AND t.amount > 0
            WHERE d.status = 4
              AND d.invc_post_date >= ADD_MONTHS(SYSDATE, -24)
        )
        SELECT
            d.bt_cuid                                AS customer_sid,
            TRIM(c.first_name)                       AS customer_name,
            d.sid                                    AS doc_sid,
            d.doc_no                                 AS doc_no,
            d.store_code                             AS doc_store_code,
            SUM(t.amount)                            AS charge_amount,
            d.invc_post_date                         AS post_date,
            d.ref_sale_sid                           AS ref_sale_sid,
            d.receipt_type                           AS receipt_type,
            d.sale_total_amt                         AS sale_total_amt,
            d.notes_lostdoc                          AS notes_lostdoc,
            TO_CHAR(d.invc_post_date, 'YYYY-MM-DD')  AS post_date_str,
            TO_CHAR(d.invc_post_date, 'YYYY-MM')     AS post_month,
            -- 3.2.0: how much of a payment came out of the customer's
            -- account (Payment on Account, positive leg) — part of it may be
            -- a return credit already counted on its bill.
            (SELECT NVL(SUM(p.amount), 0) FROM rps.tender p
              WHERE p.doc_sid = d.sid AND p.tender_name = 'Payment on Account'
                AND p.amount > 0)                    AS account_funded
        FROM rps.document d
        JOIN rps.tender t ON t.doc_sid = d.sid
                          AND t.tender_name = 'Charge'
        JOIN active_customers ac ON ac.customer_sid = d.bt_cuid
        LEFT JOIN rps.customer c ON c.sid = d.bt_cuid
        WHERE d.status = 4
        GROUP BY d.bt_cuid, TRIM(c.first_name), d.sid, d.doc_no,
                 d.store_code, d.invc_post_date, d.ref_sale_sid,
                 d.receipt_type, d.sale_total_amt, d.notes_lostdoc
        ORDER BY d.bt_cuid, d.invc_post_date, d.doc_no
    """

    # ────────────────────────────────────────────────────────────────────
    # Oracle — documents that point (REF_SALE_SID) at a charge bill (3.2.0).
    # ────────────────────────────────────────────────────────────────────
    # Returns and exchanges against a charge bill. Two uses:
    # - `account_net` < 0 with no Charge leg: the return credit went to the
    #   customer's account (Payment on Account) instead of the debt. AP
    #   counts it as a return on the bill (net debt) and strips it from the
    #   later account-funded payment that carries it to the debt.
    # - `return_lines` > 0: its item_type 2 lines are items the customer
    #   gave back — netted from the bill so commission follows kept items.
    # Same customer scope as the ledger.
    ORACLE_REF_LINKED_DOCS = """
        WITH active_customers AS (
            SELECT DISTINCT d.bt_cuid AS customer_sid
            FROM rps.document d
            JOIN rps.tender t ON t.doc_sid = d.sid
                              AND t.tender_name = 'Charge'
                              AND t.amount > 0
            WHERE d.status = 4
              AND d.invc_post_date >= ADD_MONTHS(SYSDATE, -24)
        ),
        charge_bills AS (
            SELECT DISTINCT t.doc_sid
            FROM rps.tender t
            JOIN rps.document b ON b.sid = t.doc_sid
            WHERE t.tender_name = 'Charge' AND t.amount > 0 AND b.status = 4
        )
        SELECT
            d.sid                                    AS doc_sid,
            d.doc_no                                 AS doc_no,
            d.store_code                             AS doc_store_code,
            d.bt_cuid                                AS customer_sid,
            TRIM(c.first_name)                       AS customer_name,
            d.invc_post_date                         AS post_date,
            TO_CHAR(d.invc_post_date, 'YYYY-MM-DD')  AS post_date_str,
            TO_CHAR(d.invc_post_date, 'YYYY-MM')     AS post_month,
            d.ref_sale_sid                           AS ref_sale_sid,
            d.notes_lostdoc                          AS notes_lostdoc,
            (SELECT NVL(SUM(t.amount), 0) FROM rps.tender t
              WHERE t.doc_sid = d.sid AND t.tender_name = 'Payment on Account')
                                                     AS account_net,
            (SELECT COUNT(*) FROM rps.tender t
              WHERE t.doc_sid = d.sid AND t.tender_name = 'Charge')
                                                     AS charge_legs,
            (SELECT COUNT(*) FROM rps.document_item di
              WHERE di.doc_sid = d.sid AND di.item_type = 2)
                                                     AS return_lines,
            (SELECT NVL(SUM(t.amount), 0) FROM rps.tender t
              WHERE t.doc_sid = d.sid AND t.tender_name = 'Charge')
                                                     AS charge_net,
            -- Same value basis as ORACLE_BILL_ITEMS_BY_SID.revenue_with_vat.
            (SELECT NVL(SUM(ROUND(di.qty * di.price, 0)), 0) FROM rps.document_item di
              WHERE di.doc_sid = d.sid AND di.item_type = 2)
                                                     AS returned_value,
            (SELECT NVL(SUM(ROUND(di.qty * di.price, 0)), 0) FROM rps.document_item di
              WHERE di.doc_sid = d.sid AND di.item_type = 1)
                                                     AS sold_value,
            -- Money paid on the doc itself (cash, card, gift certificate, …).
            (SELECT NVL(SUM(t.amount), 0) FROM rps.tender t
              WHERE t.doc_sid = d.sid
                AND t.tender_name NOT IN ('Charge', 'Payment on Account'))
                                                     AS other_tenders
        FROM rps.document d
        JOIN active_customers ac ON ac.customer_sid = d.bt_cuid
        LEFT JOIN rps.customer c ON c.sid = d.bt_cuid
        WHERE d.status = 4
          AND d.ref_sale_sid IN (SELECT doc_sid FROM charge_bills)
        ORDER BY d.bt_cuid, d.invc_post_date, d.doc_no
    """

    # ────────────────────────────────────────────────────────────────────
    # Oracle — Line items for a list of bill_sids.
    # ────────────────────────────────────────────────────────────────────
    # Column shape mirrors commission's ALL_SALES_DATA so the AP service can
    # apply the SAME classification logic if a `payable_bill_rates` row is
    # missing for an item (legacy bills from before CR #61 shipped).
    #
    # UPC alias is `upc` (sourced from di.SCAN_UPC, identical to commission)
    # so joining to `payable_bill_rates.upc` works without any normalization
    # diff. Employee resolution uses EMPLOYEE → CUSTOMER (EMPLOYEE1_SID → SID
    # → UDF4_STRING for the employee code).
    #
    # The bill_sid list is bound as :s0, :s1, ... — the repository expands
    # the IN clause and supplies bind values, so no string concatenation
    # of user input ever reaches the query.
    #
    # v3.0.0: `:item_type` — 1 for the sold lines of bills (as before), 2 for
    # the returned lines of return docs (receipt_type 1). Return lines carry
    # negative qty and revenue via the CASE expressions below; the Calculate
    # engine nets them out of the bill's lines by UPC + employee.
    ORACLE_BILL_ITEMS_BY_SID = """
        SELECT
            d.SID                                                                AS bill_sid,
            di.SID                                                               AS sale_id,
            di.SCAN_UPC                                                          AS upc,
            -- CR #63: i.TEXT1 is the vendor-prefixed human-readable name
            -- (e.g. 'THE ROW-AGNES 15'); i.DESCRIPTION1 is an internal SKU
            -- code (e.g. '25HACU00670AD00042') which is useless on the UI.
            i.TEXT1                                                              AS description,
            (CASE WHEN di.item_type = 2 THEN di.qty * -1 ELSE di.qty END)        AS qty,
            di.VEND_CODE                                                         AS vendor_code,
            CASE
                WHEN di.VEND_CODE IN ('VHN', 'ROM', 'ATS', 'VIS', 'LUI', 'NAN', 'NAK', 'SPK', 'TED', 'BRT')
                THEN 1
                ELSE 0
            END                                                                  AS is_jewelry,
            SUBSTR(i.DESCRIPTION2, INSTR(i.DESCRIPTION2, '-', -1) + 1)           AS category,
            dep.D_LONG_NAME                                                      AS department,
            ROUND((1 - (1 - di.DISC_PERC / 100) * (1 - d.DISC_PERC / 100)) * 100, 2) / 100
                                                                                 AS discount_rate,
            ROUND((CASE WHEN di.item_type = 2 THEN di.qty * -1 ELSE di.qty END) *
                  di.price, 0)                                                   AS revenue_with_vat,
            di.EMPLOYEE1_SID                                                     AS employee_sid,
            emp_cust.UDF4_STRING                                                 AS employee_code,
            emp_cust.FIRST_NAME                                                  AS employee_name,
            emp_store.STORE_CODE                                                 AS employee_store_code
        FROM DOCUMENT d
        JOIN DOCUMENT_ITEM di ON d.SID = di.DOC_SID
        LEFT JOIN INVN_SBS_ITEM i ON i.SID = di.INVN_SBS_ITEM_SID
        LEFT JOIN DCS dep ON dep.SID = i.DCS_SID
        LEFT JOIN EMPLOYEE emp ON di.EMPLOYEE1_SID = emp.SID
        LEFT JOIN CUSTOMER emp_cust ON emp_cust.SID = emp.CUST_SID
        LEFT JOIN STORE emp_store ON emp_store.SID = emp.BASE_STORE_SID
        WHERE d.STATUS = 4
          AND di.ITEM_TYPE = :item_type
          AND d.SID IN ({bind_list})
        ORDER BY d.SID, di.SCAN_UPC
    """

    # ────────────────────────────────────────────────────────────────────
    # Oracle — payment receipts for the AP reconcile queue.
    # ────────────────────────────────────────────────────────────────────
    # Negative-Charge tender events on receipt_type=0 (SALE) documents.
    # In Vietnamese retail practice these are the customer-paid-cash-to-
    # clear-debt receipts. Excludes:
    # - Returns (receipt_type=1) — those are merchandise returns, handled
    #   automatically via REF_SALE_SID in commission's CR #59 ledger
    #   (not reconciliation candidates).
    # - Deposit-on-account events — those use TENDER_NAME='Payment on
    #   Account', so the tender filter already excludes them.
    #
    # `REF_SALE_SID` survey (24 months): 0 of 78 negative-Charge type-0
    # docs have it set today. We keep the field in the result because
    # Retail Pro may start setting it on payments in future operations
    # — the queue's `match_source='ref_sale_sid'` branch handles that
    # without code changes.
    #
    # GROUP BY collapses multi-Charge-row payment docs (a single document
    # can have 2-3 split tender rows) into one queue row with the summed
    # amount.
    #
    # Scope matches `ORACLE_ALL_CHARGE_LEDGER` exactly: every payment, of any
    # age, of a customer with a charge bill in the last 24 months. It used to
    # take only payments posted in the last 24 months, so older payments the
    # ledger (and the statement) count were missing from the Assign tab — 23
    # of 99 on 2026-12-18, 4 of them with drafts nobody could see or edit.
    ORACLE_CHARGE_PAYMENTS = """
        WITH active_customers AS (
            SELECT DISTINCT d.bt_cuid AS customer_sid
            FROM rps.document d
            JOIN rps.tender t ON t.doc_sid = d.sid
                              AND t.tender_name = 'Charge'
                              AND t.amount > 0
            WHERE d.status = 4
              AND d.invc_post_date >= ADD_MONTHS(SYSDATE, -24)
        )
        SELECT
            d.SID                                       AS payment_doc_sid,
            d.DOC_NO                                    AS payment_doc_no,
            d.STORE_CODE                                AS doc_store_code,
            d.BT_CUID                                   AS customer_sid,
            TRIM(c.FIRST_NAME)                          AS customer_name,
            d.NOTES_LOSTDOC                             AS notes_lostdoc,
            d.REF_SALE_SID                              AS ref_sale_sid,
            ABS(SUM(t.AMOUNT))                          AS amount,
            TO_CHAR(d.invc_post_date, 'YYYY-MM-DD')     AS payment_date
        FROM DOCUMENT d
        JOIN TENDER t ON t.DOC_SID = d.SID
                       AND t.TENDER_NAME = 'Charge'
                       AND t.AMOUNT < 0
        LEFT JOIN CUSTOMER c ON c.SID = d.BT_CUID
        WHERE d.STATUS = 4
          AND d.RECEIPT_TYPE = 0
          AND d.BT_CUID IN (SELECT customer_sid FROM active_customers)
        GROUP BY d.SID, d.DOC_NO, d.STORE_CODE, d.BT_CUID, c.FIRST_NAME,
                 d.NOTES_LOSTDOC, d.REF_SALE_SID, d.invc_post_date
        ORDER BY d.invc_post_date DESC
    """

    # ────────────────────────────────────────────────────────────────────
    # Oracle — fetch one Charge payment receipt's metadata.
    # ────────────────────────────────────────────────────────────────────
    # Used by `reconcile` and `unmatch` to validate the payment exists,
    # determine the amount we must allocate against, and surface the
    # date/store/customer/notes back in the response.
    #
    # A "payment receipt" is a document with a negative Charge tender (the
    # bill being paid). We sum the magnitudes in case a document has
    # multiple Charge rows.
    ORACLE_PAYMENT_BY_SID = """
        SELECT
            d.SID                                                          AS doc_sid,
            d.DOC_NO                                                       AS doc_no,
            d.STORE_CODE                                                   AS doc_store_code,
            d.BT_CUID                                                      AS customer_sid,
            TRIM(c.FIRST_NAME)                                             AS customer_name,
            d.NOTES_LOSTDOC                                                AS notes_lostdoc,
            d.REF_SALE_SID                                                 AS ref_sale_sid,
            TO_CHAR(d.invc_post_date, 'YYYY-MM-DD')                        AS payment_date,
            ABS(NVL(SUM(t.amount), 0))                                     AS amount
        FROM DOCUMENT d
        JOIN TENDER t ON t.DOC_SID = d.SID AND t.TENDER_NAME = 'Charge' AND t.AMOUNT < 0
        LEFT JOIN CUSTOMER c ON c.SID = d.BT_CUID
        WHERE d.STATUS = 4
          AND d.SID = :payment_doc_sid
        GROUP BY d.SID, d.DOC_NO, d.STORE_CODE, d.BT_CUID, c.FIRST_NAME,
                 d.NOTES_LOSTDOC, d.REF_SALE_SID, d.invc_post_date
    """

    # ────────────────────────────────────────────────────────────────────
    # Oracle — full tender breakdown for a list of payment doc_sids (CR #72).
    # ────────────────────────────────────────────────────────────────────
    # Pulls EVERY tender row on each payment doc, not just `Charge`. The
    # AP service uses this to compute:
    #   commission_releasing_amount = sum of positive money-in legs whose
    #       tender_name is NOT 'Gift Certificate' (MC, Cash, VISA, etc.)
    #   gift_certificate_amount     = sum of positive 'Gift Certificate' legs
    #
    # `payment.amount` (sum of negative `Charge` magnitudes) equals
    # `commission_releasing_amount + gift_certificate_amount` by the
    # Retail Pro tender-balancing invariant.
    #
    # Order by sid so the breakdown reflects the original POS leg sequence
    # (the cashier saw MC entered first, then GC). Frontend uses this order
    # for display.
    #
    # The doc_sid list is bound as :s0, :s1, ... — the repository expands
    # the IN clause and supplies bind values, so no string concatenation
    # of user input ever reaches the query.
    ORACLE_TENDER_BREAKDOWN_BY_SIDS = """
        SELECT
            t.doc_sid        AS payment_doc_sid,
            t.sid            AS tender_sid,
            t.tender_name    AS tender_name,
            t.amount         AS amount
        FROM rps.tender t
        WHERE t.doc_sid IN ({bind_list})
        ORDER BY t.doc_sid, t.sid
    """

    # ────────────────────────────────────────────────────────────────────
    # Oracle — ledger docs posted after the last Calculate (v3.0.0).
    # ────────────────────────────────────────────────────────────────────
    # Same document set as ORACLE_ALL_CHARGE_LEDGER (any Charge tender,
    # status 4), counted after a posting timestamp. Feeds the overview
    # banner's "N new documents since the last calculation".
    ORACLE_LEDGER_DOCS_SINCE = """
        SELECT COUNT(DISTINCT d.sid) AS n
        FROM rps.document d
        JOIN rps.tender t ON t.doc_sid = d.sid
                          AND t.tender_name = 'Charge'
        WHERE d.status = 4
          AND d.invc_post_date > :since
    """

    # Postgres DDL — bill voids (CR #68). History-preserving write-off log:
    # the operator records that a portion of a bill's remaining balance has
    # been forgiven (gift / VIP discount / negotiated settlement). The
    # voided amount NEVER enters `amount_applied` so commission release
    # (CR #66) correctly excludes it via the existing paid-ratio math.
    #
    # Bill SIDs are stringified Oracle 18-digit values — VARCHAR(40) matches
    # `payable_reconciliations` / `payable_bill_rates`. `voided_by` stores
    # the user's email (resolved at write time) so reads don't need to
    # join `users`. v1: no UPDATE / DELETE — voids are terminal.
    CREATE_BILL_VOIDS_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_bill_voids (
            void_id     BIGSERIAL    PRIMARY KEY,
            bill_sid    VARCHAR(40)  NOT NULL,
            amount      BIGINT       NOT NULL CHECK (amount > 0),
            reason      TEXT,
            voided_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
            voided_by   VARCHAR(255) NOT NULL
        )
    """
    CREATE_BILL_VOIDS_BILL_INDEX = """
        CREATE INDEX IF NOT EXISTS idx_payable_bill_voids_bill_sid
            ON payable_bill_voids(bill_sid)
    """

    # Postgres DDL — per-item user-set release-rate overrides.
    # Effective rate per item = custom_release_rate ?? auto_release_rate ?? 0
    # where auto_release_rate comes from commission's `payable_bill_rates`.
    # NUMERIC(10,8) per CR spec — frontend writes decimal values like 0.01500000.
    CREATE_CUSTOM_RATES_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_item_custom_rates (
            bill_sid            VARCHAR(40)    NOT NULL,
            upc                 VARCHAR(50)    NOT NULL,
            custom_release_rate NUMERIC(10,8)  NOT NULL,
            set_by              INT REFERENCES users(sid),
            set_at              TIMESTAMPTZ    NOT NULL DEFAULT NOW(),
            PRIMARY KEY (bill_sid, upc)
        )
    """

    # ════════════════════════════════════════════════════════════════════
    # v3.0.0 — drafts + Calculate
    # ════════════════════════════════════════════════════════════════════
    # The assignment tables above (`payable_reconciliations` + items,
    # `payable_bill_voids`, `payable_payment_remakes`) now hold DRAFTS.
    # Nothing reads them for payable or release except a Calculate run,
    # which writes its result to the `payable_snap_*` tables below. Reads
    # (overview, statement, bill detail, commission release) come from the
    # latest successful run.

    # Every draft write appends one row, in the same transaction.
    # Pending changes = rows with id > the last successful run's
    # `log_cutoff_id`.
    CREATE_CHANGE_LOG_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_change_log (
            id              BIGSERIAL    PRIMARY KEY,
            at              TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
            by_user         VARCHAR(255),
            kind            VARCHAR(20)  NOT NULL,
            payment_doc_sid VARCHAR(40),
            bill_sid        VARCHAR(40),
            summary         TEXT
        )
    """
    CREATE_CHANGE_LOG_PAYMENT_INDEX = """
        CREATE INDEX IF NOT EXISTS idx_payable_change_log_payment
            ON payable_change_log(payment_doc_sid)
    """

    # One row per Calculate attempt. status 'success' runs own snapshot
    # rows; 'conflict' runs keep their conflicts in `summary` (nothing
    # else is written for them).
    CREATE_CALC_RUNS_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_calc_runs (
            id                   BIGSERIAL    PRIMARY KEY,
            run_at               TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
            run_by               VARCHAR(255),
            status               VARCHAR(20)  NOT NULL,
            log_cutoff_id        BIGINT       NOT NULL DEFAULT 0,
            ledger_max_post_date TIMESTAMP,
            summary              JSONB        NOT NULL DEFAULT '{}'::jsonb
        )
    """
    CREATE_CALC_RUNS_STATUS_INDEX = """
        CREATE INDEX IF NOT EXISTS idx_payable_calc_runs_status
            ON payable_calc_runs(status, id DESC)
    """

    CREATE_SNAP_BILLS_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_snap_bills (
            run_id            BIGINT       NOT NULL REFERENCES payable_calc_runs(id) ON DELETE CASCADE,
            bill_sid          VARCHAR(40)  NOT NULL,
            doc_no            VARCHAR(40),
            store_code        VARCHAR(20),
            customer_sid      VARCHAR(40),
            customer_name     VARCHAR(255),
            created_date      DATE,
            post_month        VARCHAR(7),
            original          BIGINT       NOT NULL,
            paid              BIGINT       NOT NULL,
            returned          BIGINT       NOT NULL,
            voided            BIGINT       NOT NULL,
            remaining         BIGINT       NOT NULL,
            status            VARCHAR(20)  NOT NULL,
            last_payment_date DATE,
            sale_total_amt    BIGINT,
            PRIMARY KEY (run_id, bill_sid)
        )
    """
    # 3.3.0: what Retail Pro recorded, the item returns taken off the bill
    # and, for an exchange, the bill it came from.
    ALTER_SNAP_BILLS_RETURNS = """
        ALTER TABLE payable_snap_bills
            ADD COLUMN IF NOT EXISTS retail_pro_original BIGINT,
            ADD COLUMN IF NOT EXISTS item_returns        JSONB,
            ADD COLUMN IF NOT EXISTS exchange_of         JSONB
    """
    CREATE_SNAP_BILLS_CUSTOMER_INDEX = """
        CREATE INDEX IF NOT EXISTS idx_payable_snap_bills_customer
            ON payable_snap_bills(run_id, customer_sid)
    """

    # kind: payment | return | void. `doc_sid` is the payment / return
    # doc, or the void_id for a void. `items` is the priority list
    # [{upc, amount_assigned}] (null = proportional).
    CREATE_SNAP_APPLICATIONS_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_snap_applications (
            id              BIGSERIAL    PRIMARY KEY,
            run_id          BIGINT       NOT NULL REFERENCES payable_calc_runs(id) ON DELETE CASCADE,
            seq             INTEGER      NOT NULL,
            kind            VARCHAR(10)  NOT NULL,
            source          VARCHAR(20)  NOT NULL,
            doc_sid         VARCHAR(40),
            doc_no          VARCHAR(40),
            applied_date    DATE,
            bill_sid        VARCHAR(40)  NOT NULL,
            tender_category VARCHAR(20),
            amount          BIGINT       NOT NULL,
            items           JSONB,
            note            TEXT
        )
    """
    CREATE_SNAP_APPLICATIONS_INDEX = """
        CREATE INDEX IF NOT EXISTS idx_payable_snap_applications_run_bill
            ON payable_snap_applications(run_id, bill_sid)
    """

    # Every payment and return doc the run saw, with what it applied.
    CREATE_SNAP_PAYMENTS_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_snap_payments (
            run_id        BIGINT       NOT NULL REFERENCES payable_calc_runs(id) ON DELETE CASCADE,
            doc_sid       VARCHAR(40)  NOT NULL,
            doc_no        VARCHAR(40),
            kind          VARCHAR(10)  NOT NULL,
            customer_sid  VARCHAR(40),
            customer_name VARCHAR(255),
            doc_date      DATE,
            amount        BIGINT       NOT NULL,
            applied       BIGINT       NOT NULL,
            unassigned    BIGINT       NOT NULL,
            remake        BOOLEAN      NOT NULL DEFAULT FALSE,
            PRIMARY KEY (run_id, doc_sid)
        )
    """

    # Commission release per (employee, posting month of the payment,
    # category). `compute_released_for_month` reads this.
    CREATE_SNAP_RELEASE_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_snap_release (
            run_id        BIGINT       NOT NULL REFERENCES payable_calc_runs(id) ON DELETE CASCADE,
            employee_code VARCHAR(40)  NOT NULL,
            month         VARCHAR(7)   NOT NULL,
            category      VARCHAR(40)  NOT NULL,
            amount        BIGINT       NOT NULL,
            PRIMARY KEY (run_id, employee_code, month, category)
        )
    """

    CREATE_SNAP_EMPLOYEES_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_snap_employees (
            run_id               BIGINT       NOT NULL REFERENCES payable_calc_runs(id) ON DELETE CASCADE,
            employee_code        VARCHAR(40)  NOT NULL,
            full_name            VARCHAR(255),
            store_code           VARCHAR(20),
            unpaid_sales_share   BIGINT       NOT NULL,
            held_back_commission BIGINT       NOT NULL,
            open_bills           INTEGER      NOT NULL,
            oldest_age_days      INTEGER      NOT NULL,
            items_missing_rate   INTEGER      NOT NULL,
            PRIMARY KEY (run_id, employee_code)
        )
    """

    CREATE_SNAP_EMPLOYEE_BILLS_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_snap_employee_bills (
            run_id        BIGINT       NOT NULL REFERENCES payable_calc_runs(id) ON DELETE CASCADE,
            employee_code VARCHAR(40)  NOT NULL,
            bill_sid      VARCHAR(40)  NOT NULL,
            unpaid_share  BIGINT       NOT NULL,
            held_back     BIGINT       NOT NULL,
            missing_rate  INTEGER      NOT NULL,
            PRIMARY KEY (run_id, employee_code, bill_sid)
        )
    """

    CREATE_SNAP_CUSTOMERS_TABLE = """
        CREATE TABLE IF NOT EXISTS payable_snap_customers (
            run_id            BIGINT       NOT NULL REFERENCES payable_calc_runs(id) ON DELETE CASCADE,
            customer_sid      VARCHAR(40)  NOT NULL,
            customer_name     VARCHAR(255),
            owed              BIGINT       NOT NULL,
            bills             INTEGER      NOT NULL,
            open_bills        INTEGER      NOT NULL,
            oldest_age_days   INTEGER      NOT NULL,
            last_payment_date DATE,
            credit            BIGINT       NOT NULL,
            unassigned        BIGINT       NOT NULL,
            PRIMARY KEY (run_id, customer_sid)
        )
    """

    # Order matters: runs before the snapshot tables that reference it.
    V3_DDL = (
        'CREATE_CHANGE_LOG_TABLE',
        'CREATE_CHANGE_LOG_PAYMENT_INDEX',
        'CREATE_CALC_RUNS_TABLE',
        'CREATE_CALC_RUNS_STATUS_INDEX',
        'CREATE_SNAP_BILLS_TABLE',
        'CREATE_SNAP_BILLS_CUSTOMER_INDEX',
        'ALTER_SNAP_BILLS_RETURNS',
        'CREATE_SNAP_APPLICATIONS_TABLE',
        'CREATE_SNAP_APPLICATIONS_INDEX',
        'CREATE_SNAP_PAYMENTS_TABLE',
        'CREATE_SNAP_RELEASE_TABLE',
        'CREATE_SNAP_EMPLOYEES_TABLE',
        'CREATE_SNAP_EMPLOYEE_BILLS_TABLE',
        'CREATE_SNAP_CUSTOMERS_TABLE',
    )
