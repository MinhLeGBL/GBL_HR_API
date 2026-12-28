# Changelog — account_payable

All notable changes to this module. Versioning per
[CLAUDE.md → Branch & Version Conventions](../../../CLAUDE.md).

## [3.8.0] — 2026-12-24

### Fixed — release matches commission's withholding

Commission withholds, for a month's charge bills, the commission on what each
bill still owes at the end of that month. Release now gives back exactly that:

- **A payment dated in the bill's own sale month releases nothing** — it was
  never withheld. Before, it released too (about a third of cash payments
  fall in their bill's month), which would pay that commission twice once
  rates exist.
- **Split-tender bills release their charge share only.** Many bills put
  only part of the sale on account. Paying the
  whole charge released all of the items' commission; it now releases
  net_charge / net item revenue of it — what commission withheld.
- **Held back (employees view)** = commission x still owed / net item revenue
  (was / the charge, which over-stated split-tender bills the same way).
- New `AccountPayableService.owed_at_month_end(year, month)` (store
  `snap_owed_at_month_end`): month-end balances for commission's withholding
  (commission 3.3.0), from the latest run. None without a run.

Rates are unchanged: a bill's sale-month rate from `payable_bill_rates`; a
missing one releases 0 until that commission month is calculated and
Calculate is pressed again.

Production check (read-only): 0 conflicts; release moves only where these
rules apply, plus months whose rates were saved after the last run.

No schema change.

## [3.7.0] — 2026-12-23

### Added — keep a late return on its bill, by hand

User rule (2026-12-23): by default a returned item leaves its bill — the
latest status, which is what assigning works from — whatever the return date.
A date-aware automatic rule was built and rejected. But a return known to come
after the bill was paid can be marked by hand.

Case: a bill paid in full by one payment, then one item returned months later
into the customer's account. The tool showed the bill short by that item and
the same amount of the payment unassigned.

- New table `payable_return_overrides` (return_doc_sid PK, bill_sid, reason,
  set_by, set_at). No endpoint or UI: rows are set by hand.
- `fold_returns(..., kept_returns=)`: a listed return takes nothing off its
  bill, and what it put in the account is real money (never stripped from a
  later account-funded payment). Commission still follows kept items only.
- Every ledger read passes the list (`store.load_return_overrides`).
- Production dry run (read-only), one return marked and its payment mapped in
  full: only that customer moves — the bill shows fully paid, the payment's
  unassigned amount drops to 0; 0 conflicts.
- **Schema change: run `AccountPayableService().init_database()` after deploy.**

## [3.6.0] — 2026-12-22

### Changed — a fully paid item takes no more money, picked or by default

User rule: once other payments have paid an item in full, it can no longer be
selected, and a payment drafted without picking items (the default,
proportional mapping, which is also what every suggestion is) must not put
anything on it either.

- New `calculation.item_coverage(revenues, net_charge, rows)` — one source for
  how a bill's payment rows cover its items. Priority rows cover exactly what
  they assign and go first; proportional rows then spread over the items still
  outstanding only, in proportion to what is outstanding on each (reach =
  amount × total revenue / net charge). With no priority row on the bill this
  equals the old revenue × amount / net charge, and proportional rows stay
  order-independent.
- Calculate: proportional release per line = covered / item revenue (was
  amount / net charge for every line). All payment rows count toward coverage,
  gift certificates included; release still comes from cash/card only.
- `GET /bills/<sid>/items` `paid_elsewhere` / `outstanding` use the same maths.
- `POST /reconcile` refuses a priority list that names an item with nothing
  outstanding: "Item X is already fully paid by other payments' drafts and
  cannot be selected" — even when the other picked items could absorb the
  amount.
- Production check (read-only, 2026-12-22): old vs new Calculate on live data —
  release 500,000 both, 0 conflicts both; the one bill with item-picked drafts
  has no default row on it, so nothing moves today. No schema change.

## [3.5.0] — 2026-12-21

### Added — per-item outstanding in the item picker; priority fill respects it

Case (Customer B, bill #2436): payments #2443 (22,348,300) and #2444
(90,000) both pay item 223768 (22,438,300). After #2443 was drafted to that
item, #2444's picker still showed the item's full revenue, and the save check
capped each item at its full revenue too, ignoring other payments' drafts.

- `GET /bills/<sid>/items?payment_doc_sid=` — each line gains
  `paid_elsewhere` (what the drafts of every OTHER payment put on that item)
  and `outstanding` (revenue − paid_elsewhere, never below 0). The named
  payment's own draft is left out, so re-editing it does not count against
  itself. Priority rows count `amount_assigned`; proportional rows cover each
  line by amount / net charge (net charge from the last run, else the sum of
  kept revenue) — the same factor the release maths uses.
- `POST /reconcile` priority fill: each item takes at most its `outstanding`
  (not its revenue), so the excess spills to the next picked item; if the
  picked items cannot absorb the amount the save is refused with
  "exceeds what is still outstanding (…) on the selected items".
- Read-only, no schema change. Drafts of payments dated after this one count
  too: two payments can never put more on one item than its revenue.

## [3.4.0] — 2026-12-18

### Changed — a payment only pays bills posted on or before its own day

User rule (2026-12-18): an outstanding bill always comes before the payment
that pays it; a bill posted after the payment is not a valid target. (Until
now the engine allowed prepayment.) Compared by day, so a bill and payment
posted the same day are fine.

- `calculation.bill_after_payment(bill_date, payment_date)`.
- Engine: a draft row to a later bill is a new conflict
  `bill_after_payment` (blocks Calculate; the preview / baseline skip it).
- `GET /payments`: suggestions never offer a later bill (note or oldest).
- `POST /reconcile`: refuses a later bill ("… was posted on …, after this
  payment …"), also with "other customers" ticked.

Production check (read-only, 2026-12-18): 0 of the 47 live draft rows map a
payment to a later bill. No schema change.

Tests: `TestDateOrder` (later bill → conflict, same day OK, preview skips),
service (save refused, suggestion skips a later note-named bill).

## [3.3.0] — 2026-12-18

### Changed — returned items leave their bill; an exchange is a bill of its own

3.2.0 netted a return credited to the account as a credit line on the bill,
so #1144 still read 590,403,200 and listed the returned items. User decision
(2026-12-18, after checking with accounting): when items of a bill come back,
**the bill itself loses them**, and the new items of an exchange are a
**separate outstanding bill**. Customer F: #1144 → 449,168,050 (7 kept
items); exchange #1175 → its own bill of 61,771,500 (the 2 new items);
#1306 is worth 510,939,550 and is assigned across both.

- `ORACLE_REF_LINKED_DOCS` gains `charge_net`, `returned_value`, `sold_value`
  (Σ ROUND(qty × price) of item_type 2 / 1, the item reads' basis) and
  `other_tenders` (money paid on the doc other than Charge / account).
- `calculation.fold_returns` replaces `fold_account_returns`. Per return or
  exchange against a bill, in date order:
  1. the bill's amount drops by the returned items' value, capped at its
     charge (a bill mostly paid at sale: the rest is real money back). The
     bill keeps `retail_pro_charge` and `item_returns` [{doc, value, amount}];
  2. the doc becomes a bill of `sold − paid on doc − real return value left`
     (`exchange_of` = its source bill), replacing its own Retail Pro row
     (a Charge credit, or an exchange's small net Charge);
  3. real return value not used and not deposited stays customer credit;
  4. the part of an account deposit that came from the debt is taken off the
     next account-funded payments (as 3.2.0), FIFO.
  A bill whose items all came back ends at 0 and leaves the ledger.
- Every item read uses kept lines only (`service._kept_items`): bill detail
  (`items` = kept, new `returned_items`), the item picker, employee bills
  and the per-item assignment check. Bill detail and statement bill entries
  carry `retail_pro_original` / `retail_pro_amount`, `item_returns`,
  `exchange_of`.
- Engine: returned lines of every ref-linked doc are netted
  (`calculation.return_refs`), so commission follows kept items only.

**Schema:** `payable_snap_bills` gains `retail_pro_original`, `item_returns`,
`exchange_of` (`ADD COLUMN IF NOT EXISTS`, in `init_database`). Run the
module's `init_database()` after deploy, then **Calculate** (the stored run
predates this model).

Production dry run (read-only, 2026-12-18, the 32 live drafts): 0 conflicts;
16 bills changed — #1144 449,168,050 + #1175 61,771,500; Customer G #391/#396,
#678, #1359, #1419/#1430, #1750, #2561, #3545; Customer A #3015, #3028/#3063,
#3067; Customer J #1779; fully returned #1729, #3573, #4352, #2167
leave the list. #1306 590,403,200 → 510,939,550; #700, #1363 → 0.

Tests: `TestFoldReturns` (13, replacing 3.2.0's `TestAccountReturns`), service
(exchange view + suggestion across both bills, bill detail / picker / statement
kept-vs-returned), init DDL count 27.

## [3.2.0] — 2026-12-18

### Changed — a return always lowers its bill's debt, even when Retail Pro credits the customer's account

Some returns and exchanges against a charge bill put their credit in the
customer's account (**Payment on Account**) instead of taking it off the
debt. Retail Pro later pays the debt from the account for the full original
amount, so AP showed the customer paying for the items she returned — e.g.
Customer F: bill #1144 590,403,200; exchange #1175 (25/11/2024) returned 3
items and put 79,463,650 in her account; she transferred 510,939,550 (#1288);
#1306 then paid 590,403,200 from the account.

User decisions (2026-12-18): show the **net** debt — the return lowers the
bill on its date, with no "credit to the account" line — whatever later
happens to the credit; account money that is not a return credit works as
before; commission is released only on items the customer kept.

- New `ORACLE_REF_LINKED_DOCS`: posted docs whose `REF_SALE_SID` is a charge
  bill, with their Payment on Account net, Charge legs and returned lines.
- `ORACLE_ALL_CHARGE_LEDGER` gains `account_funded` (the positive Payment on
  Account leg of each doc).
- `calculation.fold_account_returns` (run in `repository.fetch_ledger_events`,
  so the engine, overview, statement, Assign and commission all see it):
  1. a ref doc with an account credit and no Charge leg becomes a **return**
     row on its bill (net debt, releases nothing);
  2. per customer in date order, a payment funded from the account first uses
     up the return credits waiting there — that part comes off its amount
     (it was already counted as the return). Oldest credit first.
- `GET /payments`: such a payment shows its real money as `amount` (and caps
  cash/card to it), plus `retail_pro_amount` and `return_credit` {amount,
  returns: [{doc_no, date, bill_doc_no, amount, ...}]}. A payment made only of
  return credit has nothing to assign and leaves the list. Draft save checks
  against the real money.
- Commission: returned item lines of **every** ref-linked doc are netted from
  the bill's items (`calculate(extra_return_refs=...)` covers exchanges that
  added debt and are not return events), so release follows kept items only.

Production (read-only, 2026-12-18): 5 account returns folded (#1175 → #1144,
#697 → #678, #1362 → #1359, #3875 → #3573, #3614 → #3067); #1306 590,403,200
→ 510,939,550 assignable; #700 and #1363 (pure return credit) leave Assign;
#1144 with #1306 mapped → returned 79,463,650 + paid 510,939,550 = 0 owed, items
net to the 7 kept (449,168,050). None of the 32 live drafts is on an affected
payment. No schema change.

Tests: `test_calculation.py::TestAccountReturns` (+8), `test_service_v3.py`
(+2: Assign view; draft save capped at the real money),
`test_repository_and_store.py` (ledger row gains `account_funded`).

## [3.1.0] — 2026-12-18

### Added — draft preview in the Assign tab

Drafts still count only after **Calculate**, but the Assign tab now sees
what they would do. `GET /payments` dry-runs the Calculate engine over every
current draft, void and remake in date order (balances only — no item or
rate reads, nothing written) and returns:

- `bills[].preview_remaining` — what the bill would still owe after all
  current drafts (and confirmed history, returns and voids).
- `payments[].allocations[].preview_applied` — how much of that draft row
  the preview could actually apply (less than `amount` when earlier
  payments already paid the bill — what Calculate would flag).

The frontend hides bills other drafts fully clear and shows the after-drafts
amount on partly cleared ones; for the selected payment it adds back the
payment's own `preview_applied`, so its own draft never hides its bills.

The bill list follows the preview too: a bill is listed while it still
owes something after the drafts, or while a draft names it (it used to
drop any bill the last run found paid, even if its draft was later
removed).

Suggestions now use the same preview (`preview_remaining` + the payment's
own applied amount) instead of "last run remaining minus changed drafts",
so they respect date order, returns and voids.

Tests: `test_service_v3.py` (+4: the bill list follows the preview; remaining after other drafts with the
suggestion following it and nothing written; date order and partial fit;
voids counted, remakes skipped). Additive response fields — no breaking
change, no schema change.

## [3.0.1] — 2026-12-18

### Fixed — Assign tab missed payments older than 24 months

`ORACLE_CHARGE_PAYMENTS` (the Assign tab's list) took only payments posted
in the last 24 months, while the ledger behind the overview, statement and
Calculate takes **every** document of a customer with a charge bill in the
last 24 months. Older payments showed as "unassigned" in a customer's
statement but could not be found in Assign — 23 of 99 in production on
2026-12-18 (e.g. Customer O's #554 of 2024-05-05), 4 of them with
drafts saved before they aged out (#1039, #1070, #1088, #1130) that could
no longer be seen or edited. The list now uses the ledger's own
`active_customers` scope, with no date floor on the payment itself.
Production check after the change: 99 ledger payments, 99 listed.

- Test: `test_repository_and_store.py::test_payment_list_has_the_ledger_scope`.
- No schema change.

## [3.0.0] — 2026-12-17

### BREAKING — drafts + Calculate replace the live replay

Assignments no longer count the moment they are saved. They are drafts.
A manager presses **Calculate**, which replays every payment, return and
void in date order and, only if every assignment fits, stores the result
as a snapshot. Every read and commission's release read that snapshot.

Version 2.6.0 (the date-order fix of the old live replay) was never
released; its fix is part of the new engine.

#### Why

- **Order.** Before, every Retail Pro auto-linked document was applied
  ahead of the manual assignments, whatever the dates. An earlier manual
  payment could be left with a leftover that never reconciled.
- **Returns released commission.** Only returns carry REF_SALE_SID (all 9
  of them; 0 payments). They were replayed as cash payments.
- **Everything was live.** Every read replayed the whole Oracle ledger.
  A save took effect at once, before the person had finished. Loaders
  failed open, returning `{}` silently. IN lists had no 1000-item guard,
  and nothing took a lock.

#### The engine — `calculation.py` (new, pure)

- One chronological pass over all customers, by posting time, then
  doc_no. All bills exist before the walk.
- **Payment** (receipt_type 0): applies its REF link if it has one (none
  today), then its saved rows in save order.
- **Return** (receipt_type 1): a credit on its REF bill. Anything left
  over is customer credit. It **releases no commission**.
- **Voids** apply after all payments and returns, oldest first.
- **Remake**-tagged payments are skipped.
- **Conflicts block the run:**
  - a row not fully applied;
  - a bill that is not in the ledger;
  - a void larger than what is left;
  - a blocked REF link.

  Each is listed with what was wanted and what was applied.
- **Release maths unchanged** (CR #66/#69/#72), except for returns.
  Returned lines are netted out of the bill (matched by UPC and employee),
  and the proportional factor is `applied / (original − returned)`. A bill
  paid off after a return releases exactly the kept items.
- **Employees:** unpaid sales share = remaining × the employee's share of
  the bill's net revenue. Held-back commission = the release maths on the
  unpaid fraction.

#### Drafts — `store.py` (new)

- The assignment tables keep their schema; their rows are now drafts.
- Every draft write appends a row to **`payable_change_log`** in the same
  transaction. Pending changes = log rows after the last successful run.
- Draft writes take `pg_advisory_xact_lock(hashtext('ap:'||payment))`, or
  `'ap:bill:'||bill` for voids.
- **`POST /reconcile` checks the payment side only:**
  - the payment exists;
  - the bills are charge bills of the payment's customer (unless
    `allow_other_customer`);
  - Σ ≤ the payment amount;
  - the cash/card and gift-certificate caps, now always checked;
  - priority items fit.

  It does **not** check bill balances: Calculate does that, in date order.
  An identical save is a no-op and is not logged.
- **Void:** checked only against the bill's original amount. New
  `DELETE /bills/<sid>/voids/<void_id>` removes one.
- **Remake:** tagging drops the mapping. Saving a mapping on a tagged
  payment is refused.

#### Calculate — `POST /calculate` (manager)

1. Takes a session advisory lock, `ap:calculate`. If another run holds it,
   the response is 409 `busy`.
2. Reads the drafts and the change-log cutoff in one REPEATABLE READ
   transaction.
3. Loads Oracle **strictly**: any failure aborts the run, and nothing is
   written.
4. **Conflict:** 409 `{data: {run_id, conflicts}}`. Only a `conflict` run
   row is written, so the UI can show the list.
5. **Success:** a `payable_calc_runs` row plus the snapshot tables:
   - `payable_snap_bills`
   - `payable_snap_applications` (payments, returns and voids; priority
     items as JSONB)
   - `payable_snap_payments`
   - `payable_snap_release`
   - `payable_snap_employees`
   - `payable_snap_employee_bills`
   - `payable_snap_customers`

   The last 30 runs are kept.

#### Endpoints

- **New, reading the latest run:**
  - `GET /calc/status`
  - `GET /overview/customers`
  - `GET /overview/employees`
  - `GET /overview/employees/<code>/bills`
  - `GET /customers/<sid>/statement`, a timeline with a running balance
  - `GET /bills/<sid>/items`, the live Oracle lines for the item picker
    (works for bills posted after the last run)

  Each response carries `calc`: `{run_id, run_at, run_by, summary,
  pending_changes, new_ledger_docs_since, last_failed, baseline}`.
- **Before the first successful Calculate** these reads (and `GET /bills/<sid>`)
  show the **baseline** instead of an empty overview: the latest *confirmed*
  position, computed in memory (`snapshot.MemorySnapshot`, cached 60 s,
  nothing written) — every bill as recorded, returns applied through their
  REF link, and **no** draft mappings, voids or remakes, since those are not
  confirmed until a Calculate. `calc.baseline` is `true` while this applies;
  `run_id` is `null`. After a run, the stored snapshot is read
  (`snapshot.DbSnapshot`).
- **`GET /bills/<sid>`** now reads the snapshot. It adds `applications`,
  `returned_revenue` per item, and `voids[].pending`.
- **`GET /payments`** is now the Assign tab: `{payments, bills, calc}`.
  - Each payment has `assign_state` (`unmapped` | `draft` | `calculated` |
    `remake` | `conflict`), its draft `allocations`, its `conflicts`, and a
    `suggestion`: bills named in the cashier note first, then oldest.
    Bill numbers repeat across stores, so a number in the note picks the
    bill by: a store code written next to it ("RWT 1001", "1001/RWT");
    else the only bill with that number; else the one at the payment's
    store. Still ambiguous → not suggested as named; oldest-first applies
    and the user picks. Only known store codes count ("HD 1001" is not a
    store).
    A note naming several bills ("#2561,2570 và 1 phần #2642", "3214 & 3222")
    gets each of them, in note order, until the payment runs out. Amounts
    ("200,000,000"), dates ("29/12/2024") and bank accounts ("VCB 3952")
    are not read as bill numbers. Unmapped payments are suggested in date
    order: what an earlier note already claims on a bill is not offered
    again to a later payment naming it (oldest-first fills don't carry
    forward — they are guesses).
  - `bills` lists the assignable bills **without remaining amounts**.
  - The filter is `?state=`; it replaces `?status=`.
- **Removed:**
  - `GET /bills` (list)
  - `GET /employees`
  - `GET /employees/<code>/bills`, which moved under `/overview`
  - the 501 stub
  - the reconcile response's release-toast fields
  - `blocked_auto_links` / `auto_link_blocked`

#### Commission contract

- `compute_released_for_month` returns the latest run's
  `payable_snap_release` rows for the month, in the same shape.
- Before the first run it falls back to an in-memory calculation of the
  current drafts, with conflicting rows skipped.

#### Repository

- The replay is gone (`get_all_bills`, `build_bills`,
  `_replay_charge_ledger_with_chronology`).
- Every loader takes `strict`.
- IN lists are sent in chunks of 900.
- `ORACLE_ALL_CHARGE_LEDGER` selects `receipt_type`.
- `ORACLE_BILL_ITEMS_BY_SID` takes `:item_type`: 1 for bills, 2 for
  returned lines.
- New `ORACLE_LEDGER_DOCS_SINCE`.

#### Live check (2026-12-17, read-only)

The new engine was run on production data against the old live replay.
The ledger had 252 rows: 144 bills, 99 payments and 9 returns, with 25
mappings, 1 void and 1 remake.

- **Conflicts:** 0.
- **Owed:** identical per customer and per bill (13,470,362,175).
- **Release:** identical in every month except 2026-04, where employee
  GH083 goes from 113,400 to 0. That was a return releasing commission.

#### Deploy — schema change

`deploy.yml` does not migrate. **After deploy, run
`python scripts/database/init_db.py` on the server, then press Calculate
once.** Until then commission uses the live fallback, and the overview
shows the baseline (bills as recorded, no mappings applied).

#### Tests

- **New:**
  - `test_calculation.py` (59, incl. store-aware and multi-bill suggestions)
  - `test_service_v3.py` (51, incl. the pre-first-run baseline and chained suggestions)
  - `test_repository_and_store.py` (19)
- **Removed** (`test(remove):`), because they tested the per-read replay,
  the old queue and the bill-cap rules:
  - `test_account_payable_repository.py`
  - `test_account_payable_service_queue.py`
  - `test_account_payable_service_reads.py`
  - `test_bill_voids.py`
  - `test_payment_remakes.py`
  - `test_released_accumulator.py`
  - most classes in the writes, per-item, tender-split and
    cross-endpoint files
- **Kept:** the pure helpers (tender split, classifier, priority fill).

## [2.5.1] — 2026-07-06

### Fixed — CR #76: sale-with-paydown docs broke the tender-split invariant

`_summarize_tender_breakdown` summed **all** positive money-in legs into
`commission_releasing_amount` / `gift_certificate_amount`. That is correct
for a *pure payment* doc (where the money-in exactly funds the negative
`Charge`), but wrong for a doc that BOTH sells goods and pays down AR.

**Live case — bill #4067 (RHN).** A customer bought 43,316,000 of goods
paid by Bank Transfer AND redeemed a 10,292,000 Gift Certificate that
overpaid; the excess posted as a −10,292,000 `Charge` clearing an older
bill (#4059). The real AR reduction is only **10,292,000** (`payment.amount`
= |net Charge|), but the panels reported `commission_releasing_amount =
43,316,000` (the Bank Transfer, which actually paid for the fresh goods)
plus `gift_certificate_amount = 10,292,000` → **53,608,000**, violating the
documented invariant `commission_releasing_amount + gift_certificate_amount
== amount`.

Two concrete symptoms:
- **Reconcile UI** surfaced a phantom 43,316,000 "customer payment" with no
  valid bill to map it to (it wasn't an AR payment at all).
- **`releasing_cap`** for the per-category reconcile guard was 43,316,000,
  so an operator could allocate the 10,292,000 paydown as `cash_card` and
  **wrongly release commission** on money that was really a gift certificate.

#### What changed

- The two totals are now capped to the doc's **actual AR reduction**
  (`max(0, -Σ Charge legs)`) and attributed **gift-first**: real money is
  presumed to fund the fresh goods, the gift/overpayment funds the paydown.
  For #4067 → `commission_releasing_amount = 0`, `gift_certificate_amount =
  10,292,000`. The invariant holds again for every doc class.
- Pure payment docs (`sale_total = 0`) are unaffected — the caps are no-ops,
  so the split is identical to 2.5.0.
- A doc with a non-negative net `Charge` (a bill, no AR reduction) now
  yields `(0, 0)` instead of leaking its sale tender into `releasing`.

No wire-shape or endpoint changes — only the two computed totals are
corrected. `tender_breakdown` (raw per-leg view) is unchanged.

## [2.5.0] — 2026-06-08

### Added — CR #72: split-tender reconciliation (Gift Certificate allocation separate from cash/card)

A Charge-payment doc in Retail Pro can carry multiple tender legs of
different types — `MC` / `Cash` (real money) interleaved with
`Gift Certificate` (a boss-approved discount). Per company policy, the
GC portion clears the bill but must NOT release commission to the
employee. Before this CR, the AP system collapsed all `Charge` legs
into a single `payment.amount` and let the operator allocate the
aggregate freely — there was no way to mark a slice of a payment as
"GC-paid", so operators either left payments as `matched_partially`
(common — see live payment 1088) or used the CR #68 void path as a
semantically muddled workaround.

#### What changed

- **`PendingPayment` shape** — three additive fields:
  - `tender_breakdown: TenderLeg[]` — full per-leg list from
    `rps.tender` (positive money-in legs + offsetting negative `Charge`
    legs), in original POS sequence. Each leg carries
    `is_commission_releasing` (true for everything except
    `Gift Certificate`).
  - `commission_releasing_amount: number` — sum of positive money-in
    legs whose tender is releasing (MC / Cash / etc.).
  - `gift_certificate_amount: number` — sum of positive `Gift
    Certificate` legs.
  - Invariant: `commission_releasing_amount + gift_certificate_amount
    == amount` (the existing AR-reduction total).

- **`ReconcileRequest.allocations[]`** — gains optional
  `tender_category: 'cash_card' | 'gift_certificate'` per allocation.
  Defaults to `'cash_card'` when omitted, so pre-1.7.0 frontend clients
  continue to work. Per-category caps enforced server-side:
  `sum(cash_card) ≤ commission_releasing_amount` and
  `sum(gift_certificate) ≤ gift_certificate_amount`.

- **`PendingPaymentAllocation`** — adds `tender_category` so the
  ReconcileDialog can render allocations under the correct panel
  (💵 cash/card or 🎁 gift certificate).

- **`payable_reconciliations` schema** — adds a `tender_category
  VARCHAR(20) NOT NULL DEFAULT 'cash_card'` column. The old `(payment,
  bill)` UNIQUE is replaced with `(payment, bill, tender_category)` so
  the same bill can be targeted from BOTH categories on a split-tender
  payment. Migration is fully idempotent (`ADD COLUMN IF NOT EXISTS` +
  DROP/ADD constraint).

- **`compute_released_for_month` (CR #66)** — filters `payments_chrono`
  entries by `tender_category == 'cash_card'`. GC entries still
  contribute to `total_paid` (the bill closes the same way) but
  contribute 0 to commission release.

- **Bill `payments_chrono`** — every entry gains `tender_category` so
  `BillDetailDialog` can show a 💵/🎁 badge per payment ref.

- **REF_SALE_SID auto-matches** are always tagged `cash_card` — Retail
  Pro only sets REF on real-money settlements, never on GC redemptions.

#### Tender taxonomy (backend allowlist)

Per CR #72 Q1 (frontend defers to backend), the non-releasing tender
allowlist for v1 is `frozenset({'Gift Certificate'})`. Every other
tender name (MC, Cash, VISA, Bank Transfer, future names) defaults to
releasing. Extending the list later is one constant + a test.

#### Backfill (per CR #72 Q4)

No migration script. Existing `payable_reconciliations` rows backfill
to `tender_category = 'cash_card'` via the column default — they were
always cash/card before this CR. Existing partial payments (like 1088
today, with 42.5M of GC sitting unallocated) surface the unallocated
GC slice in the new dialog panel on first open.

#### Live verification — payment 1088 (RWR)

Pre-CR-#72 state (post-CR-#71 fix):
```
payment.amount = 232,500,000
allocations = [(bill 501, 190M)]
status = matched_partially
```

After ship (frontend lands CR #72 UX):
```
commission_releasing_amount = 190,000,000
gift_certificate_amount     =  42,500,000
tender_breakdown = [MC +190M, Charge -190M, GC +42.5M, Charge -42.5M]
```

Operator opens the dialog → GC panel pre-shows 42.5M Required →
allocates to bill 501 → bill 501 flips to `fully_paid`. Commission
release for April 2024 stays at `190M × rate` (the GC portion releases
0). No data migration; no manual cleanup.

#### Tests

26 new tests in `tests/unit/modules/account_payable/test_tender_split.py`
covering:
- `_summarize_tender_breakdown` — empty / cash-only / split / GC-only /
  multi-GC fixtures
- `_is_commission_releasing_tender` — GC excluded, MC/Cash/VISA/unknown
  included
- `get_tender_breakdowns` — repository shape, empty input, conn failure
- Replay propagation — REF→cash_card, manual default cash_card, manual
  GC, split-tender → 2 chrono entries
- Reconcile validation — invalid category rejected, missing defaults to
  cash_card, per-category caps (cash + GC), happy path with split
- Reconcile response — GC-only past-month payment releases 0
- `compute_released_for_month` — GC-only → 0, cash-only → full,
  split-tender → cash-portion only
- PendingPayment shape — tender_breakdown + amounts surfaced

Existing tests updated where mocks needed the new column shape (init
DDL call count 10 → 13; existing-row tuples gain `tender_category`;
per-item lookup keys go from 2-tuple to 3-tuple).

All 197 AP tests pass; full unit suite (764 tests) green.

#### Files touched

- `app/modules/account_payable/queries.py` — new DDL + Oracle tender query
- `app/modules/account_payable/repository.py` — `get_tender_breakdowns`,
  replay carries `tender_category`
- `app/modules/account_payable/service.py` — classifier, reconcile
  validation + persistence, `compute_released_for_month` filter,
  PendingPayment projection
- `app/modules/account_payable/__init__.py` — version 2.4.1 → 2.5.0

## [2.4.1] — 2026-06-08

### Fixed — CR #71: split-tender payments double-allocate against bills

`ORACLE_ALL_CHARGE_LEDGER` joined to `rps.tender` without aggregating —
each `Charge` tender row became its own event in the ledger replay,
even when multiple Charge rows existed on the same `doc_sid`.

#### Repro (live: payment doc 1088 at RWR)

Payment doc 1088 has TWO `Charge` tender rows:
- `Charge: -190,000,000` (customer's MC card)
- `Charge:  -42,500,000` (boss's Gift Certificate)

The aggregated `ORACLE_PAYMENT_BY_SID` and `ORACLE_CHARGE_PAYMENTS`
queries (which DO use `SUM + GROUP BY`) correctly reported `amount =
232,500,000`. But the ledger query emitted TWO payment events to the
replay with the SAME `doc_sid`.

When the operator typed 190M to reconcile against bill 501, Pass 2
(manual) iterated both events:
- Event #1 (remaining 190M from the first Charge row): consumed
  `min(232.5M, 190M, 190M) = 190M` of bill 501. Wrote a chronology
  entry: 190M.
- Event #2 (remaining 42.5M from the second Charge row): consumed
  `min(42.5M, 42.5M, 190M) = 42.5M` of bill 501. Wrote ANOTHER
  chronology entry: 42.5M.

Net: bill 501 saw 232.5M paid (status → `fully_paid`), payment 1088
saw two allocations both pointing at bill 501. Looked like
`amount_applied = payment.amount − user_input`. The actual stored
row in `payable_reconciliations` was correct at 190M — the bug was
in the read path.

#### Fix

`SUM(t.amount)` + `GROUP BY` in `ORACLE_ALL_CHARGE_LEDGER`. Matches
the aggregation pattern already used by sibling queries.

#### Verification (live)

After the fix, reconciling 190M of payment 1088 against bill 501
yields:
- `outcome: matched_partially` (190M < 232.5M) ✓
- Embedded payment: ONE allocation at 190M ✓
- Bill 501: `remaining_unpaid = 42.5M`, status = `partial` ✓
- Chrono: 150M (prior) + 190M (this) = 340M total_paid against 382.5M ✓

#### Tests
- 2 new regression tests in `test_account_payable_repository.py
  TestSplitTenderAggregation`:
  - `test_query_aggregates_charge_tender_per_doc`: static check that
    the SQL string contains `SUM(t.amount)` + `GROUP BY` (catches
    refactors that strip the aggregation).
  - `test_get_all_bills_post_fix_treats_one_payment_per_doc`: end-to-end
    via mocked Oracle cursor — single event per doc_sid, one chrono
    entry after the manual pass.
- 169 → 171 AP tests; 736 → 738 across full suite.

#### Bumped PATCH — bug fix, no API shape change
Same response shape; the numbers come out right now.

## [2.4.0] — 2026-06-08

### Added — CR #70: remake / corrective payment tag

#### Motivation

Cashier-issued corrective payment docs ("remake" to fix an employee
mistake on the original sale) have no real outstanding bill behind
them — the original bill has been settled / voided / replaced. Today
these payments sit forever in the unmatched queue: the operator can't
reconcile (no bill to point at) and can't unmatch (already unmatched).
They distort the queue's `Unmatched` count and push the operator
toward false-positive reconciles against unrelated bills.

CR #70 adds a manual **Tag as remake** operator action: the payment
moves to a new `remake` state, any prior allocations are dropped, and
the payment is excluded from commission release. Reversible via
**Untag remake**.

#### Schema

History-preserving table — each tag inserts a new row; each untag
UPDATEs the active row to set `untagged_at`. Active tag = latest row
with `untagged_at IS NULL`.

```sql
CREATE TABLE payable_payment_remakes (
    id              BIGSERIAL    PRIMARY KEY,
    payment_doc_sid VARCHAR(40)  NOT NULL,
    tagged_at       TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    tagged_by       VARCHAR(255) NOT NULL,
    untagged_at     TIMESTAMPTZ  NULL,
    untagged_by     VARCHAR(255) NULL
);
CREATE INDEX idx_payable_payment_remakes_active
    ON payable_payment_remakes(payment_doc_sid)
    WHERE untagged_at IS NULL;
```

The partial index speeds up the common active-tag lookup; full table
scans only happen for audit queries.

#### Endpoints — new

**`POST /payments/:payment_doc_sid/tag-remake`** (manager)
- 200 with updated `PendingPayment` (idempotent: re-tag returns current state)
- 400 if `match_source == 'ref_sale_sid'` (Oracle-auto-linked — fix at source)
- 400 if status is `matched_pending` or `released` (unmatch first)
- 404 if payment not in active Charge ledger
- Side effect: `DELETE FROM payable_reconciliations WHERE payment_doc_sid = X`
  (per spec: "drops any existing allocations"). The CR #69 CASCADE FK
  drops per-item rows automatically.

**`POST /payments/:payment_doc_sid/untag-remake`** (manager)
- 200 with updated `PendingPayment` (status returns to `unmatched`,
  `is_overdue` recomputed from payment date)
- 400 if payment is not currently tagged as remake
- Side effect: UPDATE active row, set `untagged_at` + `untagged_by`.

#### State model

`PaymentStatus` adds `'remake'`:

```
unmatched | matched_partially | matched_pending | released | remake
```

`PendingPayment` gains two nullable audit fields:
- `remake_tagged_at: string | null` — ISO YYYY-MM-DD when tagged
- `remake_tagged_by: string | null` — user email / display name

Both null when status ≠ `'remake'`. The remake override is applied at
the queue projection layer (`_build_pending_payment_rows`) by checking
`_load_active_remakes()` per request — the underlying status math
(`_payment_status_for`) is unchanged.

When `remake` override fires: `is_overdue = false`, `allocations = []`,
`match_source = null`, `suggested_bills = []` (the payment is "settled"
from the queue's perspective).

#### Queue filter

`?status=remake` joins the existing four-value enum. Omitting `status`
returns all five states.

#### Commission release exclusion

`compute_released_for_month` (CR #66) reads `payable_reconciliations`
to drive release math. Remake payments have no rows there by
construction (tag_remake DELETEs them). Belt-and-suspenders: the
release helper now also reads `_load_active_remakes()` and explicitly
skips payments in that set inside `_factor_for_item` — guards against
race conditions between tag-remake and a concurrent reconcile insert.

#### Tests
- 20 new in `test_payment_remakes.py`:
  - `TestLoadActiveRemakes` (2): query + filter, connection failure
  - `TestTagRemakeValidation` (7): non-digit sid, empty tagged_by,
    unknown payment, matched_pending, released, ref_sale_sid, already
    tagged (idempotent no-op)
  - `TestTagRemakeHappyPath` (2): DELETE + INSERT path for
    matched_partially; INSERT-only path for unmatched
  - `TestUntagRemake` (4): validation + not-tagged 400 + active row UPDATE
  - `TestQueueRemakeOverride` (3): allocations dropped + audit fields,
    null fields on non-remake, status-filter works for `'remake'`
  - `TestReleaseSkipsRemake` (2): baseline + defensive skip
- 1 existing init_database call_count bumped (was 8, now 10).
- 149 → 169 AP tests; 736 across the full suite.

#### Open questions — backend responses
1. **Audit history**: separate history table per recommendation.
   `payable_payment_remakes` rows are append-only; untag UPDATEs the
   row in place (sets `untagged_at`), preserving the original
   `tagged_at` / `tagged_by` for audit. Each re-tag inserts a new row.
2. **Permission**: `@manager_required` (admin + manager). Matches
   reconcile / void / unmatch.
3. **Auto-tag heuristic**: out of scope per spec.
4. **Untag → reconcile new bill**: no special handling — existing
   untag → reconcile flow covers it.

#### Bumped MINOR
Additive — new endpoints, new optional fields on PendingPayment, new
status value. Existing callers that don't know about remake see
`status` they recognize (untagged payments fall through to the
4-state model) and ignore the new nullable fields.

## [2.3.0] — 2026-06-04

### Added — CR #69: per-item allocation (proportional vs priority)

#### Motivation

`reconcile`'s allocation was bill-level — the backend split the paid
amount across the bill's items by revenue weight (proportional). That
works for the common case but misses two patterns:

1. **Customer pays for specific item(s) only**: bill with a 200M dress
   (employee A) and a 100M jewelry (employee B). Customer pays 200M
   intending to clear the dress. Proportional: each item releases 67%;
   employee A under-paid, employee B over-paid. Priority `["DRESS"]`:
   employee A releases on full 200M, employee B gets 0.
2. **Operator picks priority order**: multi-item bill, partial payment,
   operator wants specific items cleared first.

CR #69 adds an optional `items: string[]` per allocation. Null/absent →
proportional (existing behavior, no schema change). One+ UPCs → priority
order: fill each in turn up to `item.revenue_with_vat`, overflow rejected.

#### Schema

New Postgres table `payable_reconciliation_items` (idempotent in
`init_database`):

```sql
CREATE TABLE payable_reconciliation_items (
    reconciliation_id BIGINT NOT NULL
        REFERENCES payable_reconciliations(id) ON DELETE CASCADE,
    upc               VARCHAR(50)  NOT NULL,
    order_index       INTEGER      NOT NULL,
    amount_assigned   BIGINT       NOT NULL CHECK (amount_assigned >= 0),
    PRIMARY KEY (reconciliation_id, upc)
);
CREATE INDEX idx_payable_reco_items_upc ON payable_reconciliation_items(upc);
```

`ON DELETE CASCADE` on the FK: when reconcile's "edit" path drops the
parent rows, item rows go with them automatically. No orphan cleanup
needed.

`amount_assigned` is the result of the priority-fill stored at write
time so commission release doesn't recompute (and so the queue can
display the historical priority order verbatim).

#### Request shape — additive

```json
POST /reconcile
{
  "payment_doc_sid": "...",
  "allocations": [
    { "bill_sid": "...", "amount": N, "items": ["UPC-A", "UPC-B"] },
    { "bill_sid": "...", "amount": M, "items": null }
  ]
}
```

- `items` is `string[] | null`. **Empty list normalizes to null** (proportional).
- Order matters — array order is the priority sequence.
- Mixed mode in one payment is **allowed**: each allocation independently
  picks its mode (per-allocation independence — most callers won't mix
  but the data model supports it for the degenerate single-item case).

#### Validation — three new 400 cases

1. `items` contains a UPC that doesn't belong to `bill_sid`.
2. Same UPC listed twice in the same allocation's `items[]`.
3. `amount` exceeds the combined `revenue_with_vat` of the listed items.

Error messages include the bill `doc_no` and concrete amounts so the
frontend can surface them without guesswork (CR #69 open Q #4).

#### Idempotency check — items-aware

Comparing existing rows to requested rows now incorporates the items
list per allocation. An edit that adds/removes/reorders items writes
new state even when (bill_sid, amount) is unchanged.

#### Commission release — per-item factor

`compute_released_for_month` (CR #66) used a uniform per-bill paid
ratio: `amount_applied / original_charge`. Now computes a per-item
factor:

- For each in-month payment touching this (bill, item):
  - Proportional payment → adds `pay_amount / original_charge` (same for every item)
  - Priority payment → adds `amount_assigned / item.revenue_with_vat` (0 if item not in priority list)
- Item's total factor = sum across all in-month payments.

Backward-compatible: when no payment is in priority mode, every item
gets the same factor as before. Verified against the existing
`test_released_accumulator` suite (no changes needed there).

#### Queue round-trip

`PendingPayment.allocations[i]` now includes `items: string[] | null` —
priority UPCs in `order_index` sequence, or null when the allocation
is proportional. Frontend round-trips this to restore the dialog state
when re-editing a stored allocation.

#### Tests
- 15 new in `test_reconcile_per_item.py`:
  - `TestAssignPerItem` (6): priority-fill algorithm — single full, single
    partial, multi-item overflow, short-circuit, order-sensitivity,
    overflow ValueError.
  - `TestReconcileItemsValidation` (6): non-list rejected, empty → proportional,
    dup UPC, UPC not on bill, amount > combined revenue, non-string UPC.
  - `TestReconcileItemsHappyPath` (3): priority writes per-item rows
    + assignments; proportional doesn't; release math in toast.
- 4 existing tests updated for new fetchall pattern (two SELECTs per reconcile)
  + 1 init_database call_count bump (was 6, now 8) + 2 queue tests
  for the new `items: null` field on allocations.
- 127 → 142 AP tests; 709 across the full suite.

#### Open questions — backend responses

1. **Storage** (join table vs JSONB): chose the join table per CR
   recommendation. Audit-friendly (one row per assignment), UPC index
   enables "show all linkages that ever touched item X".
2. **Mixed mode within one payment**: supported. Per-allocation
   independence is a side effect of the data shape; no extra
   validation cost. Matches the degenerate single-item-bill case.
3. **Order persistence**: confirmed. `_load_reconciliation_items_for_payments`
   reads rows `ORDER BY order_index`; queue round-trip preserves order.
4. **Validation message format**: bill_doc_no + concrete numbers
   included in the three new 400 messages.

#### Bumped MINOR
Additive — new optional field, new schema (empty for existing data),
new validation paths only fire when `items` is provided. Existing
proportional callers behave identically.

## [2.2.0] — 2026-06-04

### Added — CR #68: manual void of remaining outstanding (gift / discount)

#### Motivation

Real-world AR cleanup: customer paid 80M of a 100M bill, company writes
off the remaining 20M as a goodwill gesture / VIP discount. Without a
void path the bill sits as `partial` forever, distorting the open-payables
view and inviting future payments to silently clear stale debt.

#### Schema

New Postgres table — history-preserving, terminal in v1 (no UPDATE / DELETE):

```sql
CREATE TABLE payable_bill_voids (
    void_id     BIGSERIAL    PRIMARY KEY,
    bill_sid    VARCHAR(40)  NOT NULL,
    amount      BIGINT       NOT NULL CHECK (amount > 0),
    reason      TEXT,
    voided_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    voided_by   VARCHAR(255) NOT NULL
);
CREATE INDEX idx_payable_bill_voids_bill_sid ON payable_bill_voids(bill_sid);
```

`voided_by` stores the user's email (resolved at write time from
`g.email`); reads don't need to join `users`. Migration runs idempotently
via `init_database()`.

#### Endpoint — new

**`POST /api/v1/account-payable/bills/:bill_sid/void`** — manager-required

Request: `{ amount: int, reason?: string|null }`
- `amount` required, > 0, `<= bill.remaining_unpaid` (post-prior-voids)
- `reason` optional

Response 200: `{ bill: BillDetail, void_id: string }`
- 400 on invalid amount / non-string reason / amount > remaining
- 404 if bill not in active AP ledger

#### Endpoint — shape updates

- **`GET /bills`**: each `BillRow` gains `total_voided: int` (always
  present; 0 when no voids on file).
- **`GET /bills/:bill_sid`**: `BillDetail` adds `total_voided` AND
  `voids: BillVoidRef[]` (newest-first; `{void_id, amount, reason,
  voided_at, voided_by}`).
- **`GET /employees`** + **`GET /employees/:code/bills`**: no shape
  change — outstanding totals automatically exclude voided portions
  via the new `remaining_unpaid` formula.

#### Derived state — the new invariant

`_apply_voids_to_bills` runs at the end of `_load_bills` and mutates
every bill in place:

```
total_voided     = SUM(payable_bill_voids.amount WHERE bill_sid = X)
remaining_unpaid = max(0, original_charge - total_paid - total_voided)
status           = fully_paid  if remaining_unpaid == 0
                 | open        if total_paid == 0 AND total_voided == 0
                 | partial     otherwise
```

Every downstream consumer (`get_bills`, `get_bill_detail`, `get_employees`,
`get_employee_bills`, `get_pending_payments.suggested_bills`,
`reconcile.cumulative_cap`) sees the void-adjusted state by construction.

#### Reconcile cumulative cap — void-aware

`reconcile`'s cap check now uses `original_charge - total_voided` as the
effective ceiling, so post-void allocations can never exceed what's left:

```
SUM(amount_applied for bill X across all payments) + new_amount
   <= original_charge - total_voided
```

This honors the open-question #4 in the spec: post-mutation cap is
`paid + voided <= original_charge`.

#### Commission integration — no code change

CR #66's `compute_released_for_month` computes release as
`item.revenue × effective_rate × (amount_applied / original_charge)`.
Voids never enter `amount_applied`, so the released portion correctly
excludes voided VND with zero new logic:

- 100M / paid 80M / voided 20M → release × `(80M / 100M)` = 80% ✓
- 100M / paid 100M / voided 0M → release × `1.0` = full release ✓
- 100M / paid 0M / voided 100M → release × `0` = 0 commission ✓

#### Bill flow examples

| Original | Paid | Voided | remaining_unpaid | status |
|---:|---:|---:|---:|---|
| 100M | 60M | 0  | 40M | partial |
| 100M | 60M | 40M | 0   | fully_paid |
| 100M | 60M | 10M | 30M | partial |
| 50M  | 0   | 20M | 30M | partial (open → partial) |
| 50M  | 0   | 50M | 0   | fully_paid (write-off) |

#### Tests
- 17 new unit tests in `test_bill_voids.py`:
  - `TestApplyVoids` (6): no-voids passthrough, partial keeps status,
    full void → fully_paid, open→partial on partial void, full write-off
    of open bill, multiple voids sum.
  - `TestVoidRemainingValidation` (7): non-digit bill_sid, non-positive
    amount, non-string reason, empty voided_by, unknown bill, amount
    > remaining, void on fully_paid bill.
  - `TestVoidRemainingHappyPath` (1): INSERT + RETURNING + post-void
    BillDetail in response.
  - `TestBillShape` (2): `total_voided` default on row, `voids` array
    on detail.
  - `TestReconcileCapWithVoids` (1): cap check subtracts voids.
- 110 → 127 AP tests pass. Updated 2 existing tests for the new shape:
  `test_success_creates_all_tables` (init_database now executes 6
  statements) and `test_empty_when_no_active_bills` (derives status
  from numbers instead of overriding it directly).
- 694 across the full suite.

#### Open questions — backend responses

1. **Reversibility**: v1 terminal as recommended. No UPDATE / DELETE
   on `payable_bill_voids` rows.
2. **Audit feed**: out of scope per spec.
3. **Permission**: `@manager_required` (admin + manager). Matches
   reconcile/unmatch.
4. **Cumulative cap on partial voids**: confirmed. Cap is
   `paid + voided <= original_charge`; see void-aware cap block in
   `reconcile()`.

#### Bumped MINOR
Additive — new endpoint, additive response fields (`total_voided`,
`voids`). Existing callers that don't know about voids continue to
see `total_voided = 0` and a `voids: []` array; the `remaining_unpaid`
field still has the same meaning (just now subtracts voids too).

## [2.1.0] — 2026-06-04

### Added — CR #67: released payments stay editable; `matched_partially` state

#### State model

Uniform rule across queue + reconcile, computed from `(amount, applied,
month, current_month)`:

```
sum == 0                           → unmatched (overdue if past)
0 < sum < payment.amount           → matched_partially  (NEW)
sum == payment.amount AND past     → released           (now in queue)
sum == payment.amount AND current  → matched_pending
```

`is_overdue` continues to fire ONLY on `unmatched AND past`. Partial
payments are never overdue regardless of their month.

#### `GET /account-payable/payments`

- `?status=` now accepts `unmatched | matched_partially | matched_pending
  | released` (was `unmatched | matched_pending`). Omitting returns all
  four.
- **Released past-month payments stay in queue** (was: dropped). Lets
  finance edit allocations after release — see CR §"Released-state
  mutation semantics".
- Response shape unchanged. `match_source` continues to report the
  highest-priority source across the allocations.

#### `POST /account-payable/reconcile`

- Allocation sum may now be `0`, `< payment.amount`, or `==
  payment.amount`. Only `sum > payment.amount` (overflow) is rejected.
- `outcome` enum widens to all four states. Computed via the same
  uniform rule the queue uses.
- `total_release_amount` and `affected_employee_count` are now computed
  for **any past-month outcome with non-zero allocations** — covers both
  `released` (full payment) and past-month `matched_partially` (the
  partial portion). Current-month outcomes return 0 (release fires at
  month-close).
- `payment` field is now always populated when the payment is in the
  active 24-month Charge window — full PendingPayment shape. Returns
  `null` only when the payment falls outside the window (rare).
- Empty `allocations` with existing rows fires DELETE — the "clear
  linkage" path. Frontend's confirm-before-clear dialog covers UX.

#### Released-state mutation — falls out for free

CR #66's `compute_released_for_month` already re-reads `payable_bill_rates`
and `payable_item_custom_rates` on every call. When a released linkage
is amended (downward or empty), the next `POST /commission/calculate`
for the affected month picks up the new allocation set and adjusts
`released_by_category` accordingly. No cache invalidation needed.

Bills similarly reopen on the next `_load_bills` call — the replay
re-runs from scratch including the manual reconciliation pass.

#### `POST /account-payable/payments/:sid/unmatch`

Already works for released-with-manual payments — the existing DELETE
doesn't gate on status. The CR #67 spec language ("was 400 in v1.0.0")
referenced the fact that released payments didn't appear in the queue
pre-CR #67 so users couldn't reach the unmatch button; now they can.

#### Tests
- 110 AP unit tests pass (was 100). 8 new tests:
  - `test_status_filter_released`, `test_status_filter_matched_partially`
    (queue, CR #67 filter values).
  - `test_partial_application_in_current_month_is_matched_partially`,
    `test_partial_application_in_past_month_is_matched_partially`
    (queue, new state classifications).
  - `test_empty_allocations_succeeds_as_unmatched`,
    `test_empty_allocations_with_existing_runs_delete`,
    `test_partial_allocation_in_past_month_is_matched_partially_with_release`,
    `test_partial_allocation_in_current_month_no_release`
    (reconcile, the new partial / empty paths).
  - `test_embedded_payment_returned_when_in_active_window`,
    `test_embedded_payment_is_none_when_not_in_active_window`
    (reconcile, PendingPayment embedding contract).
- 677 across the whole codebase.

#### Bumped MINOR
Additive — new state values, new filter values, additional fields
populated. Existing callers handling only the 2-state model continue to
work. `payment` field's type was already `PendingPayment | null` so
callers tolerating null are safe; callers can now also see real values.

## [2.0.0] — 2026-06-04

### BREAKING — FIFO auto-matching removed from the ledger replay

#### Motivation

A live audit of payment-note text vs FIFO allocations found multiple
cases where the auto-FIFO pass was misallocating payments to the wrong
bills. Examples spanning 2024-2025:

| Customer | Note (translated intent) | FIFO matched | Verdict |
|---|---|---|---|
| To Thi Hanh | "khách thanh toán nợ **bill 5180**" | doc_no **1778** | WRONG |
| Customer K | "Bill **3593**, khách tt công nợ" | doc_no 324, 538, 656, 753, 1168 | WRONG, fragmented across 5 oldest bills |
| Customer K | "Bill **5172**, khách tt acc" | doc_no 1168 | WRONG |

FIFO over-applies when employees write notes (or forget to). The
silent default — "match to oldest open" — turns out wrong far more
often than the original CR #59 Phase A assumed. Manual reconciliation
becomes the only safe path; FIFO offered the appearance of
auto-matching while quietly mis-attributing commission release to the
wrong employees.

#### Behaviour change

`_replay_charge_ledger_with_chronology` now runs:
1. **Pass 1 — REF_SALE_SID** (Oracle's targeted auto-link). Unchanged.
2. **Pass 2 — manual `payable_reconciliations`** rows. Unchanged.
3. *(removed)* ~~Pass 3 — FIFO over remaining open bills.~~

Payments without either REF_SALE_SID or a manual reconciliation row
**stay unmatched**. The queue's `unmatched` / `is_overdue` bucket is
now the default destination for any unreferenced payment — finance
must manually allocate via `POST /account-payable/payments/:sid/reconcile`.

#### Response shape

- Bill `payments[*].source` enum narrows from
  `'ref_sale_sid' | 'manual' | 'fifo'` to `'ref_sale_sid' | 'manual'`.
  Frontend code that branches on `source === 'fifo'` will no longer hit
  that branch (defensive: keeping the union type with `'fifo'` is fine
  for backward compat with any stored snapshots).
- `match_source` on queue rows similarly narrows.
- All other field shapes unchanged.

#### Operational impact (live snapshot at branch-cut time)

Re-replaying the past 24 months of charge-tender activity with FIFO
disabled:

| Today (FIFO on) | After v2.0.0 (FIFO off) |
|---|---|
| 116 bills `fully_paid`, 3 partial, 8 open | 2 fully_paid, 3 partial, **122 open** |
| 89 payments allocated | 8 allocated (REF only), **81 unmatched** |
| — | **~15 billion VND** of allocations need manual reconciliation |

Finance team must process the unmatched-queue backlog before commission
release for future months resumes its CR #66 behaviour.

#### Commission release (CR #66) downstream

`compute_released_for_month` will return substantially less per month
until backfill is complete — only bills with explicit REF_SALE_SID or
manual reconciliation contribute to released. This is the desired
correctness behaviour going forward: the previous numbers were
inflated by incorrect FIFO inferences.

#### Tests
- Rewrote 5 repository tests + 1 smoke test to assert the no-FIFO
  behaviour:
  - `test_unreferenced_payments_stay_unmatched` (was `test_fifo_pays_oldest_first`)
  - `test_ref_payment_applies_unreferenced_stays_unmatched`
  - `test_orphan_ref_sale_sid_stays_unmatched`
  - `test_manual_pass_skips_unknown_bill` — updated expectations
  - `test_chronology_sorted_by_date_within_bill` — uses ref + manual instead of ref + fifo
  - `TestGetAllBillsSmoke::test_classifies_status_correctly` — payment without REF stays unmatched
- 100 AP unit tests pass. 667 across the whole codebase.

#### Bumped MAJOR
Match semantics fundamentally change. Existing data analysis that
relies on past FIFO allocations is no longer reproducible from the
replay alone; existing reconciled state can only be reproduced by
inserting equivalent `payable_reconciliations` rows.

## [1.1.1] — 2026-06-02

### Fixed — CR #63: item description sourced from wrong Oracle column

`GET /account-payable/bills/:bill_sid` returned `items[i].description`
as an internal SKU code (e.g. `25HACU00670AD00042`) because the Phase B
SELECT used `INVN_SBS_ITEM.DESCRIPTION1`. Switched to `INVN_SBS_ITEM.TEXT1`
which holds the vendor-prefixed human-readable name
(e.g. `JQM-LA CASQUETTE GADJO SIZE58`).

Affects every endpoint that surfaces `description` (the bill-detail
items table + `EmployeeBillSlice.items[*]` in the employee drilldown)
since they share the same Oracle JOIN.

Oracle column survey (4 candidates inspected against live data):
- `DESCRIPTION1` → SKU/style code (the buggy source)
- `DESCRIPTION2` → vendor-dept-category triple (used by commission)
- `TEXT1`        → vendor-prefixed product name ✓ (the fix)

Live-verified the CR's sample: UPC `218103` now returns
`'JQM-LA CASQUETTE GADJO SIZE58'` instead of `'25HACU00670AD00042'`.
Hand-carry items spot-checked (CGC, ARP, AQU vendors) all surface
human-readable TEXT1 names of the same shape.

### Bumped PATCH — backend bug fix, no shape change

`PayableBillItem.description: string | null` shape unchanged. Frontend
sees strictly better data with no code or type change.

## [1.1.0] — 2026-06-02

### Fixed — CR #62: payments queue must mirror the ledger-replay match state

Backend v1.0.0 reported `unmatched + is_overdue` for every payment that
the bill-view ledger replay had already FIFO-applied to an open AR
bill. Frontend testing surfaced this on live data: **all 72** queue
rows were false positives. After the fix the queue correctly shows 0
rows (all 72 past-month payments are released via FIFO).

#### What changed

- `AccountPayableRepository._replay_charge_ledger_with_chronology` now
  accepts a `manual_allocations_by_payment` arg and runs a Pass 1.5
  between the REF_SALE_SID pass and the FIFO pass. Manual rows
  displace what FIFO would otherwise infer (priority tier 2 > 3).
  Each per-bill chronology entry carries `source ∈ {ref_sale_sid,
  manual, fifo}`.
- `AccountPayableRepository.get_all_bills` gained an optional
  `manual_allocations_by_payment` parameter and threads it through to
  the replay.
- New `AccountPayableService._load_bills()` helper loads manual rows
  once per request and feeds them to `get_all_bills`. Every read
  endpoint (bills, bill-detail, employees, employee-bills, payments)
  now goes through this helper, so the bill view and the payments
  queue are guaranteed to use the same replay output. Single source
  of truth.
- `get_pending_payments` rewritten per CR §"Behaviour matrix":
  - Status derives from `applied = sum(allocations.amount_applied)`
    where allocations are the transpose of the bill chronology.
  - Past-month + `applied > 0` → released → drops from queue
    (including partial FIFO application — applied portion is
    released; remainder is implicit deposit-on-account).
  - Current-month + `applied > 0` → `matched_pending`; `match_source`
    is the highest-priority source across the allocations
    (ref_sale_sid > manual > fifo).
  - `applied == 0` → `unmatched`; `is_overdue` only when past month.
- `unmatch` now rejects with 404 when no manual row exists — FIFO
  inferences are derived, not stored, so they cannot be unmatched
  directly. Error message guides user to reconcile manually instead
  (which displaces FIFO via the priority order on next read).
- `match_source` enum widened: `'ref_sale_sid' | 'manual' | 'fifo' | null`.

#### Tests

- 76 AP unit tests pass (10 queue rewrites covering the full behaviour
  matrix + 4 new replay tests for Pass 1.5: manual-displaces-FIFO,
  manual-runs-after-ref, unknown-bill-falls-to-FIFO, amount-caps-at-bill).
- Existing reconcile / unmatch / PATCH-rate tests updated to stub the
  new `_load_manual_allocations` helper.

#### Live-verified against shared DB

- Queue size: 72 → 0 (all 72 false positives now correctly classified
  as released).
- Bill view unchanged — doc 2797 (Customer G partial, 38.4M with FIFO
  payment 2978 on 2026-05-29) still shows the same chronology.
- 76 AP unit tests pass; smoke-verified bill view + queue against
  live data.

### Behaviour change to surface to frontend

- `MatchSource` TypeScript type needs widening to include `'fifo'`.
- Queue status badge should render a new `'fifo'` chip.
- `ReconcileDialog` opened on a FIFO row needs the "auto inference"
  banner the CR describes.
- `POST /payments/:sid/unmatch` on a FIFO row now returns 404 — the
  frontend should disable the Unmatch button for `match_source==='fifo'`
  rows (per CR §"Edge cases #3 — option A").

### Bumped MINOR — additive shape, behaviour fix for queue

`PaymentsQueue` response shape stays compatible (enum widened, not
narrowed). Bill view chronology gains a new `'manual'` source value
when a Postgres reconciliation row exists; existing clients ignoring
unknown sources keep working.

## [1.0.0] — 2026-06-02

First real release of the Account Payable backend. All 8 endpoints
documented in CR #60 are live, depend only on data already present in
Oracle (Charge tender ledger) and Postgres (the two new AP tables), and
are gated by section permissions via the `ACCOUNT_PAYABLE` section seed.

### Added — read endpoints

- `GET /api/v1/account-payable/bills?search=&status=` — full bill list
  with payment chronology. Search is case-insensitive substring on
  `doc_no` or `customer_name`; status filter accepts
  `open|partial|fully_paid`. Each `payments[]` entry is decorated with
  `release_status` (released when payment month is past, pending when
  current) and `release_month`. Sorted newest-first.
- `GET /api/v1/account-payable/bills/:bill_sid` — full bill detail with
  `items[]`. Each item carries `auto_release_rate` (from commission's
  `payable_bill_rates` snapshot by `(bill_sid, upc)`), `custom_release_rate`
  (from `payable_item_custom_rates`), and the snapshot's `revenue_type` /
  `fp_or_md` when present. Legacy items (no snapshot row) come back with
  null rates so the frontend can flag them. `sale_total_amt` added for
  unpaid-ratio context.
- `GET /api/v1/account-payable/employees` — per-employee running open
  payable. Aggregates each employee's item-share of every open + partial
  bill: `share = item.revenue × bill.remaining_unpaid / bill.sale_total_amt`.
  Fully-paid bills excluded. Returns `PayableEmployee[]` sorted by
  `total_payable` desc.
- `GET /api/v1/account-payable/employees/:employee_code/bills` — one
  employee's open/partial bills with items scoped to that employee and
  `employee_share` precomputed.
- `GET /api/v1/account-payable/payments?status=` — payments queue.
  Source: receipt_type=0 negative-Charge tender events from the past
  24 months (excludes returns + deposit-on-account). Multi-tender-row
  docs aggregate to one queue row. Statuses per the CR's lifecycle rule:
  - `unmatched` — no REF_SALE_SID matching a known bill AND no Postgres
    linkage; `is_overdue=true` when payment month is past.
  - `matched_pending (ref_sale_sid)` — REF_SALE_SID hits a real bill +
    current month. Read-only (kept for future-proofing; 0 hits today).
  - `matched_pending (manual)` — Postgres linkage exists + current month.
  - Released (matched + past month) drops out of the queue.
  Each row carries `suggested_bills` — the customer's open + partial
  bills sorted oldest-first.

### Added — write endpoints

- `POST /api/v1/account-payable/reconcile` — save a manual linkage
  (or replace an existing one).
  - Validates `SUM(allocations.amount) == payment.amount` (no partial
    confirms in v1).
  - Enforces cumulative cap per allocation:
    `SUM(other payments' amount_applied for bill) + new ≤ bill.original_charge`
    — error message names the bill's `doc_no` and the exact overflow.
  - Same shape as existing → idempotent no-op. Different shape → DELETE+
    INSERT in one transaction. Concurrent change detected via DELETE
    rowcount mismatch → 409 `Conflict` (frontend interprets as graceful
    refresh).
  - Returns `ReconcileResult` with `outcome` ('released' for past-month
    payments, 'matched_pending' for current), `affected_months`, and for
    released outcomes `affected_employee_count` + `total_release_amount`
    (computed as `Σ revenue × effective_rate × amount/original_charge`
    over allocated bills, joined to `payable_bill_rates` and custom
    rates). `payment` is null in v1 — full `PendingPayment` shape is
    deferred; frontend should refetch the queue after reconcile.
- `POST /api/v1/account-payable/payments/:payment_doc_sid/unmatch` —
  DELETE every linkage for the payment. Idempotent — returns
  `deleted_count`.
- `PATCH /api/v1/account-payable/bills/:bill_sid/items/:upc/rate` — set
  or clear a per-item custom rate override.
  - `custom_release_rate=null` → DELETE only. No propagation.
  - Set on a non-legacy item (has `payable_bill_rates` row) → UPSERT
    only.
  - Set on a legacy item → UPSERT targeted row + propagate the same
    rate to every other legacy item that classifies to the same
    `(revenue_type, fp_or_md)` across every open/partial bill in the
    SAME creation month. Classification uses a private `_classify_item_bucket`
    helper that mirrors commission's CR #61 priority chain.
  - Returns `UpdateItemRateResult` with refreshed `bill` + `propagated_to_bill_count`
    + `propagated_item_count`.

### Added — schema

- `payable_reconciliations` Postgres table (manual payment→bill linkages).
- `payable_item_custom_rates` Postgres table (per-item release-rate
  overrides). Both idempotently created in `AccountPayableService.init_database`
  and wired into `scripts/database/init_db.py`.

### Added — permissions seed

- `ACCOUNT_PAYABLE` section added to `permissions/service.py`.
  Default departments: HR + ACC. Default roles: ADMIN + MANAGER.
  Section + dept/role mappings seeded by `init_permission_tables` and
  live in shared Postgres.

### Behavior — depends on commission v2.1.0

- Reads `payable_bill_rates` (commission CR #61) for `auto_release_rate`.
  Items on bills whose creation month was never `calculate`-d in v2.1.0+
  show as legacy (null rate). User can override via PATCH /items/.../rate.
- The HEA-as-fashion cutoff (`HEA_AS_FASHION_FROM_MONTH = '2026-04'`)
  is honored by AP's classifier so propagation matches commission's
  bucket logic for any given month.

### Out of scope (per CR §"Out of scope")

- Bulk reconcile (single-payment-per-request in v1).
- Write-off / uncollectable state.
- Audit-trail UI (`created_by`/`set_by` columns populated for v1.1).
- Commission release integration (`released_by_category` in
  `commission/calculate`) — separate follow-up PR on the
  `feature/commission` branch.

### Verified

- 71 unit tests pass (3 schema + 12 repository + 17 reads + 30 writes +
  9 queue).
- Live-verified against shared Oracle + Postgres:
  - 127 bills in the active 24-month window (8 open, 3 partial,
    116 fully_paid). 290M VND outstanding AR.
  - 8 employees with non-zero open payable; reference values cross-check
    against CR #59 memory (GL005=56.98M, GH100=55.84M exact match).
  - 72 unique payment receipts surfaced in the queue, totalling
    ~3.4B VND of unmatched AR going back to 2024 — the backlog the
    frontend will help finance work through.
  - Write paths verified end-to-end: set + read-back + clear of a custom
    rate on a real legacy item (bill 781753658000125384 UPC 218103) with
    self-cleanup so DB returns to its pre-test state.

### Open items for follow-up

- Commission release integration: extend `calculate_personal_commissions`
  to read `payable_reconciliations` and populate `released_by_category`.
  Lives on `feature/commission`, will be commission v2.2.0 (MINOR —
  additive shape, `released_by_category` previously always empty).
- Full `PendingPayment` shape on reconcile response (currently null).

## [0.1.0] — 2026-05-29

Initial scaffold for CR #60. Pre-1.0 — endpoints exist but return 501.

### Added
- Module skeleton: `__init__.py` / `routes.py` / `service.py` /
  `queries.py`.
- 7 endpoint stubs under `/api/v1/account-payable/*`:
  - `GET  /employees`
  - `GET  /employees/:employee_code/bills`
  - `GET  /bills?search=&status=`
  - `GET  /bills/:bill_sid`
  - `GET  /payments?status=`
  - `POST /reconcile`
  - `POST /payments/:payment_doc_sid/unmatch`
- `AccountPayableService.init_database()` creates the
  `payable_reconciliations` Postgres table + indexes idempotently.
- Blueprint registered in `app/main.py`.

### Status
All read/write methods currently raise `NotImplementedError` and the
routes return 501. The frontend on `feature/account-payable` ships with
mocks (`VITE_PAYABLE_MOCK=true`) so UX can be reviewed before backend
implementation begins.

### Related
- CR #60 — full spec in
  `GBL_HR_Frontend/docs/cr/account-payable.md`.
- Contract types — `GBL_HR_Frontend/src/features/account-payable/types.ts`
  is the source of truth for request/response shapes.
- Builds on CR #59 Phase B (commission v2.0.0) — reuses the
  Charge-tender ledger replay from
  `CommissionRepository.get_unpaid_bill_amounts`. Once the linkage table
  is populated, commission's `released_by_category` will be wired up at
  query time.
