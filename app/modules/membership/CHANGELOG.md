# Changelog — membership

All notable changes to this module. Versioning per
[CLAUDE.md → Branch & Version Conventions](../../../CLAUDE.md).

## [1.3.0] — 2026-12-28

**Rejecting an upgrade or downgrade picks what happens instead; no reason is typed.**
The user said: "now user doesnt need to type a reason for rejection but rather has 2
option, renew, upgrade / downgrade depends on the proposal, if propose to upgrade
then the rejection can suggest renew and downgrade, and user can select downgrade
to a specific tier".

- **`POST /alerts/decision` takes `tier`** (reject only):
  - `RENEW` or empty: the old rejection. The tier is kept and Valid from moves on.
  - A tier from `rules.reject_tiers(kind, current_tier, target_tier)`: any of Member,
    Gold, Diamond except the current tier and the suggested one, above or below. So a
    rejected Member → Diamond upgrade can upgrade to Gold instead, and a rejected
    Diamond → Member downgrade can downgrade to Gold (user: "its posible to have a
    different upgrade option to a different tier from the suggestion" … "same with
    downgrade"). Stored as the new column `membership_alerts.decided_tier`, status
    `rejected`.
  - An alert the tier is not allowed for (in bulk) is skipped and counted in `skipped`.
  - An unknown tier is refused.
  - **`note` is optional now.** "A reason is required to reject" is gone.
- **IT email:** a rejection with a `decided_tier` goes on the **Upgrade** or
  **Downgrade** sheet by whether that tier is above or below the current one
  (`section_of(kind, status, decided_tier, current_tier)`). New tier is the
  chosen one; the Valid from rules of those sheets apply (downgrade: the membership
  year now beginning; upgrade: the day sent). The Note defaults to
  "Upgrade to Diamond not approved: Member instead". After sending it waits as Sent
  to IT and resolves as `tier_updated` once Retail Pro shows the change.
- **Another tier chosen instead still declines the suggested upgrade** for 365 days
  (`declined_upgrades`), so the same bills do not raise it again from the lower tier.
- Undo, and an alert raised again, clear `decided_tier`.
- **Migration:** `ALTER TABLE membership_alerts ADD COLUMN IF NOT EXISTS decided_tier TEXT`
  in `init_database()`. Run it after the deploy.
- Tests: new `test_reject_choice.py` (26). `test_reject_needs_a_reason` became
  `test_reject_needs_no_reason`; the route test passes `tier`.

## [1.2.0] — 2026-12-27

**Retail Pro's stale Valid from goes to IT; the Customers tab shows both dates.**
The user said: "the tool should assume to raise the valid from date to the latest 12
months aniversary but at the sametime raise a either an alert or a to sent to IT
to udpate the retailpro valid from date. in customer there should also be a
separate column to show the tool valid from date and the retail pro vaid from
date".

- **The roll is unchanged.** Since 1.0.0 the tool has used Retail Pro's date rolled
  forward to its latest anniversary before `VALID_FROM_BASELINE` (2026-12-01):
  01-Apr-24 → 2026-04-01, review 2027-04-01. The baseline stays fixed. Rolling
  to the anniversary before *today* would mean no review date ever passes, so
  nobody would be renewed or downgraded.
- **New kind `VALID_FROM_UPDATE`**, raised for a Gold or Diamond customer whose
  date the tool rolled (`valid_from_source == 'rolled'`).
  - Approved automatically, like RENEW (`AUTO_APPROVED_KINDS`), so it goes straight to Ready to send.
  - Not raised beside an UPGRADE, RENEW or DOWNGRADE, which give IT a new Valid from of their own.
  - A moved review date replaces it (`REVIEW_SUPERSEDES`).
  - Evidence adds `rp_valid_from`. The fingerprint carries the rolled date.
- **IT email:** new section `valid_from`, on the **Renew** sheet.
  - The reason reads "Valid from out of date: the latest anniversary (next review …)".
  - Current Valid from is Retail Pro's; New Valid from is the rolled date, worked out at send time.
  - The item is left out if Retail Pro already shows a current date.
  - After sending it waits as **Sent to IT**. Once Retail Pro shows the date (no roll needed), it resolves as `tier_updated` ("Updated in Retail Pro").
  - Queue items also carry `current_valid_from` (Retail Pro's parsed date) for the preview.
- **`GET /customers` rows add:**
  - `valid_from_tool`: the date the policy uses, for Gold/Diamond only.
  - `valid_from_rp`: Retail Pro's, parsed.
  - `valid_from_source`: 'rolled', 'tool' or 'retail_pro'.
  - `rp_outdated`: true while Retail Pro does not show the tool's date. This covers a roll, and a renewal or rejection sent to IT that IT has not entered yet.
- **Counts as of 2026-12-27:**
  - Production, read-only, rules run in memory: 369 of 433 Gold/Diamond customers roll, and **360 get a VALID_FROM_UPDATE**. The other 9 have a RENEW, DOWNGRADE or UPGRADE. Every other kind is unchanged.
  - Local evaluate against live Oracle: the same 360. Ready to send is then 365.
- **`GET /customers` rows add `progress` {renew, upgrade}** (user, 2026-12-28: "in
  customer tab add 2 column for progress bar for the current tier renew and
  upgrade (similar to the one in alert)"). This is `tier_progress()` on the row's
  stored spend and largest bill, at today's thresholds, the same as the Alerts tab.
  Both are null before the first policy check. Renew is null without Gold or
  Diamond; upgrade is null for Diamond and Staff.
- No schema change and no migration. The requests appear at the next policy
  check (02:00 +07, or Sync now) and go to IT only when a user presses Send to IT.

## [1.1.0] — 2026-12-27

**Customers tab lists everyone, highest spend first, with a tier filter**
(user, 2026-12-27: "it should show all customer and order them base on latest 12
month spending. The tab should also have a filter for memebership type", then
"order by the current spending of their current 12 month membership period").

- **The spend is what the policy counts** (`spend_row()`): for a Gold/Diamond
  customer with a Valid from, the **current membership year**, from Valid from
  to today, or to the day before the review date once that has passed
  (`spend_kind` 'period'). For anyone else, the **last 12 months**: today and
  the 364 days before ('rolling'). VAT included, net of returns, bills after
  the check's date excluded. This is the same window and figure as the customer
  dialog; checked on the local database for the top 8 customers.
- **New table `membership_spend`** (customer_sid PK, `spend`, `largest_bill`,
  `bills`, `spend_from`, `spend_to`, `spend_kind`, `as_of`). ⚠ **Schema change:
  run `MembershipService().init_database()` after the deploy.** Until then
  `GET /customers` returns 500.
- **`evaluate()` rewrites it** for every customer from the bills it already
  reads, so there is no extra Oracle query (local run: 5.5 s, 6,941 rows).
  Replaced in one transaction under an advisory lock (`_SYNC_LOCK_KEY + 3`). The
  run summary gains `spend_customers`.
- **`GET /customers?q=&tier=&page=&page_size=`**: every customer when `q` is
  empty (the old two-character minimum is gone), ordered by `spend` desc, then
  tier, then name. `tier` is DIAMOND / GOLD / MEMBER / STAFF, or NONE for no
  tier; anything else returns 400 `BAD_TIER`. `page_size` defaults to 50,
  capped at 100. The response adds `total`, `page`, `page_size`, `tier_counts`
  (the customers `q` matches by tier, before the tier filter; `NONE` for no
  tier) and `spend_as_of` (the last check's date; null before the first). Each
  customer gains `spend`, `largest_bill`, `bills`, `spend_from`, `spend_to`
  and `spend_kind` (all null before the first check).
- `MembershipRepository.search_customers` is replaced by `customers_page`.

## [1.0.0] — 2026-12-25

New module behind **Management → Membership** (permission section `MEMBERSHIP`,
seeded but granted to nobody: an admin grants it on the access page, like
`CUSTOM_REPORTS`). It does two things: it **tracks** every customer's tier over
time, and it **checks** every customer against the membership policy and raises
alerts.

**The tool never changes a tier.** The Oracle account is read-only, and the user
asked for notification, not automation (2026-12-25: "Our tool dont edit the
membership … The tool can check the condition of each customer and notify the
tool.user that they need to update the membership in retailpro"). An alert tells
IT what to change in Retail Pro; the next daily sync sees the change and resolves
the alert itself.

### Tier tracking

The tracking was first written into crm 1.3.0 and moved here before it was
deployed. `init_database()` renames any `crm_membership_*` tables a local database
still holds.

**Why.** The membership tier (MEMBER / GOLD / DIAMOND, plus one STAFF) lives in
`RPS.CUSTOMER.INFO1`, and Retail Pro **overwrites it in place**. Nothing in Oracle
keeps the old value. The `LTY_*` loyalty tables, `CUSTOMER_CLASS` and
`LTY_CUST_LVL_HIST` are all empty, invoices carry no tier, and `RPS.AUDIT_LOG` is
empty. The only older copy is the one-off backup
`REPORTUSER.CUSTOMER_BKDEC062023`. On 2026-12-25 tiers were being re-graded live:
Diamond went from 296 to 257 and Gold from 197 to 176 within about an hour. Each of
those changes is lost unless something records it.

**Model.** Two of the module's tables hold the tracking:

- `membership_customers` holds the latest Oracle read, one row per customer
  (code, name, phone, tier, "Valid from", active). It is replaced on every sync.
- `membership_history` is an **append-only** log of tier changes:
  `old_tier → new_tier`, `effective_date`, `source`, `estimated`. A `new_tier` of
  NULL means the customer no longer has a tier.

**Reading a tier at a date D.** The tier is the latest event on or before D. If a
customer has no event that early, the tier is *unknown*, never "non-member".

**Sync.** `MembershipService.sync()` reads every customer's `INFO1` (inactive
customers included, so a removed tier is seen) and diffs it against the latest
recorded tier. It runs in one transaction under `pg_advisory_xact_lock`, so the
daily job and the admin button cannot both append the same change. Running it twice
with no change in Oracle appends nothing; this was verified on live data. It runs:

- daily, as the first step of `scripts/jobs/crm_recompute.py` (`run_daily()`: sync,
  then the policy check). It is independent of the RFM pipeline: a failure in
  either one does not stop the other, and the job exits 1;
- on demand, from **Sync now** — `POST /membership/sync` (MEMBERSHIP section).

A change is dated the day the sync **sees** it, except that a sync before 06:00
local dates it to the previous day. The daily timer fires at **02:00 +07**
(19:00 UTC; user, 2026-12-25, was 03:00 UTC = 10:00 +07), so a day's edits land
on that day, and an edit on the last day of a month stays in that month.

**Backfill.** `scripts/jobs/membership_backfill.py` is run **once**, before the
first sync, and is a dry run by default. It seeds the history from three sources:

- the 2023-12-06 backup, giving the tier on that day;
- the "Valid from" field (`UDF1_STRING`), used to date changes made since then.
  A customer created after the backup is dated by their creation date instead;
- a full CSV snapshot of `RPS.CUSTOMER` taken on 2026-12-25 at 13:36, which is the
  first exact observation.

Everything before the snapshot is marked `estimated`. A change with no usable date
is not given an invented one. It stays on the snapshot event with
`date_unknown = TRUE`, and the daily check raises an **`UNDATED_CHANGE`** alert
for it (user, 2026-12-25: "leave it as an alert for it to set later"). Correcting
that entry with the real date supersedes it and resolves the alert as `date_set`.

**The Valid-from rule (user, 2026-12-25).** "Valid from" is the date the *current*
tier was applied. Before that date, a Gold or Diamond customer held the tier below
it, on the ladder Member → Gold → Diamond. Two decisions came with the rule:

- **The backup wins where both sources speak.** 135 customers are Diamond both in
  the backup and today, yet have a 2024–26 Valid from. These are renewals, so they
  stay Diamond and are not shown as Gold.
- **The rule applies to Gold and Diamond only.** A Member's Valid from often marks a
  *downgrade*: 46 Members were Gold or Diamond in the backup.

In practice the rule adds an `assumed` tier-below period for VIP customers who are
not in the backup. It runs from their creation date, or from the backup date if
there is none, until Valid from.

Dry run on production data: 5,114 events (backup 2,236, Valid-from dated 279,
assumed tier-below 105, creation-dated 76, snapshot 2,418), and 33 changes with no
date.

**Corrections.** History is append-only. `POST /customers/<sid>/history` appends a
`correction` event (note required, never dated in the future); with
`supersedes_id`, the event it replaces gets `superseded_by` set and is kept. Every
read skips superseded rows except the customer detail, which shows them struck
through.

### Policy checks

The policy (document "Mô tả việc nâng hạng khách", and the user, 2026-12-25):

| Tier | One bill | or 1-year cumulative |
|------|----------|----------------------|
| GOLD | ≥ 5,000 USD | ≥ 10,000 USD |
| DIAMOND | ≥ 10,000 USD | ≥ 20,000 USD |

Keeping a tier needs the same. The CEO or a manager may grant an exception.

**Amounts** are VND as paid, VAT included (`PRICE × QTY × (1 − DISC_PERC/100)`,
which equals `DOCUMENT.SALE_TOTAL_AMT`). Each bill is net of whatever was later
returned from it. A return line points at the sale line it reverses through
`RETURNED_ITEM_INVOICE_SID → DOCUMENT_ITEM.SID`; all 656 returns since 2025
resolve. The return is counted on the date of the original bill. The USD
thresholds are converted at a configured rate, because `RPS.EXCHANGE_RATE` is
empty. The default is 26,080, the Vietcombank USD sell rate on 2026-12-25.

**Valid from rolled forward** (user, 2026-12-25). Most Retail Pro Valid from
dates were set once, long ago, and never updated. Read as is, nearly every Gold/
Diamond customer would be a year or more overdue and flagged for downgrade. So
the tool uses Retail Pro's date rolled forward in 12-month steps to its **latest
anniversary before 2026-12-01** (`rules.VALID_FROM_BASELINE`,
`rules.roll_valid_from`; first set to 2026-06-01, then moved to 1 Dec 2026 by the
user the same day). For example, 07-Jul-24 → 07-Jul-26 (review 07-Jul-27),
01-May-24 → 01-May-26 (review 01-May-27), and 15-Dec-24 → 15-Dec-25 (review
15-Dec-26, overdue). A date on or after
the baseline is kept. This happens only inside the tool
(`service.apply_override`, `valid_from_source = 'rolled'`). Retail Pro is not
changed, and the IT workbook's "Current Valid from" still shows Retail Pro's own
date, so IT can find the record. A date the tool holds after a renewal,
rejection or review move takes precedence over the roll. In local data on
2026-12-25, 369 of 433 Gold/Diamond customers roll, and 13 reviews are overdue.

**Spend window = the membership year** (user, 2026-12-25). The spend counted is
the bills from Valid from to the day before the review date, not a fixed last 12
months (`rules.spend_window`). While the year is still running it is Valid from →
today. A customer with no Valid from, or no VIP tier, is judged on the last 12
months. Once the review date has passed, bills after it belong to the next
membership year. They do not renew the year that ended, but they can still
raise an `UPGRADE`. Bills are read back to the earliest window start, capped at
3 years, and at least 12 months back for the customer dialog's bills list
(`service.bills_since`).

**Findings** (`rules.evaluate_customer`, pure logic):

- `UPGRADE`: the spend window qualifies for a higher tier. After the review date
  the running year (review date → today) counts too. It is marked
  `approval_required` when only the cumulative route qualifies, because the policy
  has those approved.
- `RENEW`: the membership year (Valid from + 1 year) is over and the customer
  still qualifies. Keep the tier and update Valid from (user: renewals are alerted).
- `DOWNGRADE`: the year is over and the customer does not qualify. The target is
  the tier they do qualify for, or MEMBER.
- `AT_RISK`: the review is within `review_notice_days` (default **90, three
  months**; user, 2026-12-25) and the membership year so far does not yet qualify.
  This is informational.
- `MISSING_VALID_FROM`: a Gold/Diamond customer whose Valid from cannot be parsed.
- `UNDATED_CHANGE`: not a policy check. A backfilled tier change with no known
  date (33 in the dry run); it resolves once corrected.

**Either condition triggers a finding:** one bill, or the spend window's total. The check
runs every day (`run_daily`), so a customer is flagged the day after whichever
condition is met. Which one was met is stored in the evidence as `route`
(`single` / `cumulative` / `both`) and shown on the alert.

An active exception at or above the tier held suppresses `DOWNGRADE` and
`AT_RISK`. STAFF is outside the policy.

**Alerts.** `membership_alerts` is unique on `(customer_sid, fingerprint)`. The
fingerprint is `kind:target:tier:valid_from`, so a dismissed finding is not raised
again. Any edit IT makes in Retail Pro changes the fingerprint, so a later
condition is raised afresh. Each evaluation does the following:

- creates alerts for new fingerprints: `open`, or `approved` by `system` for
  RENEW and MISSING_VALID_FROM;
- refreshes the evidence of live alerts (open, approved, rejected, waiting);
- resolves live alerts that are no longer found, with the resolution
  `tier_updated` when the tier or Valid from changed, else `no_longer_applies`.
  A decided alert that has not been emailed yet is closed too, so IT is never
  told to make a change that no longer applies.

The Valid from in a fingerprint is the parsed date (`vf_key`), so the tool's own
`2026-04-01` and Retail Pro's `01-Apr-26` count as the same date.

**Approve / reject, then one IT email (user, 2026-12-25).** The per-alert
"Sent to IT" action is gone.

| Status | Meaning |
|---|---|
| `open` | UPGRADE/DOWNGRADE to decide; AT_RISK / UNDATED_CHANGE are notices (dismiss with a reason) |
| `approved` | approved by a user, or by `system` (RENEW, MISSING_VALID_FROM): queued for the IT email |
| `rejected` | not approved: tier kept, `new_valid_from` set; queued for the IT email |
| `waiting` | emailed (approved upgrades, downgrades and missing Valid from) until the sync sees the change |
| `dismissed` / `resolved` | closed |

- **Reject** needs a reason. Valid from moves to `latest_anniversary(valid_from,
  today)`: 12 months on, repeated while a review is over a year overdue (else a
  review missed in 2025 would land on a date already due and re-raise the same
  downgrade the next morning). When there is nothing to move (no tier yet, no
  Valid from, or the first year still running) the alert is resolved
  `rejected` at once, with nothing for IT.
- **Undo** returns a user's decision to `open` until it is emailed.
- **Send to IT** emails the whole queue in one message. **Template (user,
  2026-12-25):** the body is a short request to update Retail Pro from the
  attached Excel file and carries no customer data. The attachment
  `membership_updates_<date>.xlsx` (`it_email.workbook`, openpyxl) always has three
  sheets: **Upgrade** and **Downgrade** (current → new tier, current and new
  Valid from) and **Renew** (tier kept, current and new Valid from, with a Reason
  column). Renew also holds the rejected upgrades/downgrades, the moved review
  dates, and missing Valid from (no new date: IT enters the card's start date).
  Dates are real Excel dates shown `dd-mmm-yy`, as Retail Pro shows them.
  New Valid from: upgrade = the send date; downgrade and renew = the membership
  year now beginning (`latest_anniversary`); rejected / review moved = as
  decided. The
  send claims the queue first (`membership_it_emails.status = 'sending'`, alerts
  get `it_email_id`), so a double click or two users cannot send it twice; a
  changed queue is refused (`QUEUE_CHANGED`, 409). On a mail failure the queue is
  put back (`SEND_FAILED`, 502). On success: approved changes → `waiting`;
  renewals → resolved `sent_to_it`; rejections → resolved `rejected`.
- For renewals and rejections the tool **holds the new Valid from itself**
  (`membership_valid_from_overrides`) and the policy checks use it while Retail
  Pro still shows the date it replaced. Once IT enters any date, Retail Pro wins.
  A renewal's new date is worked out at send time.
- **Move the review date** (`PUT /customers/<sid>/review-date {review_date, note?}`,
  user 2026-12-25). The new date must be after today and ≤ 3 years ahead, for a
  Gold/Diamond customer with a Valid from. It goes to the Send to IT pile FIRST
  (user): a `REVIEW_MOVED` alert, `approved` by the user, with
  `new_valid_from = review − 1 year`. The customer's unsent DOWNGRADE / RENEW /
  AT_RISK alerts close as `review_moved` (`superseded_by_alert`); **Undo**
  (`decision: undo`) cancels the move and brings them back. One move per customer
  at a time; refused while a change for the customer is `waiting`. The nightly
  check never resolves a queued move. On send: resolved `sent_to_it`, the tool
  holds the new Valid from, and `evaluate_one` re-checks that customer at once
  (reconciling only its alerts), so a near review shows as AT_RISK. Email
  section `review`.
- Recipients: `membership_settings.it_recipients`, edited on the Settings tab
  (validated, de-duplicated, at most 20). A settings save without the field keeps
  the list. Mail goes through `app.core.mail`: dry-run outside production, SMTP
  from the server `.env` in production. The preview reports which (`mail_mode`).

**Backlog.** The user asked to "Alert all of them now". A dry run on production
data as of 2026-12-24 found UPGRADE 16 (5 of them `approval_required`), RENEW 85,
DOWNGRADE 289 (Diamond→Member 104, Gold→Member 135, Diamond→Gold 50), AT_RISK 4
and MISSING_VALID_FROM 3. It read 15,516 bills in 4.8 s.

### Tables

`membership_customers`, `membership_history` (+ `created_by`, `superseded_by`,
`date_unknown`),
`membership_settings` (one row, + `it_recipients`), `membership_alerts` (+
`decided_by`, `decided_at`, `new_valid_from`, `it_email_id`, `superseded_by_alert`; status CHECK now has
`approved` and `rejected`), `membership_exceptions`, `membership_runs` (a log of
every sync and evaluation), `membership_it_emails` (each IT email: sender,
recipients, counts, item snapshot, result) and `membership_valid_from_overrides`.

### API (`/api/v1/membership`, every route `@section_required('MEMBERSHIP')`)

| Method | Path | |
|--------|------|-|
| GET | `/status` | tracking start, last sync, `sync_stale` (> 36 h), last evaluation, alert counts, last 30 runs |
| POST | `/sync` | sync + evaluate now (`run_daily`) |
| GET | `/changes?days=30` | changes seen by the sync, and corrections |
| GET | `/alerts?status=active\|queued\|open\|approved\|rejected\|waiting\|dismissed\|resolved&kind=` | `active` = open + approved + rejected + waiting; `queued` = approved + rejected. Each alert carries `progress {renew, upgrade}` (`rules.tier_progress`, at today's thresholds): % of the way to keeping the tier held (Gold/Diamond) and to an UPGRADE alert's target, else the next tier up; the better of one bill and the total, floored; null without spend |
| GET | `/alerts/count` | `{open, approved, rejected, waiting, <status>_<KIND>, …}` (queued counts exclude a send in progress) |
| PATCH | `/alerts/<id>` | notices only: `{status: open\|dismissed, note}` |
| POST | `/alerts/decision` | `{ids: [...], decision: approve\|reject\|undo, note}` → `{updated, skipped}` |
| GET | `/it-email` | preview: recipients, `mail_mode`, counts, sections |
| POST | `/it-email/send` | send the queue (400 `NO_RECIPIENTS`, 409 `QUEUE_CHANGED`, 502 `SEND_FAILED`) |
| GET | `/it-email/history` | last 30 IT emails (without the item snapshot) |
| GET | `/customers?q=` | search name / phone / code (≥ 2 chars) |
| GET | `/customers/<sid>` | identity, live standing (+ `review_notice_days`), bills, history incl. superseded, exceptions, alerts |
| PUT | `/customers/<sid>/review-date` | `{review_date, note?}`: queue a review date move for IT |
| POST | `/customers/<sid>/history` | correction `{new_tier, effective_date, note, supersedes_id?}` |
| POST | `/customers/<sid>/exceptions` | `{tier: GOLD\|DIAMOND, granted_by, reason, valid_until?}` |
| POST | `/exceptions/<id>/revoke` | |
| GET / PUT | `/settings` | thresholds, rate, notice days and `it_recipients`; Diamond must exceed Gold |

Customer IDs go out as strings, because they exceed JavaScript's safe integers.

### Review fixes (PR #95, 2026-12-25)

- **Sync waits for the backfill.** `sync()` refuses with `NO_BACKFILL` (409)
  while `membership_history` is empty. The already-installed `crm_recompute`
  timer runs the sync after deploy; recording every customer as `initial`
  would make the backfill refuse and lose the 2023 history. `run_daily` then
  skips the check too. `sync(allow_initial=True)` starts tracking without a
  backfill, on purpose.
- **No dry-run sends on a shared database.** With the dry-run mailer, Send to IT
  works only under `FLASK_ENV` development/testing (local DB). Anywhere else
  `mail_mode` reads as an error and the send is refused with `MAIL_NOT_READY`
  (409), so alerts never close without IT being emailed.
- **A sent email is always recorded.** `finish_email` is retried 3 times. If it
  still fails, the email is marked as gone out (`sent_at`, `result`, still
  `sending`) and the API answers `recorded: false` with a warning.
  `recover_stuck_emails()` runs before each send and in the nightly run: it
  finishes emails that went out, and puts back in the queue those still
  `sending` after 30 minutes with no record of going out.
- **Findings come back.** A finding whose alert the system closed
  (`no_longer_applies`, `tier_updated`, `date_set`) reopens that alert when the
  condition returns, e.g. after an exception expires. A user's dismissal or
  rejection, or an alert already sent to IT, is still never raised again.
  `apply_findings` now also returns `reopened`.
- **A rejected-and-closed upgrade no longer hides the review.** When the upgrade
  found was rejected with nothing to move (no tier, or first year), the check
  runs again without it (`evaluate_customer(skip_upgrade=True)`), so the year
  still gets its RENEW/DOWNGRADE.
- **One item per customer, in one place** (user). A customer waiting in
  Ready to send is not also listed under Active, and gets one Valid from per
  email:
  - The `active` status group is now `open` + `waiting`; `approved`/`rejected`
    are only in `queued` (Ready to send).
  - Moving the review date again while a move is queued **updates that move**
    (date, Valid from, note) instead of adding a second one
    (`repository.move_review`, under the customer's advisory lock).
  - Moving the review date of a customer whose upgrade is approved and unsent
    **updates the upgrade's Valid from** (`new_valid_from`, used by the IT
    email instead of today). Undoing the approval clears it.
  - Otherwise a new `REVIEW_MOVED` is queued and the customer's unsent
    DOWNGRADE / RENEW / AT_RISK / **UPGRADE** alerts close (`review_moved`);
    Undo on the move reopens them.
  - The nightly check raises nothing new for a customer with a queued move
    (`apply_findings` skips them unless the alert is already live).
  - Refused only while that item is in an IT email being sent right now.
  - `PUT /customers/<sid>/review-date` returns `alert_id` and `updated`
    (`'review'`, `'upgrade'` or `null` for a new move).
- **The strongest exception applies** (`rules.strongest_exception`): a newer
  Gold exception no longer hides an older, still-valid Diamond one. This holds
  in the nightly check, the customer dialog and the one-customer re-check.

### Review fixes, round 2 (PR #95)

- **A stuck IT email blocks nothing.** `recover_stuck_emails` handles each
  email on its own (a failure is logged and counted as `failed`; that email
  stays `sending` and is retried), and `send_it_email` goes ahead if recovery
  itself fails. A renewal, extension or review move with no new Valid from (its
  Valid from no longer parses) is left out of the email; the nightly check
  closes it or raises a missing Valid from. `finish_email` never stores an
  empty Valid from.
- **A rejection lasts 12 months** (`DECLINE_DAYS = 365`). After that the same
  finding reopens the alert, and `declined_upgrades` (now given `today`) stops
  hiding the upgrade. Before, a Member or untiered customer, whose fingerprint
  never changes, could never be flagged for that tier again once rejected.
  Other user closures (dismissed, sent to IT, review moved) never expire.
- **Sync now answers with an error status** when the run failed: `run_daily`
  puts the first failure's `code` and `error` at the top (`NO_BACKFILL` 409,
  `SYNC_FAILED` 502, `EVALUATE_FAILED` 500); the details stay under `sync` and
  `evaluate`.
- **Wrong-typed fields give a 400, not a 500**: text fields that are not text
  read as blank, `valid_until` that is not a string is refused,
  `it_recipients` must be a list of strings (or one string), and the whole-
  number settings refuse decimals (`5000.5` used to be stored as 5000).
- **January's "from" tier**: each row of the year view carries
  `prev_year_tier`, the tier at 31 Dec of the year before when known.
- `MembershipService.get_year(year=None)` defaults to the local year, so the
  CRM route no longer imports the membership module's internal clock helper.

### Review fixes, round 3 (PR #95)

- **A rejected upgrade holds for 12 months.** `declined_upgrades` returns
  `(customer_sid, target_tier)` and the check skips an upgrade to that tier.
  It used to match the fingerprint, which includes the Valid from: rejecting
  an upgrade found after the review date moves the Valid from to the latest
  anniversary, the same bills still fall in the new year, and the upgrade came
  back as a new alert the morning after the email. An upgrade to a different
  tier is still raised.
- **Text starting with `=` stays text in the IT workbook.** openpyxl stores it
  as a formula, so a reason like `=> keep gold` corrupted IT's file.
- **A sync that loses most customers is refused** (`SYNC_REFUSED`, 502):
  `record_sync` checks, under the lock, that Retail Pro returned at least half
  of the customers held (`SYNC_MIN_SHARE`). An empty result used to empty
  `membership_customers`, and the next check closed every live alert as
  `tier_updated`. The daily run still checks on the tiers held.
- **UNDATED_CHANGE alerts are keyed on the history entry only**
  (`UNDATED_CHANGE:<event id>`, `rules.undated_key`). The customer's tier and
  Valid from were in the key, so a later renewal or tier change closed the alert
  as `date_set` without any date being set, and reopened a dismissed one. On a
  database with such alerts, the first check after this release swaps each one
  for its new key once (none in production: the module is not deployed yet).
- **The exchange rate must be a finite number below 1e10** (the column is
  NUMERIC(12,2)); `NaN` made every threshold NaN, so nobody qualified for
  anything. The whole-number settings refuse values past the INTEGER range.
- **The backfill checks for history under the lock**
  (`insert_backfill_events` raises `HistoryNotEmpty`), so two runs at once
  cannot both write.
- CI: the `crm` path filter includes `app/modules/membership/**`, since the
  CRM card's tests run through `MembershipService`.

### ⚠ Deploy

This release adds tables, and the backfill must run before the first sync:

1. Run `MembershipService().init_database()` over the `FLASK_ENV=remote` tunnel.
2. Run `scripts/jobs/membership_backfill.py --snapshot … --apply` from the Mac
   that holds the snapshot CSV. This is a production data write, so ask first. The
   script refuses to write once any history exists.
3. The next daily job (or **Sync now**) records changes since the snapshot and
   raises the backlog alerts.
4. Check the server `.env` mail settings (`MAIL_BACKEND=smtp`, `SMTP_*`). They
   are already set for the weekly report; the IT email goes out from that same
   mailbox. Then set the IT recipients on the Settings tab and send a first test
   with yourself as the only recipient.
5. Install the new timer (02:00 +07). `deploy.yml` does not install timers:
   `sudo cp scripts/jobs/systemd/gbl-crm-recompute.timer /etc/systemd/system/ &&
   sudo systemctl daemon-reload && sudo systemctl restart gbl-crm-recompute.timer`.
