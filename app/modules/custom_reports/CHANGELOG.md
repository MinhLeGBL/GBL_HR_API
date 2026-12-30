# Changelog — custom_reports

All notable changes to this module. Versioning per
[CLAUDE.md → Branch & Version Conventions](../../../CLAUDE.md).

## [0.11.0] — 2026-12-29

### Added — items not in Retail Pro in the reconciliation

tracking_system 1.3.0 records items bought outside Retail Pro and their
off-book sales. In a reconciled query only:

- **Imports** adds each item received in the period: receiving = its
  generated UPC (`M000012`), store HQ, cost = unit cost × qty.
- **Sales** adds its off-book sales like converted sales, bill `OFF-5`.
- **Sell-through** counts the item as received and its off-book sales as sold
  against it.
- Its product is the user's pick from Retail Pro's lists (`_manual_product`):
  brand = vendor name, the DCS code split into gender + department as the SQL
  splits it; no category or size, so both are the unknown bucket. Every filter
  is applied in Python, since the SQL never saw these rows.

## [0.10.0] — 2026-12-29

### Added — converted sales in the reconciliation

tracking_system 1.2.0 records returns to supplier and transfers into LOA that
were really sales (`reconcile['converted']`). In a reconciled query only (same
allowlist as 0.9.0):

- **Sales** adds each converted sale in the period as a sale line: net sales =
  the revenue received, on the user's store and date, bill as the tracking
  system labels it (`RTV-2029`, `SLIP-RWR-2494`), no customer (walk-in), FP
  when the revenue is at least 70% of the line's retail value ex VAT (the
  `_IS_FP` rule). Its product is read with `_PRODUCT_COLS`
  (`EngineQueries.PRODUCTS_BY_SID`) so it groups beside Oracle lines. All
  filters apply to it (the SQL pushdown never saw it).
