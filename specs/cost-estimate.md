Public copy; the private original is in project files.

# Ladle cost estimate (v1)

Status: **Locked by Kirushanth, 8 Dec 2026** ("cost estimate is fine for now"); Gate C caps as revised 7 Dec: Sonnet 5.5 everywhere, $14 monthly cap. Prices fetched 7 Dec 2026 from platform.claude.com/docs/en/about-claude/pricing (verified). Exchange rate ₹90 per $1 [guess]. Volumes are **[guess]** until the first real week is measured. Later changes get marked 🆕 until reviewed.

## Per stage, per month

| Stage | Model | Volume per month | Tokens per call (in / out) | Cost per call | Cost per month |
| --- | --- | --- | --- | --- | --- |
| Veg-bill extraction | Sonnet 5.5 | 5 bills | 7k (incl. image ≤ 4.8k) / 2.5k | $0.039 | $0.20 |
| Quick-commerce order extraction | Sonnet 5.5 | 20 orders [guess] | 5k / 2k | $0.03 | $0.60 |
| Week plan | Sonnet 5.5 | 4 runs × 1.2 attempts expected = 5 | 10k / 4k | $0.06 | $0.30 |
| Daily check | Sonnet 5.5 | 22 runs (Mon to Fri) × 1.2 = 26 | 6k / 1.5k | $0.027 | $0.70 |
| Notes and normalization | Sonnet 5.5 | 60 calls | 2k / 0.6k | $0.01 | $0.60 |
| Bot intent | Sonnet 5.5 | 300 messages (2 people × 5 a day [guess]) | 3k / 0.6k | $0.012 | $3.60 |
| Swap by preference | Sonnet 5.5 | 50 [guess] | 4k / 0.5k | $0.013 | $0.65 |
| **Capture (computer use)** | Sonnet 5.5 | 17 runs | 25 steps, context grows to ~40k | ~$0.30 cached | $5.10 |
| Tamil TTS | Sarvam Bulbul v3 | one-off | | | about ₹16 once |
| Telegram Bot API | | | | free [unverified] | $0 |
| Hosting | Fly.io | 1 machine + 1 GB volume | | | $2.34 [unverified] |
| Backup bucket | Tigris (🆕 approved and created 10 Dec) | 🆕 about 0.6 GB [guess] | | | 🆕 about $0, inside the 5 GB free tier (tech-design 14; free tier under Fly billing **unverified**) |

Output now includes an allowance for thinking tokens [guess]: Sonnet 5.5 thinks before answering and thinking is billed as output at $10 per million (claude-api reference; to measure in the spike). Attempts are expected values, not the maximum. Worst case per call (output at max_tokens, tech-design 7) is what `llm.py` checks against the caps.

**Capture** is unchanged: without prompt caching about $1.60 a run ($27 a month); with it about $0.30 a run. Prompt caching on capture stays required.

**Why Sonnet everywhere costs what it does:** Sonnet is 20× Haiku per token. The steps that were Haiku came to about $0.25 a month; on Sonnet, with thinking, they are about $5.85. Bot messages are the biggest line after capture, and their volume and thinking length are the least known numbers here.

## Monthly total

| | USD | INR [guess rate] |
| --- | --- | --- |
| Models without capture | $6.65 | ₹600 |
| Capture (cached) | $5.10 | ₹460 |
| **Model spend (what the cap covers)** | **$11.75** | **₹1,060** |
| TTS | ~$0 after setup | ~₹0 |
| Hosting and backup | $2.40 | ₹215 |
| **Total** | **about $14.15** | **about ₹1,275** |

The brief's ₹1,000 target was for models and TTS: about ₹1,060, now just over it once thinking is counted. The $14 cap leaves about 19% headroom. With hosting the total is about ₹1,275.

## One-time costs

