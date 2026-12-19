# Dry runs D1 to D7: runbook

🆕 Status: draft for Kirushanth's review (wave 4, issues #46 to #52). Contract for the kit: tech-design 6.11. Pass lines: prd 13. Nothing goes live until he signs off every run (decisions.md, 7 Dec).

One sitting, about 90 minutes [guess], two phones (his and a second Telegram account on the test bot) and the real kitchen device. The fake clock walks two weeks in order, so the runs are interleaved, not done one after the other. Every pass line has two halves: **`check`** (the kit reads the database and prints PASS or FAIL) and **you see** (only a person can judge it). A run passes when both halves pass; a failure is fixed and the run repeated from a fresh database.

## Before the sitting

**Needs (his, not the agents'):**

- Venue: the prod Fly app `ladle-kitchen` before go-live (his decision card, 12 Dec, decisions.md; prod holds no household data yet).
- The build with this kit deployed (`fly deploy` from main after wave 4 merges).
- The deployed build has A4 (#113, scheduler) and F6 (#112, items seed): the scheduler runs the timed jobs as the fake clock passes them, and D3 needs the `items` rows (without them rule 2 fails every dish).
- A dry-run spend cap of $3 for the test key across the sitting (his "okay", 12 Dec, decisions.md), separate from the $2 wave 4 smoke-run cap. `D status` prints `model spend <usd> USD`: every call logged in this database, the preload left out (a refused call costs 0; a call that failed after it was sent counts at its estimate). The cap is per sitting, not per database: before throwing a database away (a run repeated from a fresh one), write its `model spend` down and add it to every later reading. Read it at the start of each part and stop the sitting at $3. (`/spend` is grocery spend; `/admin` and the cost line include the preload, so neither reads the cap.)
- Private files on his laptop: the seed files (`ladle/drafts/seed/catalog.json`, `usual_haul.json`, `items.json`, or his edited copies), one old veg-bill photo on his phone (any past bill from the private eval folder), his list of recorded phrasings (`ladle/evals/intent-phrasings.md`). None of them goes into the repo.

**Secrets for the sitting** (test values only; prd 13: never the household chats or the prod key):

```sh
A=ladle-kitchen
fly secrets list -a $A                                   # names only
read -rs K && printf 'ANTHROPIC_API_KEY=%s\n' "$K" | fly secrets import --stage -a $A; unset K   # TEST key
read -rs TG && printf 'TELEGRAM_BOT_TOKEN=%s\n' "$TG" | fly secrets import --stage -a $A; unset TG  # TEST bot
read -rs BU && printf "BOT_USERS='%s'\n" "$BU" | fly secrets import --stage -a $A; unset BU   # the two test-bot users, one line of JSON
fly secrets set --stage -a $A LADLE_DRY_RUN=1 LADLE_BACKUP_DIR=/data/dryrun-backups
fly secrets deploy -a $A                                 # restarts with the staged secrets
```

`LADLE_BACKUP_DIR` keeps every backup made during the sitting on the volume. Without it the 03:00 backup at a fake date would go to the real bucket under a future date, and at go-live `LADLE_RESTORE=latest` would pick it.

`BOT_USERS` for the test bot: the same shape as prod (`ladle/drafts/prod-accounts.md` step 3), with the IDs read from the **test** bot's `getUpdates` after both accounts sent it `/start`. Both users `told_cook: true`.

**A shell helper** (every kit command runs on the machine; output is counts and codes only):

```sh
D() { fly ssh console -a ladle-kitchen -C "python -m app.dryrun $*"; }
D status        # dry run: on; all four secret names "set"; real and fake time
```

If `status` shows a secret as not set although `fly secrets list` names it, `fly ssh console` isn't passing the app's environment [unverified]; then stop and ask the coordinator for a fix before going on. Don't paste the machine's environment onto a command line: that puts the secrets in the process list and the shell history.

**Load the data** (fresh volume or freshly emptied database):

```sh
fly ssh console -a $A -C "mkdir -p /data/dryrun-seed /data/dryrun-backups"   # 🆕 backups fail with BackupConfigError until the folder exists
fly ssh sftp shell -a $A        # then: put catalog.json /data/dryrun-seed/catalog.json, same for usual_haul.json and items.json
D seed /data/dryrun-seed/catalog.json /data/dryrun-seed/usual_haul.json /data/dryrun-seed/items.json
D clips         # a silent clip per dish, so D1 can play audio from the cache
```

**Pair the kitchen device:** open `https://ladle-kitchen.fly.dev/k/<KITCHEN_SECRET>` once on it. The header shows a red **DRY RUN** label once the clock is set; if a screen ever shows it after go-live, the switch was left on.

**Pick the fake dates.** The clock only moves forward, so pick `SUN0` = the first Sunday at least 2 days after the sitting, and `SUN1` = `SUN0` + 7. Below, `MON1` is `SUN0` + 1, `TUE1` `SUN0` + 2, and so on to `SAT1`; 🆕 `MON2` is `SUN1` + 1. After every clock step, reload the kitchen screen while it is online (the offset is read at page load), and allow up to 5 minutes for the loops beside the poller (8 PM question, fallback notices, cost line) to notice the new time. With A4, a jump runs each job's latest due slot once if the new time is inside its catch-up window and skips the slots jumped over (A4 thread, 11 Dec), so the steps land a few minutes before each job time and wait. A forced `D job ...` is an extra run beside the scheduler's, never a replacement: keep it at least a few minutes away from a scheduled slot, and never inside a slot's catch-up window before the scheduler has run it.

**Alerts after a jump.** A jump into the day makes the 15-minute `alerts` job run at once, and the screen's last heartbeat is then hours old in fake time, so phone 1 (admin) may get a "kitchen offline" alert, cleared once the reloaded screen heartbeats again. That is expected. Below, "no message" means no fallback notice; alerts are not counted.

## The sitting

### 1. D3 Sunday cycle (fake Sunday `SUN0`)

| Step | Do | You see |
| --- | --- | --- |
| 1 | `D clock set SUN0T17:00:00+05:30` | |
| 2 | Send the old veg-bill photo to the test bot from phone 1 | the bill reply: store, date, total, line count; tap Show lines |
| 3 | Compare every line with the paper bill; tap Looks right | **you see:** each line's item, quantity and price match the paper bill |
| 4 | `D clock set SUN0T20:58:00+05:30`, then wait 3 minutes | no `no_bill` notice (there is a bill); 🆕 a notice that code planned some slots or dropped perishable use can still come, when more perishables expire than there are slots (prd 5.3 step 5) |
| 5 | `D check D3 --since SUN0T17:00:00+05:30` | **check:** bill applied with total_ok, week_plan run at or after 21:00 with a plan, no hard-rule break outside relaxed slots (sambar gap is rule 3; 🆕 an unused perishable is excused when the plan logged `drop_rule_4` by its expiry), Monday lunch planned |

### 2. D1 Kitchen day, part 1 (`MON1`)

| Step | Do | You see |
| --- | --- | --- |
| 1 | `D clock set MON1T10:00:00+05:30`; reload the screen | Monday lunch, Tamil name, photo or large name, play button, DRY RUN label |
| 2 | `D clock set MON1T14:59:00+05:30`; reload | **you see:** still lunch at 14:59 |
| 3 | Wait 60 seconds without touching it (the page redraws every 30 s) | **you see:** dinner from 15:00 |
| 4 | Pull the network (Wi-Fi and data off); reload; tap play. 🆕 Then turn the network back on and tap play once more **before any reload**: the screen keeps its events in memory, and the next event sends the queued offline heartbeat (a reload drops it, and D1's check then fails `heartbeats offline`) | **you see:** dinner still shown, grey offline dot, audio plays from the cache, never a blank screen |
| 5 | Network back on; wait for the dot to clear | |

### 3. D2 Bot replay (`MON1` afternoon)

| Step | Do | You see |
| --- | --- | --- |
| 1 | `D clock set MON1T15:30:00+05:30` | |
| 2 | From phone 1, type 10 to 12 of the recorded phrasings, covering: swap a meal, skip a meal, unskip it, add a note, cancel it, a read (/today, /week, /spend), plan now, and one unclear ask | **you see:** every write comes back as a proposal with Confirm and Cancel; the proposal says exactly what will change; reads answer at once with no proposal; the unclear one gets one short question |
| 3 | Confirm about half the proposals, cancel one, let one expire (`D clock step 31m`) | **you see:** phone 2 gets one mirror line per Confirm |
| 4 | Both phones ask to swap Tuesday lunch; both get proposals; tap Confirm on both at the same moment | **you see:** one swap done, the other says the meal changed meanwhile (stale); the kitchen screen shows one new dish after its next poll |
| 5 | `D check D2 --since MON1T15:30:00+05:30` | **check:** no change without Confirm, at least one stale, no double change, every Confirm mirrored |

### 4. D7 Told-the-cook (`MON1` evening to `WED1` morning)

| Step | Do | You see |
| --- | --- | --- |
| 1 | `D clock set MON1T19:58:00+05:30`, wait up to 7 minutes | **you see:** both phones get the 8 PM question with Yes and No |
| 2 | Phone 1 taps Yes | **you see:** phone 2's copy is edited to show phone 1's answer |
| 3 | `D clock set TUE1T09:30:00+05:30`; phone 2 types that the cook was not told yesterday; Confirm | **you see:** the change is confirmed and mirrored |
| 4 | `D clock set TUE1T19:58:00+05:30`, wait for the question on both phones; answer neither | |
| 5 | `D clock set WED1T07:30:00+05:30`; `D check D7 --since MON1T19:00:00+05:30` | **check:** question reached both, first answer by button, typed change kept in `days.told_cook`, the unanswered Tuesday counted as not followed |

### 5. D4 Fallbacks and D5 Cost week (`WED1` to `SUN1`)

D4 forces each fallback once; D5 lowers the headroom under the month cap so the cap binds late in the week. Keep the bot in use between steps (a few messages a day from either phone) so D5 has a week of calls.

| Step | Do | You see |
| --- | --- | --- |
| 1 | `D clock set WED1T20:10:00+05:30` and wait 5 minutes: the scheduler runs the 20:00 daily check on the jump | a notice only if that run has a fallback cause |
| 2 | `D clock set WED1T20:15:00+05:30`. From phone 1 add a note that takes out the main item of a dish planned for Thursday (`no <item> this week`) and Confirm; then `D clock set WED1T20:20:00+05:30`; `D job daily_check --force model_error` | **you see:** within 5 minutes one two-line notice on both phones: the model failed, code planned alone |
| 3 | `D clock set WED1T20:30:00+05:30`. Add a second such note for another Thursday dish and Confirm; then `D clock set WED1T20:40:00+05:30`; `D job daily_check --force model_error` | **you see:** no message (same causes as the run before: decided quiet) |
| 4 | `D clock set FRI1T12:00:00+05:30`. Add a note that takes out the main item of a dish planned for Saturday and Confirm (so tonight's check needs the model). Then read `month spend` from `D status` (the month total the cap sees) and `D preload-spend <14 minus that total minus 0.05>` | |
| 5 | Send bot messages until one is refused | **you see:** the bot says it can't read messages now and offers the slash commands (cut order step 4); slash commands still work |
| 6 | `D clock set FRI1T22:25:00+05:30`: the scheduler runs the 20:00 daily check on the jump (its window runs to 23:00), now inside the quiet hours; no `D job` here | **you see:** nothing tonight |
| 7 | `D clock set SAT1T07:10:00+05:30` | **you see:** one notice on both phones: the model budget ran out, code planned alone (held through the quiet hours) |
| 8 | Do not send a bill this week. `D clock set SUN1T09:00:00+05:30`; reload the screen | **you see (D1, part 2):** the Sunday message, no blank screen |
| 9 | `D clock set SUN1T20:58:00+05:30`; wait for 21:00 | **you see:** one notice naming both causes: no bill by 9 PM (planned from the pantry and the usual haul) and the model budget ran out (the preloaded month is still capped), code planned alone (sent even in quiet hours later, as it is a week plan) |
| 10 | Wait for 21:30 (the weekly cost line checks every 5 minutes) | **you see:** the cost line on phone 1 (admin) only; its figures add up |
| 11 | `D check D4 --since WED1T19:00:00+05:30` | **check:** no_bill, model_error, cap and a relaxed or code-filled run each seen; one notice row per fallback run; both users got each sent notice; none in quiet hours except week_plan; repeats quiet |
| 12 | `D check D5 --since MON1T08:00:00+05:30` | **check:** every run's spend is the sum of its calls; every ok call has a cost; a cap refusal and no ok call after it this month; a job cut to code by the cap; the weekly line adds up |

The notes in steps 2 to 4 give the daily check a slot that breaks a rule, so it calls the model (and fails, or is refused by the cap); without one it ends `ok` without a model call. A forced run code-fills that slot, so it also gives `filled_by_code` or `relaxation`. Whether two forced runs list exactly the same causes depends on the seeded week [guess]: if step 3 sends a notice, the D4 check's repeat line says so, and the step is repeated once with the same kind of note.

### 6. D1 Kitchen day check and D6 Restore (`SUN1` night)

| Step | Do | You see |
| --- | --- | --- |
| 1 | `D check D1 --since MON1T08:00:00+05:30` | **check:** lunch and dinner shown on one date, a cached render, an offline heartbeat, an audio play, no client error |
| 2 | 🆕 `D clock set MON2T00:30:00+05:30` first: a backup is made once per IST date, so on `SUN1` the 03:00 backup already holds the key and a second run keeps the old copy (restore-check then reads the week before the plan). Then `fly ssh console -a ladle-kitchen -C "python -m app.backup backup"` (goes to `/data/dryrun-backups`) | the key `ladle-<fake date>.tar.gz` |
| 3 | `D fingerprint`, then `D restore-check` | **check:** the restored copy's fingerprint equals the live one (`same week plan`) |
| 4 | `D check D6 --since SUN1T21:00:00+05:30` | same as step 3, as a PASS line |
| 5 | Start a second copy of the app from the backup on a fresh, empty path, the way a fresh volume starts (A4's "app starts"), with the bot secrets removed so it can't poll the test bot: the command below | **check:** `/healthz` answers `ok` (a 503 `kitchen offline` also shows the restored database was read; `unavailable` means it wasn't), and the fresh copy's fingerprint equals step 3's live one |

```sh
fly ssh console -a ladle-kitchen     # then, inside the machine:
rm -rf /tmp/fresh && mkdir /tmp/fresh && cp /data/dryrun.json /tmp/fresh/
env -u TELEGRAM_BOT_TOKEN -u BOT_USERS -u ANTHROPIC_API_KEY LADLE_DB_PATH=/tmp/fresh/ladle.db LADLE_RESTORE=latest timeout 25 uvicorn app.main:app --port 8081 &
sleep 15
python -c 'import urllib.request as u; print(u.urlopen("http://127.0.0.1:8081/healthz").read())'
LADLE_DB_PATH=/tmp/fresh/ladle.db python -m app.dryrun fingerprint
wait; rm -rf /tmp/fresh; exit
```

[unverified: not run on Fly; the 256 MB machine holding two copies for 25 seconds is the risk. If the live app is killed for memory, Fly restarts it and the step is run again after `fly scale memory 512 -a ladle-kitchen` for the sitting.] The second copy runs its own scheduler on `/tmp/fresh` (the copy takes the lease of its own database): a job due at the fake time, such as `alerts`, may run there for those 25 seconds. That is expected and touches only the copy, except that a `backup` run would add a key under `/data/dryrun-backups`, which L1 wipes. The copy has no bot secrets (it must not poll the test bot) and no model key, and `/healthz` is called without the Fly probe header so it reads the restored database. `dryrun.json` is copied so the fresh copy reads the same fake date (the fingerprint covers meals from yesterday on). Steps 3 to 5 restore through the same code a new volume's startup runs (tech-design 11.1), from the backups on this volume. A restore onto a brand-new Fly volume needs the bucket as its store (a new volume can't reach `/data/dryrun-backups`); it is rehearsed once after go-live, not in the sitting (his decision card, 12 Dec, decisions.md), because in the sitting it would put a fake-dated backup in the real bucket.

## Sign-off

Each run is signed off by Kirushanth when its `check` passed and every "you see" line held. Record the result on the run's issue (#46 to #52): the `check` lines (counts only) and "you see: all held", or what failed. A run that failed is fixed in a PR and repeated, from a fresh database if the clock has to go back.

## After the sitting (part of L1, his steps)

The dry-run data must not survive into prod:

```sh
A=ladle-kitchen
fly secrets unset --stage -a $A LADLE_DRY_RUN LADLE_BACKUP_DIR
# prod key, prod bot token and prod BOT_USERS: ladle/drafts/prod-accounts.md steps 1 and 3
fly ssh console -a $A -C "sh -c 'rm -rf /data/ladle.db /data/ladle.db-wal /data/ladle.db-shm /data/dryrun.json /data/dryrun-seed /data/dryrun-backups /data/media'"
fly secrets deploy -a $A
fly secrets list -a $A          # no LADLE_DRY_RUN, no LADLE_BACKUP_DIR
```

Then import the real catalog and pair the kitchen device again (L1). A screen that still shows DRY RUN means the switch is on.
