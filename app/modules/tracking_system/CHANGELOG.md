# Tracking System — Changelog

## 1.3.0 — 2026-12-29

### Added — items not in Retail Pro, and their off-book sales

The user: "add a function to import an item into the tracking system (the item
doesnt exist in retail pro) in the In tab", and "the item can be search and
sold off book in the out tab, system auto generate bill code and number".

- **In tab:** `POST /in/manual` records one item: description, brand
  (`vendor_code`), department (DCS code) and season, all checked against Retail
  Pro's own lists (`GET /in/manual/options`); qty (whole units), unit cost,
  received date; UPC, ALU and the tag price (incl. VAT, kept with its rate, 8%)
  optional. The brand name is Retail Pro's, never the client's. Item code
  `NRP-12` (its id). Its whole cost is tracking cost: nothing of it is in
  Oracle. `GET /in/manual` (with `sold_qty`), `PUT /in/manual/<id>` (qty not
  below the units sold, received date not after the first sale),
  `DELETE /in/manual/<id>` (refused with `IN_USE` / 409 once sold).
- **Out tab:** `GET /out/offbook/search?q=` finds items with units left by
  `NRP-12`, a bare number, or text in UPC / ALU / description / brand.
  `POST /out/offbook` saves one bill, `{store, employee_sid, sale_date?, lines:
  [{item_id, qty, entered_revenue}]}`, numbered by the system `OFF-5` (its id).
  Store and salesperson are checked against Oracle like a converted sale; the
  date defaults to today and may not precede an item's receipt; units are
  checked against what is left under a row lock. Revenue is what was received,
  no VAT. `GET /out/offbook` lists the lines; `DELETE /out/offbook/<line_id>`
  drops a line, and its bill when it was the last one.
- **Feeds:** `reconciliation_deltas()` adds `'manual'` (each item as a receipt
  at HQ on its received date) and appends off-book sales to `'converted'`;
  `converted_sales()` returns them too, for commission. An off-book row has
  `source` 'offbook', `item_sid` the item code and a `product` dict in place of
  an Oracle read. With no tag price its retail value is its revenue: full price.
- New tables **`tracking_manual_items`**, **`tracking_offbook_bills`**,
  **`tracking_offbook_lines`**. **Needs `TrackingSystemService().init_database()`
  after deploy.**

## 1.2.0 — 2026-12-29

### Added — Convert to sale (the Out tab): returns to supplier and LOA transfers

Two ways goods left the books without a sale but were really sold. The user:
"sometime i allow item to be transfered to HQ then return to the supplier but
that actually a sale", and "some item are transfered to LOA and kept there even
though they are sale". Either line can now be recorded as a sale, in the
restricted area only.