| Item | Estimate |
| --- | --- |
| Eval runs during build (intake 15 × 5, planner 15 × 5, intent 30 × 5, notes 20 × 5, swap preference 10 × 5, on Sonnet with thinking) | about $8 |
| Capture development runs (about 20 test runs) | about $6 |
| Capture bake-off: computer use vs browser use, 4 accounts × 3 runs × 2 tools | about $8 |
| TTS voice tests | about ₹16 |
| Build-agent issue tests (about 15 issues touching a model, up to $1 each) | up to $15 |
| **Total** | **about $37 (₹3,300)**; test workspace limit $15 is too low, recommend $40 at Gate D |

## Caps

| Cap | Value | Enforced by |
| --- | --- | --- |
| Monthly, all prod model spend (app + capture) | $14 (Locked 7 Dec; was $10) | `llm.py` refuses calls past it, capture asks it before each step; Console limits as the backstop: app workspace $12, capture workspace $6, so `llm.py` binds first and the cut order runs. A spend-limit error from the API is treated as the cap |
| Per run: week plan | $0.20 (3 attempts at $0.06 worst case) | `llm.py` |
| Per run: daily check | $0.10 (3 at $0.032) | `llm.py` |
| Per run: one intake (bill or order) | $0.15 | `llm.py` |
| Per bot message (intent + preference + one clarify) | $0.05 | `llm.py` (same figure in tech-design 7) |
| Bot loop guard | 50 model calls an hour from the bot | `bot/intent.py`; slash commands keep working |
| Per run: one capture account (25 steps) | $0.60 | server budget endpoint; outcome = budget_hit |
| Per issue test spend (build agents) | $1 | `llm.py` per-run cap tagged with the issue ID; test workspace Console limit $15 total |

## Tracking cost (Kirushanth, 7 Dec: "keep a track on the cost")

1. **Every call is logged** in `llm_calls`: purpose, model, tokens in and out, cache reads and writes, cost, run ID, and for the bot the message it served. Failed calls are logged at worst case.
2. **Ask any time:** "what has Ladle cost?" or /admin → month to date against the $14 cap, today, and a split by purpose (bot, planner, intake, capture), plus cost per bot message.
3. **Weekly line, Sunday 9:30 PM, to Kirushanth only** [choice]: "Ladle this week: $2.40 (bot $0.70, planner $0.45, intake $0.15, capture $1.10). Month: $6.10 of $14." This is a cost report, not a job-run message, so it doesn't break the "only fallbacks" rule. Say if you'd rather only ask.
4. **Alerts** at 50% and 80% of the month cap, and when any single purpose runs at more than 2× its line in this table prorated to the day of the month (from day 7, so one early burst doesn't fire it).
5. **Build spend too** (Kirushanth, 7 Dec: revisit cost if dev spend is needed as well): test-workspace spend is logged the same way, tagged by issue, and the weekly line shows it separately. Revisit this table before Gate D.
6. **Revisit: TypeSafe AI's Jev** (Kirushanth, 7 Dec). Jev answers typed questions (yes/no, pick one from a list, a score) with a probability, not free text. Claimed $0.042 per million input tokens, output free, 70 to 500 ms; early-access API (search results only, vendor claims, typesafe.ai blocked from this session, unverified). It fits the pick-from-a-list steps: bot action choice, swap by preference, item normalization, note type, and the planner's pick per slot. It can't do bill extraction, capture or the planner's reasons. If it held up, those steps would drop from about $6.65 to well under $0.50 a month. Plan: after the intent and planner eval sets exist, run them once on Jev beside Sonnet; switch a step only if it meets the same bar. It would be a new service and key (your approval).
7. **Re-measure** after the first real week (by 13 Dec) and after the first capture run (27 Dec): compare `llm_calls` against this table and update it before the next Gate.

## Cut order when the cap binds

1. Capture stops first (the household can still send bills by photo).
2. Daily check falls back to code only (rules without the model). The bot says so (it's a fallback).
3. Week plan falls back to code only.
4. Bot falls back to slash commands and buttons (/today, /week, /list, /spend, /swap).
5. Intake is the last to stop. Bills queue and are extracted next month.
