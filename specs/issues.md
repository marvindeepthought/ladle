Public copy; the private original is in project files.

# Ladle issues (stage 11)

Status: reviewed by Kirushanth 9 Dec 2026; filed as GitHub issues #1 to #59. He applies `ready` (Gate E; #1 to #9 marked 9 Dec).

Criterion IDs (K, W, I, S, B, G, A, C, D) are the checks in prd.md section 12, section 13 and tech-design 16.4; each lives in exactly one issue. G tests not listed sit inside the B/I/C test they map to (tech-design 16.4). Issue text on GitHub is public: IDs and spec links only, no household data.

## Definition of done (every issue)

Every criterion in the issue is a test in `acceptance/`, written by the test author and green; ruff, mypy, unit and e2e green on CI for the latest commit; dry run works where the issue says so; a separate reviewer approved; an event logged for every new action and a check that it is written (prd 8.1); `CLAUDE.md`, specs and `known-limits.md` updated in the same PR; no secrets; **all fixtures synthetic** (no real bill, catalog, phrasing, chat or ID in the repo); nothing stubbed is called done.

## Caps per issue

3 review rounds; $1 test spend; $3 model evals (evals/caps.yaml). Hitting a cap stops the thread with a report.

## Labels

`wave:0`..`wave:5`, `area:harness|core|planner|intake|bot|kitchen|ops|capture|launch`, `needs-you`, `ready` (only Kirushanth).

🆕 Board: a GitHub Projects board owned by Kirushanth's account, fed only by its built-in workflows (auto-add new `ladle` issues, closed or merged → Done) and grouped by the `wave:` label. Nobody moves cards by hand. Agents can't write to it: Projects needs GraphQL, which agent sessions can't use. Filed 9 Dec as GitHub issues #1 to #59.

## Wave 0: human steps (run beside everything else)

| ID | Title | Acceptance (checks) | Depends |
| --- | --- | --- | --- |
| 00 | Catalog session `needs-you` | Seed file (private project files) with 40 to 60 dishes; after F4, `scripts/import_catalog.py --check <file>` → 0 errors, every dish has slot, main ingredients and repeat gap | none (check after F4) |
| 01 | Tamil audio voice test `needs-you` | 10 dish clips × 2 to 3 voices played to the cook; chosen voice understood on ≥ 90% of clips (tech-design 16.2); scores kept in private project files, only the chosen provider and voice in decisions.md | none |
| 02 | Prod accounts and secrets `needs-you` | Each listed in tech-design 13 exists, stored only in Fly secrets: prod Anthropic key (app $12, capture $6 limits), TTS key, backup bucket, uptime checker, KITCHEN_SECRET, CAPTURE_TOKEN; `fly secrets list` shows every name | F1 |

## Wave 1: guards first

| ID | Title | Acceptance (checks) | Depends | Eval |
| --- | --- | --- | --- | --- |
| H0 | Setup PR | Repo files from repo-draft/ (after a privacy pass on specs), pyproject, ruff/mypy/pytest skeleton, CI on pull_request with concurrency cancel, caches, 10-min job timeout, Kitchen E2E on path filter; every command in CLAUDE.md runs and passes on the empty app; `needs-you`: Kirushanth adds the job names as required checks in `protect-main` | none | code only |
| H1 | Acceptance guard | Fixture commit without `Ladle-Role: test-author` touching `acceptance/` → job fails; with it → passes; a commit not touching it → passes | H0 | code only |
| H7 | No-network test plugin | B8 (a test that calls api.telegram.org or api.anthropic.com fails the run, host named) | H0 | code only |
| H8 | Secret scan in CI | Fixture diff with a fake Anthropic key or Telegram token pattern → job fails; clean diff passes | H0 | code only |
| H9 | Personal-data check | A PR adding any image, a 9+ digit number, a phone number, an email, or a file under `evals/` other than run.py, bars.yaml, caps.yaml → fails; a fixture explicitly marked synthetic in `acceptance/fixtures/SYNTHETIC` passes | H0 | code only |
| H10 | Monthly hardening check | Scheduled workflow, 1st of the month: reads repo settings via the API and opens an issue to Kirushanth if secret scanning, push protection, the ruleset or the interaction limit is off or expires within 30 days | H0 | code only |

