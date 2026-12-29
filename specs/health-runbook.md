# Health runbook 🆕

🆕 New with M3 (tech-design 11.6). One line per finding of the daily checks and per new alert: what it means, and the first thing to do. The Sunday 21:30 message lists findings under "Needs action" or "Recovered"; send `/admin` at any time for the open alerts. Thresholds are first guesses, reviewed 10 Jan 2027.

"Ask Claude" means: open a thread in the project and paste the line from the message. It holds no household data.

## Findings in the Sunday message

| Code | What it means | First thing to do |
| --- | --- | --- |
| `job_down` | A timed job failed, was missed or was cut off the last time it was due | For the week plan, send "plan now" to the bot. For any other job, ask Claude to read its `job_slots` row and the stored error |
| `job_recovered` | A timed job failed this week, then worked again | Nothing to do. If the same job shows up two weeks in a row, ask Claude to find the cause |
| `app_down` | The app wasn't running for some quarter hours, so no alert check ran | Nothing to do after a deploy. Otherwise look at Fly's machine events for that time |
| `question_down` | The last 8 PM question was never sent | Send `/admin` to the bot. No answer means the bot is down, so ask Claude to check it |
| `question_recovered` | An earlier 8 PM question was missed and later ones went out | Nothing to do unless it repeats |
| `sunday_down` | The last Sunday message was never sent, by Monday 22:00 either | Send `/admin` to the bot. No answer means the bot is down, so ask Claude to check it |
| `sunday_recovered` | An earlier Sunday message was never sent, and this one was | Nothing to do now. Ask Claude about it if it repeats |
| `kitchen_never` | A plan exists for over 24 hours and no kitchen screen has ever connected | Open the pairing link once on the kitchen phone |
| `kitchen_silent` | The kitchen screen sent nothing from 8 AM to 9 PM on the last cook day | Look at the phone: is it charged, on Wi-Fi and showing the page? |
| `kitchen_patchy` | The kitchen screen was on for under 80% of 8 AM to 9 PM on some days | Keep the phone plugged in, with the page open and the screen lock off |
| `answers_none` | The last three 8 PM questions got no answer | Answer tonight's question, or tell Claude to drop the question if it isn't useful |
| `answers_some` | Some 8 PM questions got no answer this week | Tap Yes or No tonight. A missed day can still be typed to the bot |
| `bot_idle` | No message or tap reached the bot for a week or more | Send `/today` to the bot, or decide whether Ladle is still wanted |
| `bill_none` | Two or more Sundays in a row have no bill, so plans assume the usual shop | Send the bot a photo of the next bill |
| `bill_missed` | The last Sunday has no bill, so this week's plan assumes the usual shop | Send a photo of the bill if you still have it, else of the next one |
| `model_down` | The last two runs that used the model both failed | Check the Claude Console: credit left, the key, and the status page. Slash commands work without the model |
| `model_recovered` | Some runs failed at the model and later ones worked | Nothing to do. It was most likely a short outage |
| `spend_high` | Model spend is heading for over 80% of the monthly cap | Read the cost line above it for the biggest group, then ask Claude why it grew |
| `bill_stuck` | A bill photo was stored but never read to the end | Send the photo again. If it sticks twice, ask Claude to look at it |
| `proposal_stuck` | A question with Confirm and Cancel ran out and was never closed | Ask Claude to check the loop that closes them. Nothing was changed in the plan |
| `backup_old` | The last good nightly backup is over 26 hours old | Ask Claude to read the backup job's stored error. Don't delete the volume until it works |
| `backup_small` | A backup, the newest one or one of this week, is under half the size of the one before | Ask Claude to compare the two before the older one is deleted after 30 days |
| `memory_low` | Free memory fell under 15 MB at some check | Nothing to do on its own. With `crashed` in the same week, ask Claude about memory |
| `crashed` | The app was killed and started again at least once in 7 days | Ask Claude to compare the crash times with the jobs and errors of that minute |
| `disk_full` | The volume that holds the database is over 70% full | Ask Claude what can be deleted. A bigger volume costs money, so that is your decision |
| `media_missing` | A dish planned this week has a photo or sound file on record that isn't on the disk | Ask Claude to put the file back from a backup. The screen shows the dish without it |
| `setting_on` | A setting meant for dry runs is on in the live app | Ask Claude for the command that removes it, then run it. Dates or backups may be wrong until then |
| `machine_size` | The Fly machine isn't the 256 MB size that fits the hosting budget | Set it back to 256 MB with `fly scale memory 256 -a ladle-kitchen`, or decide to pay for more |
| `clock_off` | The kitchen phone's clock is over 10 minutes wrong, so it can show the wrong meal | Turn on automatic date and time in the phone's settings |
| `error_new` | An error that is new since the last Sunday message, and has no issue yet, is still happening | Tap its Draft issue button under the message (or an earlier Sunday's), read the page that opens and submit it; with no button, ask Claude to file it. Then mark it `ready` if you want it fixed |
| `error_stopped` | An error that was new since the last Sunday message hasn't come back for a day | Nothing to do unless it returns |
| `regression` | Errors went up by 3 or more, and at least doubled, in the 24 hours after a deploy, and they still happen | Ask Claude to find what that release changed. If the bot or the screen is hard to use, ask for the command that goes back to the release before |
| `regression_over` | The same, but the errors have stopped for a day | Nothing to do unless it returns |
| `bug_returned` | An error happened again after its issue was closed | If the fix isn't deployed yet, deploy it. Otherwise reopen the issue. Close an issue as "not planned" to accept the bug and stop this line |
| `main_red` | The newest finished run of a workflow on main failed | Ask Claude to read the run on GitHub. Don't deploy from main until it is green |
| `main_rerun` | A run on main failed, then passed when it was run again with no change | Ask Claude which test is flaky if it shows up two weeks in a row |
| `bug_old` | One or more issues labelled `bug` are open for over 30 days | Decide for the oldest one: mark it `ready`, close it as "not planned", or leave it for a date you name |
| `hardening_old` | The monthly check of the repository's settings hasn't run for over 35 days; GitHub switches scheduled workflows off after 60 quiet days | On GitHub, open Actions, then hardening, and tap Enable workflow and Run workflow |
| `github_unread` | The daily read of GitHub failed, so this message knows nothing about runs and open bugs | Nothing to do. If it says so three weeks in a row, ask Claude to look; the day's stored row says why (`github_error`). Sharing Fly's address can use up GitHub's free limit (`http_403` or `http_429`) |
| `date_due` | A date someone must act on is near or just past | Read its line under "Dates" below |
| `day_missing` | On some day the daily checks didn't run or couldn't be stored | Nothing to do if the app was off that day. Otherwise ask Claude to look |
| `alert_open` | An alert you already got is still open | Send `/admin` to read it, then do what its message says |
| `check_failed` | One of the checks stopped with an error, so its subject wasn't checked | Ask Claude to fix the check. The name and the error type are in the line. 🆕 `daily_run` with `crashed`: the app crashed twice since 03:30, so that day's checks were skipped; ask Claude to find the crash |

If the message ends with "Health: not checked, the checks failed", the cost line is right and the checks could not run at all, 🆕 or were skipped because the app crashed twice since Sunday 21:30. Send `/admin`, then ask Claude to read the stored error.

## New instant alerts (admin only)

| Alert | What it means | First thing to do |
| --- | --- | --- |
| `kitchen_never` | Same as above, sent once when the first plan turns 24 hours old | Open the pairing link once on the kitchen phone |
| `kitchen_failing` | The kitchen page's requests ended in 3 or more errors in 15 minutes | Look at the kitchen screen. It keeps showing the saved week, so ask Claude for the cause before reloading it |
| `bot_failing` | 3 or more messages, taps, bill photos or Plan now runs ended in an error in an hour | Send `/today` to the bot. If it fails too, ask Claude to read the stored errors |
| `no_backup` | No nightly backup ended well for 48 hours | Ask Claude to read the backup job's stored error. Don't deploy until a backup works |

Each clears by itself, with one "Cleared" message, when its cause is gone.

## Dates

A date is listed from 14 days before to 14 days after. The list is `DATES` in `app/health.py`; change it there when a date moves.

| Name | Date | What to do |
| --- | --- | --- |
| `github_comment_limit` | 2027-06-08 [assumed: 6 months after it was set] | Renew the collaborators-only limit in the repository settings, under Moderation options, or strangers can comment on issues |
| `sonnet_5_5_retirement` | 2027-09-28, the earliest it can be retired | Read the model page for the real date, then decide on the next model (your call) |
| `anthropic_credits` | 2027-12-01 [assumed] | Check in the Claude Console when the prepaid credit runs out |
