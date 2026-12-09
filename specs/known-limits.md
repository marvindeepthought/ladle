# Known limits

Status: Locked 8 Dec 2026. Each entry is added in the PR that creates it. Format: limit, why accepted, revisit when.

| Limit | Why accepted | Revisit when |
| --- | --- | --- |
| Telegram keeps undelivered updates at most 24 hours [unverified]; a longer outage loses messages | Two users, uptime alert on /healthz | An outage over a day happens |
| Household chats sit on Telegram's servers, not end-to-end encrypted [unverified] | Nothing secret is sent through the bot | Any sensitive data needs to go through it |
| Kitchen events made offline are lost on a reload | Heartbeat and taps only | Screen-used measure looks wrong |
| plan_now and a saved bill can't be undone except by new changes | Nothing is deleted; swaps and corrections fix it | A mistake needs a real undo |
| Voice notes not understood | Text first for v1 | A household member prefers voice |
| One machine, one SQLite file; a host failure means restoring last night's backup | Cost and simplicity | Data loss of a day hurts |
| Merge rules rely on the `protect-main` ruleset (PR, 1 approval, no bypass), set 8 Dec | Every merge is Kirushanth's | Ruleset changed or lapses (H10 checks monthly) |
| Acceptance guard not built yet; until H1, protection is the reviewer's trailer check plus his merge | Guard is the first harness issue | H1 merged |
| The `Ladle-Role` trailer can be copied: the guard stops mistakes, not a determined cheater | Reviewer and his merge cover the rest | Never, by design |
| Household activity is tracked only as bot_message per person per day (prd 8.1) | Two users | v2 needs engagement data |
| 🆕 The test Anthropic key is an environment variable (`LADLE_TEST_ANTHROPIC_KEY`) in the cloud environment, readable by any session there; network secrets do not cover api.anthropic.com (verified, code.claude.com cloud-environments, 8 Dec) | $40 monthly limit on the separate test workspace caps the damage; prod key lives only in Fly secrets | Network secrets support api.anthropic.com, or the key leaks |
| 🆕 The repo is public: code, issues, PRs and CI logs are readable by anyone, and anything committed is effectively permanent (forks, scrapers) | Free CI; Kirushanth's choice, 8 Dec | Any household data slips into the repo, or he wants it private |
| 🆕 Strangers can read the code and may try to steer agents through GitHub text | Collaborators-only interactions; agents ignore text not from Kirushanth or the Claude GitHub App | The interaction limit lapses or an agent acts on outside text |
| 🆕 Agents act on GitHub as Kirushanth's account, so labels, PRs and pushes by an agent look like his and the ruleset can't stop an agent merging | A second identity needs a second Claude account; two users, learning build (decision card, 9 Dec) | An agent takes an action only he should, or more people join |
| 🆕 The H8 secret scan only knows four patterns (Anthropic key, Telegram bot token, private key block, Fly.io token) and reads added diff lines, not commit messages, PR text or CI logs; a split or encoded secret gets past it | GitHub secret scanning and push protection are the first layer; H8 is the backstop for these four | A new kind of secret enters the project (add its pattern), or a leak gets past both |
| 🆕 A secret caught by H8 has already been pushed to a public repo; the scan stops the merge, not the exposure | Push protection blocks most before the push | Any H8 failure on a real value: rotate the key first |
| 🆕 The personal-data check (H9) is pattern-based: it catches images, binaries, 9+ digit runs, phone numbers, emails and stray `evals/` files, but not names, addresses, bill text or spend figures written as prose, nor numbers grouped with dots, commas or underscores, in two groups, or in groups of fewer than 4 digits each (ISO datetimes, UUIDs and 32+ char hex hashes are deliberately not counted as numbers); three or more space-separated 4-digit values are flagged as a long number; it also checks only what a PR adds, not commit messages or PR text | Reviewer and his merge catch the rest; agents are told never to write household data | A leak gets past it, or household text needs a real filter |
| 🆕 Exemption is by `acceptance/fixtures/SYNTHETIC` (entries outside `acceptance/fixtures/` are ignored; `evals/` is never exempt), which is under `acceptance/` and so protected only by the acceptance guard (H1) and the reviewer | Same protection as the tests themselves | Never, by design |