## Wave 2: foundations (all depend on H1, H7, H8, H9)

| ID | Title | Acceptance (checks) | Depends | Eval |
| --- | --- | --- | --- | --- |
| F1 | App skeleton | FastAPI app boots in pytest on a temp DB; migrations apply twice idempotently; /healthz 200; `fly deploy` of the empty app answers /healthz (`needs-you`: Fly deploy token as a network secret) | H1, H7, H8, H9 | code only |
| F2 | Event store | A1 | F1 | code only |
| F3 | llm.py | A2, A3; prompts load from app/prompts with a hash logged per call | F1 | code only |
| F4 | Data model and seed import | Every table in tech-design 4 created; `meals` and `proposals` carry row_version; synthetic catalog and usual-haul fixtures import; `import_catalog.py --check` reports missing fields | F1 | code only |
| F5 | Fake clock and replay tooling | `scripts/replay.py --clock <ISO> --data <private dir>` runs a job at a given time against a copy of the DB; a test runs the week plan at a fixed Sunday 21:00 | F1, F4 | code only |
| E0 | Eval runner | Fixture set → report with run ID, commit, prompt hash, scores, case IDs and no case text; held-out excluded unless `--held-out`; a `--cap` above caps.yaml refused | F3 | code only |

## Wave 3a: core logic (parallel)

| ID | Title | Acceptance | Depends | Eval |
| --- | --- | --- | --- | --- |
| P1 | Hard rules (prd 5.2 incl. rule 7) | W1, W14, W6, W4 | F4 | code only |
| P6 | Notes: parse, expiry, cancel, use-soon | W9, W16, I7 | F3, F4, P1 | code + note-parse set |
| I1 | Bill validation and duplicates | I1, I2, I6 | F4 | code only |
| I2 | Item normalization | I3 | F3, F4 | code + normalization set |
| S1 | Spend and shopping list (prd 5.8) | S1; shopping list: fixture pantry and next week's plan → list holds every tracked item the plan needs that is missing or expiring, and no staple | F4 | code only |
| B1 | Bot poller and allow-list | B1; G8; a 5,000-character message is cut to 1,000 with a note before any model call (G7, parser part) | F2 | code only |
| K1 | Kitchen pairing and auth | K5, K7 | F1 | code only |
| A3 | Backups and restore | A4 (dry run) | F1 | code only |
| V1 | Analytics views (prd 8.3) | Each view in 8.3 has a fixture test: events in → expected number out (followed share, screen used, swap rate, bot understood, unprompted per person, proposal outcomes, kitchen uptime, intake corrections, cost per day); week-1 backfill script stores told_cook_answered with device_role = system | F2 | code only |

## Wave 3b: planner and bot core

| ID | Title | Acceptance | Depends | Eval |
| --- | --- | --- | --- | --- |
| P2 | Planner pick, retries, code fill, relaxations | W2, W8, G9, 🆕 W17 (meal composition, prd 5.2 rule 8) | P1, F3 | code + week-plan set |
| B2 | Intent: choose_action | B5, B10, G6; G7 (one model call for the cut message) | B1, F3 | code only (set in E1) |
| B3 | Proposal framework and Confirm | B2 for skip_day and set_meal_status (each later action issue extends B2 to itself), B4, B7, B11, B12 | B2, F4 | code only |
| K2 | Kitchen page | K1, K3, K4, K8 | K1, F4 | code only |
| A1 | Alerts | A5 | B1 | code only |

## Wave 3c: jobs and actions

