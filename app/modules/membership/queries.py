"""
Oracle queries for membership tracking and the membership policy checks.

Read-only. The tool never writes to Retail Pro: IT changes tiers in POS
(Customer > Cust Type / Valid from / Notes, per the policy "Mô tả việc nâng hạng
khách"), and the daily sync observes the result.
"""

# A real sale, per the agreed definitions (GBL_REPORTS/CLAUDE.md): posted,
# a sale or return receipt, not held.
_POSTED_SALE_DOC = "d.STATUS = 4 AND d.RECEIPT_TYPE IN (0, 1) AND NVL(d.IS_HELD, 0) = 0"

# Line amount INCLUDING VAT, after the document discount — what the customer
# paid. di.PRICE is the unit selling price with tax already in it and net of
# the item discount; summed over a document it equals DOCUMENT.SALE_TOTAL_AMT
# exactly (checked on production, 2026-12-25).
_LINE_PAID = "di.PRICE * NVL(di.QTY, 0) * (1 - NVL(d.DISC_PERC, 0) / 100)"

# Net revenue EX tax — the CRM definition, used only for the CRM card's monthly
# spend column so it matches the rest of the CRM page.
_NET_REVENUE = (
    "(di.PRICE - NVL(di.TAX_AMT, 0)) "
    "* NVL(di.QTY, 0) "
    "* (1 - NVL(d.DISC_PERC, 0) / 100)"
)

_EXCLUDED_NAMES = "('SYSADMIN', 'TOURIST', 'TOURIST.')"


class MembershipQueries:

    # The tier lives in CUSTOMER.INFO1 (MEMBER / GOLD / DIAMOND / STAFF) and is
    # overwritten in place on every change; UDF1_STRING is "Valid from" (the
    # date the current tier was applied). Every customer is read — inactive
    # ones and blanks too — so that a tier being REMOVED is seen as a change.
    CURRENT_TIERS = f"""
        SELECT
            c.SID                AS customer_sid,
            c.CUST_ID            AS cust_code,
            TRIM(c.FIRST_NAME)   AS name,
            c.INFO1              AS tier,
            c.UDF1_STRING        AS valid_from_raw,
            c.ACTIVE             AS active
        FROM CUSTOMER c
        WHERE c.SID IS NOT NULL
          AND UPPER(TRIM(NVL(c.FIRST_NAME, '-'))) NOT IN {_EXCLUDED_NAMES}
    """

    # Latest phone per customer from invoices (the CUSTOMER_PHONE master is
    # often stale). Same rule as the CRM module's phone lookup.
    CUSTOMER_PHONE = f"""
        SELECT customer_sid, phone FROM (
            SELECT
                d.BT_CUID              AS customer_sid,
                d.BT_PRIMARY_PHONE_NO  AS phone,
                ROW_NUMBER() OVER (PARTITION BY d.BT_CUID
                                   ORDER BY d.invc_post_date DESC, d.SID DESC) AS rn
            FROM DOCUMENT d
            WHERE d.BT_CUID IS NOT NULL
              AND d.BT_PRIMARY_PHONE_NO IS NOT NULL
              AND d.invc_post_date >= ADD_MONTHS(SYSDATE, -24)
              AND d.invc_post_date <= SYSDATE
        ) WHERE rn = 1
    """

    # CRM card: ex-tax net revenue + invoice count per customer per month.
    MONTHLY_SPEND = f"""
        SELECT
            d.BT_CUID                                   AS customer_sid,
            EXTRACT(MONTH FROM d.invc_post_date)        AS month,
            ROUND(SUM({_NET_REVENUE}), 0)               AS revenue,
            COUNT(DISTINCT d.SID)                       AS invoices
        FROM DOCUMENT d
        JOIN DOCUMENT_ITEM di ON di.DOC_SID = d.SID
        WHERE d.invc_post_date >= :year_start
          AND d.invc_post_date <  :year_end
          AND di.ITEM_TYPE = 1
          AND d.BT_CUID IS NOT NULL
        GROUP BY d.BT_CUID, EXTRACT(MONTH FROM d.invc_post_date)
    """

    # Every bill of every customer since :since, as the policy counts it: the
    # amount paid INCLUDING VAT, minus whatever was later RETURNED from that
    # bill. A return line (ITEM_TYPE 2) points at the sale LINE it reverses
    # through RETURNED_ITEM_INVOICE_SID -> DOCUMENT_ITEM.SID (all 656 returns
    # since 2025 resolve; production, 2026-12-25), so a 300M bill with 100M
    # returned counts as 200M — on the date of the original bill.
    CUSTOMER_BILLS = f"""
        WITH sales AS (
            SELECT d.SID                                        AS doc_sid,
                   d.BT_CUID                                    AS customer_sid,
                   TRUNC(CAST(d.invc_post_date AS DATE))        AS bill_date,
                   d.DOC_NO                                     AS doc_no,
                   d.STORE_CODE                                 AS store_code,
                   SUM({_LINE_PAID})                            AS paid
            FROM DOCUMENT d
            JOIN DOCUMENT_ITEM di ON di.DOC_SID = d.SID
            WHERE d.invc_post_date >= :since
              AND d.BT_CUID IS NOT NULL
              AND di.ITEM_TYPE = 1
              AND {_POSTED_SALE_DOC}
            GROUP BY d.SID, d.BT_CUID, TRUNC(CAST(d.invc_post_date AS DATE)),
                     d.DOC_NO, d.STORE_CODE
        ),
        returned AS (
            SELECT si.DOC_SID                                   AS doc_sid,
                   SUM({_LINE_PAID})                            AS returned
            FROM DOCUMENT_ITEM di
            JOIN DOCUMENT d       ON d.SID  = di.DOC_SID
            JOIN DOCUMENT_ITEM si ON si.SID = di.RETURNED_ITEM_INVOICE_SID
            WHERE di.ITEM_TYPE = 2
              AND d.invc_post_date >= :since
              AND {_POSTED_SALE_DOC}
            GROUP BY si.DOC_SID
        )
        SELECT s.customer_sid, s.doc_sid, s.doc_no, s.bill_date, s.store_code,
               ROUND(s.paid, 0)                     AS paid,
               ROUND(NVL(r.returned, 0), 0)         AS returned
        FROM sales s
        LEFT JOIN returned r ON r.doc_sid = s.doc_sid
    """
