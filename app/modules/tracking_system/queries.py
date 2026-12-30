"""Oracle (RetailPro) reads for the tracking system. Read-only.

Definitions are shared with `custom_reports` on purpose, so a figure here
matches the same figure in a custom report:

  · net line revenue (`_NET_LINE`) is ex-VAT and applies the DOCUMENT
    discount only — `di.PRICE` is already net of the item discount;
  · a bill number is store-prefixed (`RWR-4307`), because DOC_NO runs one
    sequence per store and the bare number collides on most bills;
  · a return is `item_type = 2` (its qty is POSITIVE in Oracle) — here its
    qty and revenue are negated so a return reads as a negative line;
  · receipts are posted receiving vouchers, excluding transfer slips and
    vendor returns;
  · SYSADMIN bills are not sales;
  · a RETURN TO SUPPLIER (RTV) is a posted voucher with `vou_type = 1` and
    no slip flag. Every one is at HQ, numbered by HQ's VOU_NO. `vou_type = 1`
    WITH a slip flag is a reversed transfer slip, not an RTV. Retail Pro books
    no revenue on an RTV: `vi.price` is the retail price incl. VAT
    (`vi.tax_perc`, 8 today), `vi.cost` the unit cost;
  · a TRANSFER SLIP is `SLIP`/`SLIP_ITEM`, numbered per SENDING store
    (`slip_no` repeats across stores, so it is labelled `SLIP-RWR-2494`).
    Posted = `status = 4`; a reversed slip and its reversal both carry
    `reversed_flag` 1 / 2 and are left out. `si.price` is retail incl. VAT
    like a voucher line.

LANDED COST is `INVN_SBS_ITEM.UDF1_STRING` — a free-text field, numeric on
~93% of items (typically ~14% above COST, i.e. cost plus freight/duty) and
junk ('  -  ', 'undefined') on a few hundred. It is returned RAW and parsed
in Python (`parse_landed_cost`); an item without a parseable value cannot be
tracked on the In tab.
"""

_NET_LINE = (
    "(di.PRICE - NVL(di.TAX_AMT, 0)) "
    "* NVL(di.QTY, 0) "
    "* (1 - NVL(d.DISC_PERC, 0) / 100)"
)

_ITEM_COLS = """
            i.sid                         AS item_sid,
            TO_CHAR(i.upc)                AS upc,
            i.alu                         AS alu,
            i.text1                       AS description,
            v.vend_name                   AS brand,
            dcs.d_long_name               AS department,
            i.udf5_string                 AS season
"""

_ITEM_JOINS = """
        LEFT JOIN rps.vendor v ON v.sid = i.vend_sid
        LEFT JOIN rps.dcs dcs  ON dcs.sid = i.dcs_sid AND dcs.sbs_sid = i.sbs_sid
"""

# Matches a UPC by prefix or an ALU by substring. `:upc_prefix` / `:alu_like`
# are built in Python ('123%' / '%ABC%', upper-cased).
_ITEM_MATCH = "(TO_CHAR(i.upc) LIKE :upc_prefix OR UPPER(i.alu) LIKE :alu_like)"

_POSTED_RECEIPT = """
            vh.vou_class = 0 AND vh.slip_flag = 0 AND vh.held = 0
            AND vh.status = 4 AND vh.vou_type = 0
"""

_RTV = """
            vh.vou_type = 1 AND NVL(vh.slip_flag, 0) = 0
            AND vh.status = 4 AND vh.held = 0
"""


def _transfer(alias: str) -> str:
    """A posted transfer slip that was not reversed (nor is a reversal)."""
    return (f"{alias}.status = 4 AND NVL({alias}.held, 0) = 0 "
            f"AND NVL({alias}.reversed_flag, 0) = 0")

_SALE_FILTER = """
          di.item_type IN (1, 2)
          AND d.is_held = 0
          AND d.receipt_type IN (0, 1)
          AND d.status = 4
          AND (
              d.bt_cuid IS NULL
              OR d.bt_cuid NOT IN (
                  SELECT sid FROM rps.customer
                  WHERE UPPER(TRIM(first_name)) = 'SYSADMIN'
              )
          )
"""