- **Sell-through** counts its units as sold. Received is unchanged: receipts
  are `vou_type = 0`, so neither the RTV nor the transfer took the unit off the
  received side (the user: "not considered returned but still received and
  sold").
- Imports: no change. An ordinary report: no change.

## [0.9.0] — 2026-11-26

### Added — the reconciliation: actual values, for the tracking system's users

The tracking system records where what was actually paid or received differs
from Oracle. A report can now add those differences, so its figures are actual
values. Only users whose own employee code is on `tracking_system_access`
get them (no unlock prompt; the user's call, 2026-11-26).

- **`POST /query`** accepts `"reconcile": true` (a literal `true` only). For an
  allowed user the result is reconciled and carries `"reconciled": true`. For
  anyone else the flag is ignored silently: they get the ordinary report. The
  allowlist is re-checked on every request. If the differences cannot be read,
  the response is 503, never system figures labelled as actual ones.
- **`GET /reconcile`** returns 204 for an allowed user. For anyone else it
  returns `abort(404)`, the same body a missing URL gets. The page asks this
  before turning the mode on, so for others the command does nothing visible.
- **`engine.reconcile`** does the arithmetic:
  - **Sales:** per bill line, by `di.sid`, which is now selected as `line_id`
    in `SALE_LINES`. The tracked difference (entered − Oracle revenue) is added
    to `netSales`. A return is the mirror: subtracted from `returnValue`,
    because the tracker stores returns negated. FP/MD, average bill and ASP
    follow.
  - **Imports:** per unit received, (entered − landed) × the receipt line's
    units, added to `receivedCost`. A row for the receipt's year wins over the
    item's all-years row, so an item tracked both ways is counted once.
  - **Sell-through:** units only, so nothing changes.
- Verified on local data, 2026-11-26:
  - Sales: two tracked lines summing to 17,332,407.40 raised net sales by
    17,332,408 (rounded).
  - Imports, with a synthetic difference for an item received in 2025 and 2026
    (+1,000 per unit for 2025, +10 for all years): exactly 1,148,270 =
    1,122 × 1,000 + 2,627 × 10, on that item's row only.
- Uses `TrackingSystemService.is_user_allowed` / `reconciliation_deltas`
  (tracking_system 1.1.0), lazily imported per the cross-module rule.

### Changed — no limit on the length of a period; it must start on or after 2024-01-01

The user's call: the one-year guard is gone. `POST /query` used to refuse a
period longer than 366 days unless a filter SQL could push down, and that
excluded something, was set; even then the limit was 1830 days. Now the
only rule is `from >= MIN_FROM_DATE` (2024-01-01), where Retail Pro's
history starts. A request before it is a 400 with the new code
**`rangeTooEarly`**. The frontend's calendar already has the same floor
(`DATA_START_ISO`).

Removed with the caps, since they existed only to serve them:
- `MAX_RANGE_DAYS`, `MAX_RANGE_DAYS_FILTERED`;
- `_narrowing`, `universe_lookup`, `_pushable_dims`, and `parse_query`'s
  `universe_of` argument. Validation no longer opens an Oracle connection.
- The codes `rangeNeedsFilter`, `rangeTooLong`, `rangeFilterTooBroad` are
  no longer emitted.

**Unchanged:** filter pushdown (filters still go into SQL wherever they can,
and are what keeps a long report fast), the concurrency cap (2 per worker,
503 `reportsBusy`), and every other validation.

**Cost, measured 2026-11-09:** 3 years unfiltered is 20.62s for `COUNT(*)`
alone, and ~28s end to end. The floor makes that the worst case today, and
it grows by about a year each year. nginx's `proxy_read_timeout 60s` is the
real ceiling: a report past it shows the user a 504 while the query keeps
its worker.

## [0.8.0] — 2026-11-10

### Added — filter pushdown, and multi-year ranges that depend on it

**Filters that SQL can apply are now applied in SQL**, inside the pull,
instead of in Python after it. Measured on production, `COUNT(*)` over the
`SALE_LINES` joins:

| range | unfiltered | `brand = 'AKRIS'` |
|---|---|---|
| 1 year | 6.34s | **0.25s** |
| 3 years | 20.62s | **0.53s** |

End to end through `run_query`, against live Oracle, pushdown on vs off:

| query | on | off | speedup |
|---|---|---|---|
| 1y, `brand=AKRIS`, groupBy store | 1.83s | 7.04s | 3.8x |
| 1y, `customerTier=GOLD`, groupBy store | 0.56s | 7.46s | 13.3x |
| 1y, `brand=AKRIS`, line detail | 0.62s | 7.04s | 11.3x |
| 1y, `department=UNKNOWN`, groupBy brand | 0.50s | 7.13s | 14.2x |

**Eight of the eleven filterable dimensions push down**: `store`,
`brand`, `season`, `gender`, `department`, `category`, `fpMd`,
`customerTier`. Three deliberately do not — see `PUSHDOWN_EXCLUDED`:

- `size` — normalised per brand by `normalize_size()`, a Python table.
- `customerType` — derived, and relative to the period.
- `customer` — **has** a column, and is still held back: `_derive`
  rewrites it to `None` for walk-ins and for the TOURIST aggregation
  record, so a SQL filter would keep rows `matches()` drops.

**`MAX_RANGE_DAYS_FILTERED = 1830` (five years)**, alongside the existing
`MAX_RANGE_DAYS = 366`. A range beyond a year is allowed only when at
least one *pushable* filter narrows it, so a multi-year single-brand
report — now 2.13s for 3 years, 1.02s for 5 — is cheaper than the
one-year unfiltered query that was always permitted. `size`,
`customerType` and `customer` do not unlock it however selective they
look: they run after the full pull, so they would license the long range
without making it cheaper.

**A filter that selects every option does not unlock it.** `split_filters`
only answers whether a dimension *can* go into SQL, not whether the values
picked exclude any row — so ticking every box bought five years at the
price of a filter the request did not actually have. The low-cardinality
dimensions make that easy rather than perverse; measured on production,
2026-11-11:

| dimension | options | picker lookup |
|---|---|---|
| `fpMd` | 2 | free (a constant in `engine.py`) |
| `gender` | 4 | 0.154s |
| `customerTier` | 5 | 0.059s |
| `store` | 6 | 0.111s |
| `department` | 7 | 0.055s |
| `season` | 82 | 0.090s |
| `category` | 125 | 0.169s |
| `brand` | 381 | 0.239s |

`_narrowing()` now compares the selection against the dimension's whole
universe and drops it from the pushable set when it covers everything;
`universe_lookup()` supplies the universes. Refused with the new code
`rangeFilterTooBroad`, whose message **names the offending filter** — a
user who ticked every box does have a filter, so "needs a filter" would
read as a page bug rather than as a fact about their selection, and the
cheap fix (untick something) would be invisible.

Cost of the check: **nothing on an ordinary request.** The lookup is
consulted only past `MAX_RANGE_DAYS`, where it cannot be redundant, and
`universe_lookup()` opens no connection until a dimension is actually
asked about. Verified against live Oracle: every ≤366-day case and every
`fpMd` case resolves in 0.00s; a long-range case that must query takes
0.54–0.96s against a report measured in seconds.

It **fails open**. An unanswerable lookup — no connection, or a failed
query — is treated as "assume it narrows", because this is a cost control
and not an access control: refusing a legitimate filtered report over a
60ms hiccup is the worse failure, and if Oracle cannot answer `SELECT
DISTINCT vend_name` then the report behind it was never going to succeed.

⚠️ The gate still does not judge HOW MUCH a filter removes, only that it
removes something. Three years of `department = RTW` (~79% of lines) is
**14.99s** — inside the worker timeout, and bounded by the concurrency
cap, but not fast. Judging selectivity properly would mean counting rows
first, and the COUNT is most of the query.

⚠️ **The real request ceiling is nginx's `proxy_read_timeout 60s`, not
gunicorn's `--timeout 120`** (found 2026-11-11 on the live vhost). Past
60s nginx returns 504 while the query keeps running, holding its worker
and its Oracle session. Nothing in this release can be known to exceed
that, but the five-year allowance is the first thing that could, so the
number is recorded here rather than discovered later.

⚠️ `parse_query` now validates **filters before the date range**, because
which cap applies depends on them. A malformed filter is still reported as
a malformed filter; only the ordering of the two checks moved.

### Added — a concurrency cap on `/query`

`CUSTOM_REPORTS_MAX_CONCURRENT` (default **2**) in-flight queries per
worker process; beyond that, **503** with `error: "reportsBusy"` and
`Retry-After: 10`.

gunicorn runs `--workers 3` with the default sync worker, so one query
holds one of three processes for its whole duration. Three slow queries at
once left nothing for `/auth/login` — the failure mode was not a slow
report but the entire tool appearing dead. Capping at two leaves a worker
free by construction. It refuses rather than queues: blocking would hold
the very worker the cap exists to protect.

### Added — stable error codes for the two failures the UI translates

`QueryError` now carries an optional `code`, and `/query` returns it
beside the English `error`:

| code | status | when |
|---|---|---|
| `rangeNeedsFilter` | 400 | over a year with nothing pushable to narrow it |
| `rangeFilterTooBroad` | 400 | over a year, filtered, but the filter selects every option |
| `rangeTooLong` | 400 | over five years even when filtered |
| `reportsBusy` | 503 | the concurrency cap is full |

Only these four are emitted. Every other validation error stays prose,
because it names a dimension or a field and reads fine untranslated — and
because a code the frontend does not know would otherwise render as a raw
key path, which is the defect the column labels already had once. The
frontend maps these through an explicit allow-list and falls back to the
server's own words for anything else.

### Verified — pushdown does not change the answer

11 query shapes run against live Oracle with pushdown on and off, covering
all three subjects, grouped and line-detail, `UNKNOWN`/NULL handling, a
mixed push+Python filter, and the FIFO sell-through path:
**11/11 equivalent, 0 regressions.**

Two benign differences, both expected and neither a value change:

- **Row order** differs on 4 of the 11. Oracle's access path changes when
  the predicate moves inside, and line detail has never had a defined
  order in either engine — `mocks/engine.ts` maps lines in insertion
  order too. Identical row *sets* and identical totals.
- **Float associativity** shifts a few ratio measures (`fpSalesShare`,
  `fpShare`) by ~1e-15 relative. Summing the same values in a different
  order is not bit-identical; the figures are rendered to 1–3 decimals.

84 new unit tests — 73 in `test_filter_pushdown.py` and 11 route-level
ones covering the failure shapes below. Module suite 185, backend suite
**1526**. The pushdown predicate is tested by **executing** it
against an in-memory table and comparing row-for-row with `matches()`,
rather than by string-matching the generated SQL — asserting on the text
would pass a WHERE clause that is well-formed and wrong.

⚠️ Every route test that asks for a range beyond `MAX_RANGE_DAYS` now
mocks `get_oracle_connection` away. Past that cap the route consults
`universe_lookup()`, and under `FLASK_ENV=testing` an unmocked call spends
**~1.7s** failing to resolve the Oracle host before returning `None` — it
was half this module's route-test runtime for one test until it was
mocked. The module suite runs in 2.45s.

### Known, not fixed

**Line detail has no deterministic row order** — it never has, in either
engine. Two exports of the same query can differ in order, which makes
diffing them noisy. Pre-existing; pushdown makes it more visible by
changing the order once. Fixing it means sorting detail rows in both the
backend and `mocks/engine.ts`, which is a spec change rather than a
performance one.

## [0.7.0] — 2026-11-05

### 🔴 Security — every route now requires the `CUSTOM_REPORTS` section

`@token_required` → `@section_required('CUSTOM_REPORTS')` on `/query`,
`/dimensions/<dim>` **and `/sizes`**.

These endpoints return company-wide net revenue, the full-price/markdown
margin split, **customer names** and **membership tiers**. The frontend
sidebar already hid the page from users without the section — but a hidden
nav entry is not an access control, and any authenticated employee could
have POSTed a query directly. `@token_required` was what the module
shipped with while it was one narrow size report; it is not enough for the
query engine.

`section_required` already wraps `token_required`, so it replaces rather
than stacks with it.

⚠️ **`/sizes` is a behaviour change for existing callers.** It was
token-only since 0.1.0. Anything calling it with a token but without the
section now gets **403**. It is the same feature and the same section, so
gating it differently would have been the inconsistency — but if a script
calls it, that script needs the section.

### Added — the `CUSTOM_REPORTS` permission section

Registered in `permissions.service` alongside the others. The sections
INSERT is additive (`ON CONFLICT (code) DO NOTHING`), so it reaches an
existing database on the next start.

**No default department grant**, deliberately — like `CRM`,
`BATHROOM_PRICE_CHECK` and `LIVE_COMPARISON`. The user's instruction:
*"we treat this feature like any other, admin or it manager will set the
access for this feature in the access page."*

Two reasons it is not in `_seed_v2_permissions`:

1. It would be **dead code in production**. That seed only runs when
   `section_departments` is empty, which it has not been since the v2
   migration — its own comment explains why re-seeding is dangerous
   (a re-inserted department grant admits the whole department and would
   undo narrowing done through the access page).
2. It would be the wrong default for data at this sensitivity.

⚠️ **CONSEQUENCE, so it does not read as a bug on first deploy: the page is
invisible to every non-admin until someone grants the section.** Admins
resolve to all sections — but see the migration note below, because that
resolution is itself a SELECT over the `sections` table.

### Deployment

⚠️ **`init_db.py` IS REQUIRED. The section row does NOT appear by itself.**

`init_permission_tables()` is called only from `scripts/database/init_db.py`
(verified 2026-11-06: no other caller, and nothing in `app/main.py` runs it).
`deploy.yml` does not run that script either — see `DEPLOYMENT.md`, "Database
migrations are NOT automatic", the same gap that caused the CR #82
pins-don't-persist incident.

Skipping it does not merely leave the default ungranted. `get_user_permissions_v2`
builds every answer from `SELECT code, name FROM sections WHERE is_active`, so
with no row:

| | result |
|---|---|
| any non-admin | 403, no grant is possible — the access page has nothing to grant |
| **an admin** | **403 as well**, because "admin → all sections" means all rows IN THAT TABLE, and there are none for this feature |
| the sidebar | no entry, for anyone |

So the feature is not "locked down pending a grant"; it is inert for everyone
including the person who would grant it, and it looks like a broken deploy.

Measured, not inferred — 2026-11-06, admin token against a live backend, the
section row's `is_active` flipped either side of the same request:

```
is_active = FALSE   GET /custom-reports/dimensions/store -> 403
is_active = TRUE    GET /custom-reports/dimensions/store -> 200 ["HQ","RHN",...]
```

1. Deploy, then run `python scripts/database/init_db.py` (idempotent —
   `ON CONFLICT DO NOTHING`). This is what creates the section row.
2. An admin or IT manager grants `CUSTOM_REPORTS` on the access page.
3. The frontend needs **no** env var: `MOCK_MODE` now defaults to the live
   API (it defaulted to the mock until today, which would have shipped
   invented figures — see the frontend change note).

## [0.6.0] — 2026-11-05

### Added — the QUERY ENGINE (CR #1)

`POST /api/v1/custom-reports/query` and
`GET /api/v1/custom-reports/dimensions/<dim>`.

Not a report. One engine over three subjects — **sales**, **imports**,
**sellThrough** — driven by a date range, a filter set, and a user-chosen
group-by of up to three dimensions. Roughly a dozen of `scripts/reports/`'s
one-off generators are this same query with the filters and grouping
hardcoded.

> ⚠️ **The specification is in the frontend.** This feature was built
> frontend-first on the user's instruction, so
> `GBL_MASTER_FRONTEND/src/features/custom-reports/mocks/engine.ts` is an
> executable spec that 868 frontend tests run against. The new
> `engine.py` mirrors it function for function — `facts_for` / `factsFor`,
> `value_of` / `valueOf`, `matches`, `accumulate`, `measure_value`,
> `notes_for` — so the two can be held side by side. The request contract
> is in `GBL_MASTER_FRONTEND/docs/cr/custom_reports.md`.

**New files:** `engine.py` (the engine), `EngineQueries` in `queries.py`
(four line-grain pulls). `/sizes` is untouched and keeps working alongside:
its FIFO days-to-sell has no equivalent in the engine.

#### Architecture — one line-grain pull per subject, grouped in Python

SQL does the date bound and the joins; it does **not** do the `GROUP BY`.
Three reasons, in order of weight:

1. **Two dimensions are not SQL-expressible.** `size` is normalised through
   `normalize_size()` (a per-brand Python table) and `customerType` is
   new-vs-returning *relative to the period*. Both would come back raw and
   be re-grouped anyway, so a SQL `GROUP BY` could only ever cover part of
   the vocabulary — and a half-SQL half-pandas grouping is two code paths
   that have to agree.
2. **Line detail needs the lines regardless**, so a SQL grouping engine
   would be a second implementation of the same measures.
3. **The volume does not justify anything cleverer.** A full year of sale
   lines is ~12.8k rows (2024: 16,557 · 2025: 16,125 · 2026-to-date:
   12,804); all 1,041 posted receipts ever are 33,182 lines.

#### Measured against production (read-only, 2026-11-05)

| query | rows | time |
|---|---|---|
| sales, 1 month, grouped by brand | 119 | 2.4s |
| sales, 10 months, grouped by brand | 236 | 5.6s |
| sales, 10 months, three groupings | 2,813 | 5.9s |
| sales, 10 months, **line detail** | 12,802 | 6.2s |
| imports, 10 months | 106 | 2.0s |
| sell-through, 10 months | 106 | 1.7s |

Pickers: 0.4s–3.0s (`customer` is the slowest at 5,585 values).

**Two performance findings, both measured rather than guessed:**

- **The `first_buy` LEFT JOIN cost 26 of 35 seconds.** Folded into
  `SALE_LINES` the pull took 35.10s; without it, 8.93s; the same aggregate
  **standalone takes 1.75s** and returns 5,142 rows. The optimiser re-ran
  the whole-history aggregate per driving row instead of materialising it
  once. It is now `CUSTOMER_FIRST_BUY`, fetched separately and joined in
  Python — **and skipped entirely unless `customerType` is grouped or
  filtered**, which is safe because a dimension that is neither cannot be
  reached by any column, group key or filter test.
- **`arraysize` cost another 4 seconds.** At the driver default a
  12,802-row pull took 8.93s; at 5,000, 5.12s — against 4.91s for a bare
  `COUNT(*)` over the same joins, so transfer is now ~0.2s and what remains
  is the query. Measured through the SSH tunnel from a workstation, so it
  is an upper bound on the deployed figure.

#### ⚠️ Reconciliation with the live-comparison dashboard — it reads LOW, by design

Same period (2026-01-01 → 2026-10-31), engine against
`reports.period_totals`:

| measure | `reports` | engine | delta |
|---|---|---|---|
| net sales | 196,346,486,795 | 195,935,978,458 | **−0.209%** |
| units | 15,274 | 15,246 | −0.183% |
| bills | 5,389 | 5,376 | −0.241% |
| FP revenue | 171,306,499,089 | 170,937,466,584 | −0.215% |

**This is a scope difference, not a defect in either module.** The engine
filters `is_held = 0 AND receipt_type IN (0,1) AND status = 4` (matching
`/sizes` and `commission`); `reports` filters none of the three.

The divergence is small for a reason worth recording: **`INVC_POST_DATE` is
NULL on every status-2 and status-3 document** — all 41,480 such lines — so
any query bounded on that date has already dropped the unposted ones, and
`status = 4` is implied by having a date at all. What is left is
`is_held = 1 AND status = 4` (50 lines in all history) plus
`receipt_type NOT IN (0,1)`: 0.00% of 2023, 0.02% of 2024, 0.12% of 2025,
0.22% of 2026.

Separately, `reports.total_revenue` **nets returns** over a 30-day tail
(189,085,084,811 for the same period) while the engine carries them
alongside, so that figure reads ~3.5% below the engine's `netSales`. The
`noteReturnsNotNetted` note says exactly this to the reader.

#### Returns — the `weekly_report` shape

Carried as `returnValue` / `returnedUnits`, **positive**, never folded into
`netSales` / `units`. The user's call, and a real choice: four conventions
already exist here and none is wrong — `reports` nets revenue but not
units, `commission` and `account_payable` net both, `crm` and
`custom_reports/sizes` exclude outright.

Two reasons the netting options were rejected, the second measured: a
return has no discount rate so it has no FP or MD side, and netting it into
`netSales` while the components stay sale-only puts `fpSales + mdSales` at
**107.1% of the total, on 13 of 14 brands**.

Consequences kept rather than papered over:
- `fpSales + mdSales == netSales` and `fpUnits + mdUnits == units` hold
  **exactly** over the sale-only population (asserted in tests).
- `bills` counts **sale** bills, matching `reports`, so a returns-only
  document shows as a row with `bills = 0` when grouping by bill.
- **Sell-through skips returns outright** — a unit that came back was not
  sold through. Agrees with the shipped `/sizes` (`item_type = 1`).

#### Sell-through — the cohort rule, and the FIFO model behind it

**Both sides are bounded by the period** (the user's rule): the period picks
the receipts, and counts only those receipts' own sales that also fall
inside it. The alternative — a cohort's sales whenever they happened — was
rejected for cross-tab consistency.

⚠️ **Retail Pro carries no link from a sale line to the receipt that
brought the unit in.** The attribution therefore has to be *constructed*,
and this uses FIFO per `item_sid` (oldest open receipt line first), the
same rule `/sizes` uses for days-to-sell. **It is a model, not a fact:**
two receipts of one SKU in the same period cannot be told apart and the
older absorbs the sales. Every grouping the engine offers is coarser than
`item_sid` except `receiving` itself, so a per-brand or per-category rate
is unaffected; grouping **by** `receiving`, or reading line detail, is
where the model shows.

A sale attributable to no in-period receipt is **dropped**, which is what
keeps the rate at or below 100%. And stock landing late in the period has
had almost no time to sell inside it, so a **short period reads low by
construction** — disclosed by `noteSellThroughCohort`.

#### A dimension that does not apply is REJECTED, not ignored

`VOUCHER` / `VOU_ITEM` carries no customer and no discount, so a customer
or FP/MD filter on imports is a *nonsense* query rather than an empty one;
and sell-through is sold ÷ received, so filtering only the numerator
returns a **wrong ratio** rather than a narrower one. Both 400.

#### Fixed on the way through

- **Shoe sizes were being translated as clothing.** `normalize_size()` keys
  its pass-through on `'WSHO'` / `'MSHO'`, but the engine's `department`
  has the gender prefix stripped, so it was handed `'SHO'` and missed:
  `normalize_size('38', 'AKRIS', 'SHO') == 'M'` against
  `normalize_size('38', 'AKRIS', 'WSHO') == '38'`. The pulls now carry the
  raw `dcs_code` alongside the split gender and department.
- **`VOU_ITEM.COST` is a UNIT cost**, verified against
  `INVN_SBS_ITEM.COST` on qty>3 lines. `receivedCost` is `cost × qty`;
  summing `cost` alone understates by 21% (293.4B against 372.6B over all
  receipts).
- **`category` is the THIRD segment of `DESCRIPTION2`, not the last.**
  Last-segment looks better on coverage and is worse: `DESCRIPTION2` is
  sometimes two segments (`OWH-TSH`, `ULJ-DRS`) whose tail is an
  *abbreviation*, so it would file those beside `TSHIRT` and `DRESS` — one
  category in two buckets. Occurrence 3 is NULL on 66 of 15,478 2026 sold
  units (0.43% → the `—` bucket); last-segment is NULL on 4 but splits 63
  units into synonym buckets. An honest unknown beats a plausible
  duplicate.
- **`VOUCHER.ARRIVED_DATE` is NULL on all 1,041 posted receipts**, so the
  receipt date is `POST_DATE`.
- **`CUSTOMER.INFO1` holds the membership tier** (DIAMOND 291 · MEMBER
  1,925 · GOLD 195 · STAFF 1). Not `LTY_LVL_SID`, which is NULL on all
  6,517 customers — `LTY_LEVEL`, `LTY_CUST_LVL_HIST` and
  `LTY_CUST_CENTRAL` are all empty tables.

#### `GET /dimensions/store` — stores with ACTIVITY only

The user's call. `rps.store` has nine rows, but three of them have **zero
sale lines and zero receipt lines in all history**:

| store | sale lines | receipt lines |
|---|---|---|
| HQ | 609 | 33,170 |
| RHN | 14,606 | 0 |
| RWT | 14,557 | 7 *(Dec 2023 setup)* |
| RWD | 9,068 | 5 *(Dec 2023 setup)* |
| RWR | 7,030 | 0 |
| RWP | 2,150 | 0 |
| **LOA / RWL / DEMO** | **0** | **0** |

Offering those three is a filter value that can only ever return an empty
result — the "control no data could ever trigger" shape, and `DEMO` is not
a shop at all.

"Activity" is defined as **the scope this engine reports on**, not mere
existence in a table: a store is offered iff one of the two pulls could
return a row for it. **Either document type counts** — HQ takes
essentially all receiving against only 609 sale lines, so a sales-only
definition would nearly have dropped it.

Unbounded by date, like every other picker: a store that sold nothing this
quarter must still be offered, or the filter cannot reach the rows you are
about to widen the range to find.

Three formulations were measured and all returned the same six stores; the
`UNION` of the two document scopes has the cheapest plan (126ms against
202ms for correlated `EXISTS` on a warm cursor; 1.88s against 2.22s end to
end). ⚠️ It is still **~1.5s dearer than a plain `SELECT DISTINCT`**
(0.4s), because proving activity means touching DOCUMENT and VOUCHER —
paid once when the filter panel opens.

#### Raised back to the frontend

- **`size` is declared `kind: 'multi'`** (a checkbox list) but the picker
  returns **367 values**, including unmapped hybrids like `1/36` and
  `1/UK4.5`. It wants `typeahead`.
- **Grouped-row sort key.** The frontend sorts by `netSales`, which is
  always 0 on imports and sell-through, making that sort a no-op there.
  The engine sorts each subject by its own headline measure instead —
  `receivedCost` for imports, `receivedUnits` for sell-through.
- **No row cap was added.** A year of line detail is ~17k rows, well inside
  what the browser pages; a cap would be a limit with nothing to limit.

## [0.5.0] — 2026-11-05

### Changed
- `/sizes` now groups by **(brand, department, normalized_size)** instead of
  (brand, size, season). Raw `invn_sbs_item.item_size` is not comparable
  across brands — AKRIS `36` is FR 36 (= **S**) while MARNI `36` is IT 36
  (= XS) — so grouping the raw label scattered one physical size across
  several rows. *(Corrected 2026-11-05: this line read "= M". The point
  stands — one label, two sizes — but `RTW_NUMERIC_TO_LETTER['FR']['36']`
  is `'S'`, and `'M'` is FR 38. The same slip is in the frontend's
  `constants.ts`.)*
- `FOCUS_BRANDS` is no longer applied by default. Pass the list explicitly
  for the previous behaviour.

### Added
- `normalize_size(raw_size, brand, department)` — translates a numeric label
  through the brand's sizing system, keeps shoe departments' EU numerics
  as-is, takes the letter half of merchant-prenormalised hybrids (`40/M`,
  `L/XL`), and passes anything unmatched through as its raw value so it
  surfaces as an unmapped bucket rather than landing in a wrong one.
- `is_meaningful_size()` — drops NULL, empty and one-size labels.
- `BRAND_SIZE_SYSTEMS`, `RTW_NUMERIC_TO_LETTER`, `SIZED_DEPARTMENTS`,
  `SHOE_DEPARTMENTS`.

### ⚠️ The mapping is PROVISIONAL — not ratified
Stated by the user when adopting it: the normalisation *"is still in testing
and is not officially recognize yet"*. Two specifics a reader must know
before trusting a row:

- `BRAND_SIZE_SYSTEMS` declares a sizing system for **13 brands**. Every
  other vendor falls through to `DEFAULT_SIZE_SYSTEM = 'IT'`, which is a
  guess rather than a vendor-published chart.
- `RTW_NUMERIC_TO_LETTER` follows modern luxury-fashion industry
  convention — a judgement, not per-brand size charts.

So a normalised size is a useful **grouping**, not a fact about the garment,
and anything built on it must say so WHERE IT IS READ. The frontend does:
the `size` dimension carries `caveatKey: 'caveatSizeNormalised'`, which
surfaces as a note on any result grouped or filtered by size.

### Notes
- Recovered from `stash@{1}`, where it had been living on this machine
  alone — invisible to every other checkout and lost with the clone.

## [0.4.0] — 2026-05-21

### Changed
- `/sizes` now drops "catalog ghost" SKUs by default — items whose
  `invn_sbs_item.first_rcvd_date` is `NULL` (never physically received).
  These SKUs were inflating `sku_count` without contributing to any qty
  metric. For SS25+SS26 focus-brand scope this removed 20 SS25 + 42 SS26
  master-only entries (e.g. ALEXANDER MCQUEEN SS25 sizes 26/27/28 jeans
  registered 2024-12-03 with `first_rcvd_date IS NULL` after 17 months).
- New `include_never_received` parameter on both the service method
  and the `?include_never_received=true` query string opts back in to
  the previous behaviour (ghost SKUs included with all-zero qty metrics).
- `scripts/reports/generate_size_report.py` now accepts
  `--include-never-received`.

### Internals
- `SIZE_REPORT_ITEMS` query selects `i.first_rcvd_date` so the filter
  can be applied in pandas rather than templated into SQL.

## [0.3.0] — 2026-05-21

### Added
- CLI export script `scripts/reports/generate_size_report.py` that runs
  the size-by-brand-season report and writes the output to
  `document/reports/size_report_<seasons>_<YYYY-MM-DD>.xlsx` (+ a `.csv`
  by default). The Excel file has two sheets: `Size Report` (the rows)
  and `Metadata` (filter parameters + grand totals).
- Script flags: `--seasons`, `--brands` (`*` for all), `--format`
  (`xlsx` / `csv` / `both`), `--out-dir`, `--no-zero-sales`.
- Both `scripts/reports/` and `document/reports/` are gitignored, so
  generated files stay local-only.

### Notes
- Excel output uses `openpyxl`. Header row is frozen and columns are
  auto-sized for readability.
- `--no-zero-sales` drops rows with `sold_qty = 0` (the 59 SS26 rows in
  the current focus-brand snapshot are mostly zero-sale "new arrival"
  groups — useful to exclude when reading the report by hand).

## [0.2.0] — 2026-05-21

### Changed
- `/sizes` now filters to a curated `FOCUS_BRANDS` list by default
  (13 brands: AKRIS, AKRIS PUNTO, ALAIA, ALEXANDER MCQUEEN, COURREGES,
  ELEVENTY, IBLUES, JIL SANDER, KHAITE, MAISON MARGIELA MM6, MARELLA,
  MARNI INTERNATIONAL S.A, THE ATTICO). ELEVENTY and THE ATTICO have
  no SS25/SS26 items today but are kept in the list for future seasons.
- Single-brand query param `?brand=X` replaced with multi-brand
  `?brands=A,B,C` (comma-separated `vendor.vend_name` values).
- Pass `?brands=*` to disable the focus-brand filter and return every
  brand (previous v0.1 behaviour).
- Response now includes a `brands` field echoing the resolved filter
  (the `FOCUS_BRANDS` list when no override, or `null` when filter is
  disabled via `?brands=*`).

### Notes
- Vendor-name resolution for common aliases is encoded in `FOCUS_BRANDS`:
  AMQ → ALEXANDER MCQUEEN, MARNI → MARNI INTERNATIONAL S.A,
  MM / MM6 → MAISON MARGIELA MM6 (single vendor row in `rps.vendor`).

## [0.1.0] — 2026-05-21

Initial release. Pre-1.0 — the API may still change while the reports
catalogue grows.

### Added
- `GET /api/v1/custom-reports/sizes` — Brand × Size × Season report.
  - Per (brand, size, season): `imported_qty`, `sold_qty`,
    `on_hand_qty`, `sell_through_pct`, `avg_days_to_sell`, `sku_count`,
    `units_matched`.
  - `avg_days_to_sell` is FIFO unit-matched: each sold unit is paired
    with the oldest available receipt batch for the same SKU, and the
    average is taken across all matched units in the group.
  - Query params: `seasons` (default `SS25,SS26`), `brand`, `size`.

### Notes
- Receipts source: voucher events with `vou_class=0`, `slip_flag=0`,
  `held=0`, `status=4`, `vou_type=0` (positive receipts only — vendor
  returns excluded for cleaner FIFO).
- Sales source: document line items with `item_type=1` (sales only —
  customer returns excluded for cleaner FIFO).
- Receipt date = `voucher.post_date`. Sale date = `document.created_datetime`.
- Sold units exceeding total receipts for an item (data anomaly) are
  dropped from the FIFO output but still count in `sold_qty`.
- `units_matched` ≈ `sold_qty` is a sanity check — large divergence
  flags incomplete receipt history for a SKU (likely items received
  before the period covered).

### Open follow-ups
- Median days-to-sell (currently avg only).
- Period filter on sales (currently all-time within the selected seasons).
- Refactor to share the receipt/sale event pull with sale_through.