- **RTV** = posted `VOUCHER` with `vou_type = 1` and no slip flag (all at HQ,
  numbered by HQ's `VOU_NO`). `vou_type = 1` with a slip flag is a reversed
  transfer slip and is excluded. Label `RTV-2029`.
- **Transfer slip** = posted `SLIP` into the hold store (`HOLD_STORE = 'LOA'`),
  not reversed (`reversed_flag` 1 / 2 are the reversed slip and its reversal).
  `slip_no` runs per SENDING store, so the label is `SLIP-RWR-2494`. Each line
  carries `left_on` / `left_to`: the first later slip that took the item out of
  LOA again (426 of 1,213 LOA lines on 2026-12-29), shown as a warning since a
  sale there would count twice.
- `GET /out/converted/search?q=` — `RTV-2055`, `SLIP-RWR-2494`, `SLIP-2494`, a
  bare number (either kind), a UPC prefix or an ALU substring. Each line carries
  `source`, `doc_*`, `bill`, `retail_ex_vat` and a `from_store` hint.
- `GET /out/converted/options` — active stores and active salespeople (Oracle
  `EMPLOYEE` with a `USER_NAME`, as commission matches them).
- `POST /out/converted` — `{"lines": [{source, line_id, entered_revenue, store,
  employee_sid, sale_date?}]}`, all or nothing. Whole line only. Store and
  salesperson are the user's pick, checked against Oracle; `sale_date` defaults
  to the document date, not in the future, not before 2024-01-01. Revenue is
  what was received, no VAT.
- `GET /out/converted`, `DELETE /out/converted/<id>`. All behind the unlock.
- New table **`tracking_converted_sales`** (one row per source + line,
  `UNIQUE (source, line_id)`). **Needs `TrackingSystemService().init_database()`
  after deploy.**
- `reconciliation_deltas()` adds `'converted'`: the converted sales, for custom
  reports to ADD. New `converted_sales(date_from, date_to)` for commission (not
  gated: the user wants them counted in commission with no separate source).
  Both rows carry the `bill` label, so readers never rebuild it.

## 1.1.0 — 2026-11-26

For custom reports' reconciliation (custom_reports 0.9.0). Read-only; this
module's own routes are unchanged.

- `TrackingSystemService.is_user_allowed(user_sid)`: the user's own employee
  code is on the allowlist. No unlock token: for other features, where the
  gate is the account itself. Any failure answers False.
- `TrackingSystemService.reconciliation_deltas()`: `{'out': {line_id: entered −
  oracle revenue}, 'in': {(item_sid, year|None): entered − landed per unit}}`,
  or None when the database cannot answer.

## 1.0.0 — 2026-11-19

New module: the employee-number gate for the hidden tracking-system page.

- `POST /api/v1/tracking-system/unlock` — body `{"code": "<employee number>"}`.
  Succeeds only when the code is the caller's OWN `employees.employee_code` and
  that code is in `tracking_system_access`. Returns `{unlock_token, expires_at}`
  (8 h). Every refusal is the same `403 INVALID_CODE` with the same message.
  5 failed attempts per user in 15 min → `429 RATE_LIMITED`.
- `GET /api/v1/tracking-system/session` — header `X-Unlock-Token`; `200` while
  the unlock is valid, `403 LOCKED` otherwise. The allowlist is re-checked on
  every gated request, so deleting a row revokes immediately.
- `unlock_required` decorator for the page's future data endpoints.
- Tables (via `init_database`, registered in `scripts/database/init_db.py`):
  `tracking_system_access` (the allowlist, edited by hand with SQL — no UI by
  design) and `tracking_system_unlock_attempts` (every attempt, good or bad).

Tracked data (same release), all behind `token_required` + `unlock_required`:
- **In** — one row per item. `GET /in`, `GET /in/search?q=`, `POST /in`
  `{items:[{item_sid, qty, entered_unit_cost}]}`, `DELETE /in/<id>`.
  Tracking cost = (entered − landed) × qty. **Landed cost = `INVN_SBS_ITEM.UDF1_STRING`**
  (free text: numeric on ~93% of items, about 14% above COST; junk such as '  -  ' or
  'undefined' on a few hundred, and those items are refused).
- **Out** — one row per bill line. `GET /out`, `GET /out/search?q=`, `POST /out`
  `{lines:[{line_id, entered_revenue}]}`, `DELETE /out/<id>`. Tracking revenue =
  entered − Oracle net line revenue ex-VAT (same `_NET_LINE` as custom_reports).
  Returns (`item_type=2`) are negated.
- Search matches a UPC by prefix or an ALU by substring (2–50 chars). The Out search
  also matches a **bill number**: 'RWP-556', 'rwp 556' or 'RWP556' match that store's
  bill, and a bare '556' matches 556 in every store, because DOC_NO repeats per store.
  Digits are tried as both a bill number and a UPC prefix; results are merged, with
  bill matches first. Lines are found
  in two steps, items first then their lines (0.5–1 s vs 3.8 s for a single join).
- Item info, landed cost and Oracle revenue are **snapshotted at import**. Re-importing
  the same item or line updates its row. An import is all-or-nothing, with per-row errors.
- **Oracle SIDs travel as strings.** They have 18 digits, beyond 2**53, so a JS Number
  would round them.
- **Excel import for In**: `POST /in/lookup` `{upcs:[...]}` resolves up to 1000 UPCs
  in one batch. It returns each UPC's matches: 0, 1, or several (3 UPCs are on two items
  locally, and the caller must not guess between them). UPC is a NUMBER, so it is bound as
  a number: 0.15 s per 500, against 1.24 s via TO_CHAR.
- `import_in` now reads Oracle in chunked batches (`ORACLE_IN_CHUNK` = 500), not one query
  per item: 300 items take ~1 s. `MAX_IMPORT_ROWS` went from 200 to 1000. Two rows for
  the same item are rejected ("Same item as row N").
- **In rows are per item AND year.** `tracking_in_items.year` (SMALLINT, NULL = the cost
  applies to all units ever received). The unique key is now
  `(item_sid, COALESCE(year, 0))`: the COALESCE makes NULL count as one value, so an
  item can't have two all-time rows. `init_database` upgrades an item-only table in
  place (ADD COLUMN, DROP the old constraint, CREATE the index). `import_in` takes an
  optional `year` (2000–2100); duplicates are checked per item+year.
- `POST /in/lookup` now also returns `received_by_year` for each match, e.g.
  `{"2025": 3, "2026": 1}`: posted-receipt qty per calendar year of `POST_DATE`
  (`RECEIVED_BY_YEAR`).
- Tables `tracking_in_items` (unique `item_sid`) and `tracking_out_lines` (unique `line_id`).

- `X-Unlock-Token` added to the CORS `allow_headers` in `app/main.py`. Without it the
  browser's preflight drops the header and every gated call fails in the browser,
  while curl and the unit tests pass. `TestCors` guards it.

Review fixes before the first merge (same 1.0.0, nothing shipped yet):
- Unlock attempts are serialised per user with `pg_advisory_xact_lock`. Before this,
  parallel wrong guesses across workers all read "< 5 failures". Checked against the
  local DB: 8 parallel guesses → 5 recorded, 3 RATE_LIMITED.
- The allowlist query always runs, so "wrong code" and "right code, not listed" cost
  the same.
- A non-string or over-long `code` → 400, not 500. A non-ASCII code is a logged
  failure, not a crash. SIDs, years and UPCs need ASCII digits (`'²'.isdigit()` is
  True, but `int('²')` raises).
- `import_out` rejects the same bill line twice in one request, as `import_in`
  already did.

⚠ `deploy.yml` does not run `init_db.py`. Run it on the server after deploying,
then add allowed codes with `INSERT INTO tracking_system_access ...`.