class TrackingQueries:

    # Items for the In import. `received_qty` = lifetime qty on posted receipts,
    # the default qty offered in the import.
    _ITEMS = f"""
        SELECT
{_ITEM_COLS},
            i.udf1_string                 AS landed_raw,
            (SELECT NVL(SUM(vi.qty), 0)
               FROM rps.vou_item vi
               JOIN rps.voucher vh ON vh.sid = vi.vou_sid
              WHERE vi.item_sid = i.sid AND {_POSTED_RECEIPT})
                                          AS received_qty
        FROM rps.invn_sbs_item i
{_ITEM_JOINS}
    """

    ITEM_SEARCH = _ITEMS + f"""
        WHERE {_ITEM_MATCH}
        ORDER BY i.alu, i.upc
        FETCH FIRST :lim ROWS ONLY
    """

    ITEM_BY_SID = _ITEMS + "\n        WHERE i.sid = :sid\n"

    # Batch lookups. `{upcs}` / `{sids}` are bind placeholder lists built in
    # Python, at most ORACLE_IN_CHUNK long. UPC is a NUMBER column: binding
    # numbers keeps the lookup on the column itself (0.15 s per 500 locally)
    # where TO_CHAR(i.upc) IN (...) took 1.24 s.
    ITEMS_BY_UPCS = _ITEMS + "\n        WHERE i.upc IN ({upcs})\n"
    ITEMS_BY_SIDS = _ITEMS + "\n        WHERE i.sid IN ({sids})\n"

    # Sale and return lines for the Out import, newest first.
    _LINES = f"""
        SELECT
            di.sid                                        AS line_id,
            d.sid                                         AS bill_id,
            st.store_code || '-' || d.doc_no              AS bill_no,
            TO_CHAR(d.invc_post_date, 'YYYY-MM-DD')       AS bill_date,
            st.store_code                                 AS store,
{_ITEM_COLS},
            CASE WHEN di.item_type = 2 THEN -1 ELSE 1 END * NVL(di.qty, 0)
                                                          AS qty,
            CASE WHEN di.item_type = 2 THEN -1 ELSE 1 END * {_NET_LINE}
                                                          AS oracle_revenue
        FROM rps.document d
        JOIN rps.document_item di ON di.doc_sid = d.sid
        JOIN rps.invn_sbs_item i  ON i.sid = di.invn_sbs_item_sid
        LEFT JOIN rps.store st    ON st.sid = d.store_sid
{_ITEM_JOINS}
        WHERE {_SALE_FILTER}
    """

    # Two steps, not one: matching the UPC/ALU pattern inside the sales join
    # scans every sale line (3.8 s locally); finding the items first is 0.1 s
    # and the lines by item sid are then an index lookup. `{item_sids}` is a
    # list of bind placeholders built in Python (`:s0, :s1, ...`).
    ITEM_SIDS_MATCHING = f"""
        SELECT i.sid FROM rps.invn_sbs_item i
        WHERE {_ITEM_MATCH}
        FETCH FIRST :lim ROWS ONLY
    """

    LINES_FOR_ITEMS = _LINES + """
          AND di.invn_sbs_item_sid IN ({item_sids})
        ORDER BY d.invc_post_date DESC, d.doc_no DESC
        FETCH FIRST :lim ROWS ONLY
    """

    LINE_BY_ID = _LINES + "\n          AND di.sid = :line_id\n"

    # Lines of one bill number. DOC_NO runs one sequence PER STORE, so a bare
    # number (`:store` NULL) returns that number from every store, each shown
    # with its store prefix; 'RWP-556' narrows it to one store.
    LINES_FOR_BILL = _LINES + """
          AND d.doc_no = :doc_no
          AND (:store IS NULL OR UPPER(st.store_code) = :store)
        ORDER BY d.invc_post_date DESC, d.doc_no DESC
        FETCH FIRST :lim ROWS ONLY
    """

    # Received qty per item per calendar year of the receipt's POST_DATE, for
    # the Excel import's optional Year column: a cost given for a year applies
    # only to the units received in that year.
    RECEIVED_BY_YEAR = f"""
        SELECT vi.item_sid                            AS item_sid,
               EXTRACT(YEAR FROM vh.post_date)        AS yr,
               SUM(vi.qty)                            AS qty
          FROM rps.vou_item vi
          JOIN rps.voucher vh ON vh.sid = vi.vou_sid
         WHERE vi.item_sid IN ({{sids}}) AND {_POSTED_RECEIPT}
         GROUP BY vi.item_sid, EXTRACT(YEAR FROM vh.post_date)
    """

    # -------------------------------------------- lines convertible to a sale
    # "Convert to sale" (1.2.0): the user marks a line that left the shop's
    # books without a sale but was really sold — a RETURN TO SUPPLIER line, or
    # a TRANSFER SLIP line into the hold store (LOA), where sold goods were
    # parked. Both queries return the same columns:
    #   source        'rtv' | 'slip'
    #   doc_*         the document: id, number, date, store (an RTV's store;
    #                 a slip's SENDING store), to-store (slips only), note
    #   retail_ex_vat the line's retail value before VAT, what the entered
    #                 revenue is set against for full price vs markdown
    #   from_store    hint only: RTV, the last store that slipped the item to
    #                 the RTV's store before it; slip, its sending store
    #   left_on/_to   slips only: the first later slip that took the item OUT
    #                 of the hold store again — a warning, since a sale there
    #                 would count twice
    _RTV_LINES = f"""
        SELECT
            'rtv'                                         AS source,
            vi.sid                                        AS line_id,
            vh.sid                                        AS doc_id,
            vh.vou_no                                     AS doc_no,
            TO_CHAR(vh.post_date, 'YYYY-MM-DD')           AS doc_date,
            st.store_code                                 AS doc_store,
            CAST(NULL AS VARCHAR2(20))                    AS doc_to_store,
            vh.note                                       AS doc_note,
{_ITEM_COLS},
            NVL(vi.qty, 0)                                AS qty,
            NVL(vi.price, 0) * NVL(vi.qty, 0)             AS retail_price,
            NVL(vi.price, 0) * NVL(vi.qty, 0) / (1 + NVL(vi.tax_perc, 0) / 100)
                                                          AS retail_ex_vat,
            (SELECT MAX(o.store_code) KEEP (DENSE_RANK LAST ORDER BY s.post_date)
               FROM rps.slip s
               JOIN rps.slip_item si ON si.slip_sid = s.sid
               JOIN rps.store o      ON o.sid = s.out_store_sid
              WHERE si.item_sid = vi.item_sid AND {_transfer('s')}
                AND s.in_store_sid = vh.store_sid AND s.post_date <= vh.post_date)
                                                          AS from_store,
            CAST(NULL AS VARCHAR2(10))                    AS left_on,
            CAST(NULL AS VARCHAR2(20))                    AS left_to
        FROM rps.voucher vh
        JOIN rps.vou_item vi      ON vi.vou_sid = vh.sid
        JOIN rps.invn_sbs_item i  ON i.sid = vi.item_sid
        LEFT JOIN rps.store st    ON st.sid = vh.store_sid
{_ITEM_JOINS}
        WHERE {_RTV}
    """

    RTV_LINES_FOR_NO = _RTV_LINES + """
          AND vh.vou_no = :doc_no
        ORDER BY vi.item_pos
        FETCH FIRST :lim ROWS ONLY
    """

    RTV_LINES_FOR_ITEMS = _RTV_LINES + """
          AND vi.item_sid IN ({item_sids})
        ORDER BY vh.post_date DESC, vh.vou_no DESC
        FETCH FIRST :lim ROWS ONLY
    """

    RTV_LINE_BY_ID = _RTV_LINES + "\n          AND vi.sid = :line_id\n"

    _LEFT_HOLD = f"""
               FROM rps.slip s2
               JOIN rps.slip_item si2 ON si2.slip_sid = s2.sid
               JOIN rps.store d       ON d.sid = s2.in_store_sid
              WHERE si2.item_sid = si.item_sid AND {_transfer('s2')}
                AND s2.out_store_sid = s.in_store_sid AND s2.post_date > s.post_date"""

    _SLIP_LINES = f"""
        SELECT
            'slip'                                        AS source,
            si.sid                                        AS line_id,
            s.sid                                         AS doc_id,
            s.slip_no                                     AS doc_no,
            TO_CHAR(s.post_date, 'YYYY-MM-DD')            AS doc_date,
            o.store_code                                  AS doc_store,
            t.store_code                                  AS doc_to_store,
            s.note                                        AS doc_note,
{_ITEM_COLS},
            NVL(si.qty, 0)                                AS qty,
            NVL(si.price, 0) * NVL(si.qty, 0)             AS retail_price,
            NVL(si.price, 0) * NVL(si.qty, 0) / (1 + NVL(si.tax_perc, 0) / 100)
                                                          AS retail_ex_vat,
            o.store_code                                  AS from_store,
            (SELECT TO_CHAR(MIN(s2.post_date), 'YYYY-MM-DD'){_LEFT_HOLD})
                                                          AS left_on,
            (SELECT MAX(d.store_code) KEEP (DENSE_RANK FIRST ORDER BY s2.post_date){_LEFT_HOLD})
                                                          AS left_to
        FROM rps.slip s
        JOIN rps.slip_item si     ON si.slip_sid = s.sid
        JOIN rps.invn_sbs_item i  ON i.sid = si.item_sid
        JOIN rps.store o          ON o.sid = s.out_store_sid
        JOIN rps.store t          ON t.sid = s.in_store_sid
{_ITEM_JOINS}
        WHERE {_transfer('s')}
          AND t.store_code = :hold_store
    """

    SLIP_LINES_FOR_NO = _SLIP_LINES + """
          AND s.slip_no = :doc_no
          AND (:doc_store IS NULL OR o.store_code = :doc_store)
        ORDER BY s.post_date DESC, o.store_code, si.item_pos
        FETCH FIRST :lim ROWS ONLY
    """

    SLIP_LINES_FOR_ITEMS = _SLIP_LINES + """
          AND si.item_sid IN ({item_sids})
        ORDER BY s.post_date DESC, s.slip_no DESC
        FETCH FIRST :lim ROWS ONLY
    """

    SLIP_LINE_BY_ID = _SLIP_LINES + "\n          AND si.sid = :line_id\n"

    # The stores a converted sale can be credited to (DEMO is store 0).
    STORES = """
        SELECT store_code FROM rps.store
        WHERE active = 1 AND store_no > 0
        ORDER BY store_no
    """

    # Salespeople, as commission knows them: DOCUMENT_ITEM.EMPLOYEE1_SID is an
    # EMPLOYEE row, and commission matches on its USER_NAME.
    EMPLOYEES = """
        SELECT e.sid                                      AS employee_sid,
               e.user_name                                AS username,
               NVL(e.full_name, e.empl_name)              AS name,
               st.store_code                              AS base_store
        FROM rps.employee e
        LEFT JOIN rps.store st ON st.sid = e.base_store_sid
        WHERE e.active = 1 AND e.user_name IS NOT NULL
        ORDER BY st.store_code, NVL(e.full_name, e.empl_name)
    """

    # ---- Items not in Retail Pro (1.3.0): the pick lists their product
    # fields come from, so a report groups one beside Oracle's items. Brand is
    # the vendor (custom reports group by VEND_NAME, commission by VEND_CODE),
    # department the raw DCS code (WRTW, COSM...), season UDF5_STRING. Only
    # vendors that carry an item, so a dead vendor row is not offered.
    BRANDS = """
        SELECT v.vend_code AS vendor_code, v.vend_name AS brand
        FROM rps.vendor v
        WHERE v.vend_code IS NOT NULL AND v.vend_name IS NOT NULL
          AND EXISTS (SELECT 1 FROM rps.invn_sbs_item i WHERE i.vend_sid = v.sid)
        ORDER BY v.vend_name
    """

    DEPARTMENTS = """
        SELECT DISTINCT d_long_name FROM rps.dcs
        WHERE d_long_name IS NOT NULL
        ORDER BY d_long_name
    """

    SEASONS = """
        SELECT DISTINCT udf5_string FROM rps.invn_sbs_item
        WHERE udf5_string IS NOT NULL
    """