| ID | Title | Acceptance | Depends | Eval |
| --- | --- | --- | --- | --- |
| P3 | Week plan job and usual haul | W11; Sunday 21:00, no bill, empty pantry → plan from the usual haul (W10, plan part) | P2, B3, F5 | code only |
| P4 | Daily check job | W3 | P2, F5 | code + daily-check set |
| P5 | Fallback messages and anti-bloat | W12, W13, W15; W10 message part | P3, P4, B1 | code only |
| B4 | Read actions, slash commands, cap fallback, loop guard | B6; /list and admin summary return the fixture's expected text; 🆕 spend shows both groupings and labelled sources, and "show the Blinkit orders" lists purchases and opens one (left by S1, tech-design 4.2); 51st model call in an hour → no call, commands work, one alert (G10) | B2, S1, A1 | code only |
| B5 | Swap flow (named and preference) | B3, W5; B2 extended to swap_meal | B3, P1, P2, K2 | code + swap-by-preference set |
| B8 | skip_meal / unskip_meal | B13; B2 extended | B3, P2 | code only |
| B9 | Notes, plan_now and bill actions through the bot | B2 extended to add_note, cancel_note, plan_now, bill_save_anyway, bill_discard (🆕 correct_bill_line moved to I3, whose I4 needs it; tech-design 6.7) | B3, P6, P3, I1 | code only |
| B6 | Told-cook 8 PM question | W7; B2 extended to typed told_cook | B3, F2, F5 | code only |
| B7 | Weekly cost line | Sunday 21:30 on the fake clock → one line to Kirushanth whose figures equal the llm_calls sums | B1, F3, F5 | code only |
| I3 | Bill photo through the bot | I4, G2 (🆕 includes correct_bill_line and the Looks right, Save anyway and Show lines buttons; contract tech-design 6.7) | I1, I2, B3 | code only (set in E2) |
| K3 | Offline cache | K2 | K2 | code only |
| K4 | Audio and TTS clips | K6; `scripts/make_clips.py` on 3 fixture dishes with a mocked TTS → 3 rows in audio_clips and 3 files | K2 | code only |
| K5 | Live swaps on screen | K9 | K2, B5 | code only |
| A2 | Heartbeat and /healthz | A6 | K2 | code only |

## Wave 4: evals, dry runs, go-live

