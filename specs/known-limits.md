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
| Merge rules rely on the `protect-main` ruleset (PR, 🆕 0 approvals and required check `checks` since 9 Dec, no bypass), set 8 Dec | Every merge is Kirushanth's | Ruleset changed or lapses (H10 checks monthly) |
| Acceptance guard not built yet; until H1, protection is the reviewer's trailer check plus his merge | Guard is the first harness issue | H1 merged |
| The `Ladle-Role` trailer can be copied: the guard stops mistakes, not a determined cheater | Reviewer and his merge cover the rest | Never, by design |
| Household activity is tracked only as bot_message per person per day (prd 8.1) | Two users | v2 needs engagement data |
| 🆕 The test Anthropic key is an environment variable (`LADLE_TEST_ANTHROPIC_KEY`) in the cloud environment, readable by any session there; network secrets do not cover api.anthropic.com (verified, code.claude.com cloud-environments, 8 Dec) | $40 monthly limit on the separate test workspace caps the damage; prod key lives only in Fly secrets | Network secrets support api.anthropic.com, or the key leaks |
| 🆕 The repo is public: code, issues, PRs and CI logs are readable by anyone, and anything committed is effectively permanent (forks, scrapers) | Free CI; Kirushanth's choice, 8 Dec | Any household data slips into the repo, or he wants it private |
| 🆕 Strangers can read the code and may try to steer agents through GitHub text | Collaborators-only interactions; agents ignore text not from Kirushanth or the Claude GitHub App | The interaction limit lapses or an agent acts on outside text |
| 🆕 Agents act on GitHub as Kirushanth's account, so labels, PRs and pushes by an agent look like his and the ruleset can't stop an agent merging | A second identity needs a second Claude account; two users, learning build (decision card, 9 Dec) | An agent takes an action only he should, or more people join |
| 🆕 The H8 secret scan only knows four patterns (Anthropic key, Telegram bot token, private key block, Fly.io token) and reads added diff lines, not commit messages, PR text or CI logs; a split or encoded secret gets past it | GitHub secret scanning and push protection are the first layer; H8 is the backstop for these four | A new kind of secret enters the project (add its pattern), or a leak gets past both |
| 🆕 A secret caught by H8 has already been pushed to a public repo; the scan stops the merge, not the exposure | Push protection blocks most before the push | Any H8 failure on a real value: rotate the key first |
| 🆕 The H10 hardening workflow uses the default `GITHUB_TOKEN`, which is not an admin token: push protection (and, guessed, the interaction limit) read as `unchecked`, so it opens an issue most months asking for a check by hand. While that issue stays open, a later run adds no new issue (the Actions run still goes red on a failure). The check can't see the ruleset's bypass list. The issue is public, so it shows which protection is down | No extra secret stored in GitHub; a monthly reminder is still a check; close the issue after each hand check | The monthly issue becomes noise, a failure hides behind an open issue, or he approves a read-only admin token for it |
| 🆕 The no-network plugin (H7) guards only the pytest process: a subprocess it starts (curl, a browser, a child Python without the plugin) is not blocked | Every model, Telegram and TTS call goes through Python clients in-process; CI has no keys to leak | A test starts a subprocess that could reach the network (Kitchen E2E, K2) |
| 🆕 The no-network plugin has no opt-out: audit hooks cannot be removed, so no test can use a real host | CI must never use the network (tech-design 12) | A legitimate need for a real host in tests appears |
| 🆕 The no-network plugin allows every loopback address, so a proxy or resolver listening on loopback (Claude cloud sessions run their egress proxy on 127.0.0.1) is a way out if a test connects to it directly; proxy variables are cleared, so libraries do not use it on their own | Local test servers and Kitchen E2E need loopback; GitHub CI has no loopback proxy, so B8 holds in CI | A test connects to a loopback port it did not open |