| ID | Title | Acceptance | Depends |
| --- | --- | --- | --- |
| 🆕 F6 | Items seed import (#112) | `{"items": [...]}` file in `import_catalog.py` (check and upsert); every dish main item and usual-haul item is an `items` row; a staple-only dish passes rule 2 with an empty pantry; tech-design 4.1 change | F4 |
| 🆕 A4 | Job scheduler (#113) | timed jobs in tech-design 6 run through `jobs.run` at their IST times on the fake clock, once each; missed-run grace window; single-instance lease; tech-design 6 and 2 change | F5, P3, P4, A3, I1, A1 |
| E1 | Intent eval | B9 at the locked bars | B2, B5, B8, B9, E0 |
| E2 | Bill eval (not a go-live blocker) | I5 once the set has 15 bills/orders | I3, E0 |
| D1 | Kitchen day | prd 13 pass line | K2, K3, K4, F5 |
| D2 | Bot replay | prd 13 pass line | B3, B5, B8, B9, E1 |
| D3 | Sunday cycle | prd 13 pass line | I3, P3, K2, F5, 🆕 F6, A4 |
| D4 | Fallbacks and noise | prd 13 pass line | P5, F5, 🆕 A4 |
| D5 | Cost week | prd 13 pass line | F3, B4, B7, F5 |
| D6 | Restore | prd 13 pass line | A3 |
| D7 | Told-cook | prd 13 pass line | B6, F5 |
| 🆕 D1 to D7 kit | Dry-run kit and runbook (merged in the wave 4 PR, issue PR 119) | tech-design 6.11 `check` lines and the kit commands (acceptance `test_d1` to `test_d7`); each D issue closes only when Kirushanth signs off its run (`specs/dry-runs.md`) | A4, F6 for the sitting |
| L1 | Go-live `needs-you` | D1 to D7 signed off by Kirushanth; prod bot token and the two allowed IDs in Fly secrets; after deploy, /healthz 200, the kitchen screen shows today's slot, and the 8 PM question reaches both phones | D1 to D7, 02, 🆕 F6, A4 |

## Wave 5: capture (after go-live)

| ID | Title | Acceptance | Depends | Eval |
| --- | --- | --- | --- | --- |
| C0 | Login-lifetime readout `needs-you` | 21 Dec: each account's days signed in recorded; wave 5 starts only if ≥ 2 weeks | none | none |
| C1 | Executor, allow-list, budget | C3, C5, G11 | F3, C0 | code only |
| C2 | Login detection | C2 | C1 | code only |
| C3 | Extraction, PII strip, /api/capture | C1 | C1, I1 | code + order set |
| C4 | Bake-off: computer use vs browser use | D8 | C3 | model set |
| C5 | Live capture | C4 | C4, L1 | live |

## 🆕 Wave 6: bot after go-live (proposed 18 Dec; `ready` is his)

| ID | Title | Acceptance | Depends | Eval |
| --- | --- | --- | --- | --- |
| 🆕 B16 | Guide reply and help: out-of-scope and unclear replies say what the bot can't do, show up to 4 example asks fitted to the message and offer to keep it as a note; `/help` shows the same examples (tech-design 8.10) | B14, B15; test author rewrites the B10 (third turn) and B4 (`/help`) asserts that pin the old texts (tech-design 8.10) | B2, B3, B4, B9, L1 | code only (no prompt or schema change; week-1 lines carry the help and out-of-scope cases, 8.10 Eval) |

## 🆕 Wave 7: monitoring (approved 27 Dec, decision card; labelled `ready` on it)

| ID | Title | Acceptance | Depends | Eval |
| --- | --- | --- | --- | --- |
| 🆕 M2 | Error store (#135) | M2.1 to M2.8 in the issue; tech-design 11.4; migration 009, to main alone | L1 | code only |
| 🆕 M1 | Outside heartbeat (#136) | M1.1 to M1.4 in the issue; tech-design 11.5; new public route, to main alone | M2 | code only |
| 🆕 M3 | Daily checks and weekly Health section (#137) | M3.1 to M3.6 in the issue; tech-design 11.6 (and 6.9, 7.3, 11.2). The test author also updates the asserts of earlier issues that M3 changes on purpose: B7 where it pins the whole Sunday message (its first line is still the cost line), and A5's baseline, whose plan is over 24 hours old with no heartbeat (now `kitchen_never`) | M2 | code only |
| 🆕 M4 | Bug stream (#138) | M4.1 to M4.4 in the issue; tech-design 11.7 (and 7.3, 8.1, 10, 11.6). The test author also updates the M3 asserts that M4 changes on purpose: the order of `health.CHECKS`, the `Bugs:` line, and the fake Telegram clients without `send_links` (M3, B7, D5); D5 also starts each test with an empty error buffer (`errors`), since the Sunday message now stores what waits there | M3 | code only |
| 🆕 M5 | Report a problem (#139) | M5.1 to M5.3 in the issue; tech-design 11.8 (and 8.3, 8.5, 11.7); prd 4.2 and 8.1 change. The test author also updates A1's list of event types, which M5 grows by one on purpose | M2, M4 | code only |

## Dropped for v1 (decisions.md, 9 Dec)

H2 risk-label rule, H3 merge enforcer, H4 daily digest, H5 direct-push alert, H6 rollback rehearsal: they only switch on auto-merge, which would end at go-live anyway (decisions.md, 8 Dec), and the ruleset already blocks direct pushes. H10 takes over the monthly hardening check. Dropping them changes gates.md.

## Spec fix needed

tech-design 3 says there is no preview host; F1 deploys the empty app to prod once to prove the pipeline, which is fine before go-live. 🆕

🆕 Applied in the F1 PR (#10): tech-design 3 now says so.
