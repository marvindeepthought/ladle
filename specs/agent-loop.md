# Agent loop

Status: Locked 8 Dec 2026. Until the dev playbook exists, this is how every issue moves from `ready` to merged.

## A `ready` issue contains

Goal (linked to a PRD or tech-design section), acceptance criteria as checks (what is run, what result proves it), dependencies by ID, eval type (code only, or code plus a model test set), out of scope, and its risk tier. Kirushanth applies `ready`; nothing else starts work.

## The loop

| Step | Who | Does | Done when |
| --- | --- | --- | --- |
| 1. Pick up | Builder (the issue's thread, started by the coordinator) | Checks Kirushanth's account applied `ready`; reads `CLAUDE.md`, the issue, linked specs; writes a short plan in the PR | Plan posted |
| 2. Tests first | Test author (separate agent, `.claude/agents/test-author.md`), 🆕 started by the builder thread as a fresh subagent (decisions.md, 10 Dec) before any product code, with only the issue ID, the branch and "read and follow .claude/agents/test-author.md"; nobody adds implementation notes | Writes failing acceptance tests in `acceptance/` from the issue and specs only, never the implementation; commits carry `Ladle-Role: test-author` | Tests committed on the branch, red for the right reason |
| 3. Build | Builder | Writes code and unit tests until acceptance is green; never touches `acceptance/` | CI green |
| 4. Evals | Eval session (started by the coordinator after Kirushanth asks) | Only if the issue's eval type includes a model set: runs `evals/run.py` on the PR's commit in a cloud session, sets from project files, under the cap in `evals/caps.yaml`; tuning runs use the non-held-out part only; the held-out slice is scored once. No locked bar in `bars.yaml` for the step → stop and report | `run.py` report (run ID, commit, prompt hash; scores and case IDs only) posted to the PR; every bar met, or stop and report |
| 5. Self-check | Builder | Runs every unpaid command in `CLAUDE.md`; fills "Verified (ran) vs assumed" in the PR; updates `CLAUDE.md`, specs, `known-limits.md` | Checklist complete |
| 6. Review | Reviewer (separate agent, fresh context, `.claude/agents/reviewer.md`, 🆕 started by the builder thread as a fresh subagent, with only the PR number and its role file) | Checks diff against issue, specs, DoD and tech-design 16; runs the unpaid checks; reads the eval report and checks its commit and prompt hash match the diff instead of re-running evals; posts its report as a PR review itself; judges guard warnings | No blocking findings (max 3 fix rounds, then stop and report) |
| 7. Merge | Kirushanth (all merges for now) | Reads the reviewer report and merges, or asks for changes | Merged |

## 🆕 Parallel issues: batch waves

🆕 Added 11 Dec 2026 on Kirushanth's approval (decisions.md, 11 Dec). When several issue threads build in parallel, merging each PR into main sets off a conflict in the next, mostly in the shared files (`CLAUDE.md` current state and rules, `specs/known-limits.md`, `specs/decisions.md`, tech-design 🆕 marks). So:

| Step | Who | Does |
| --- | --- | --- |
| Cut | Integrator thread (started by the coordinator) | Creates `wave/<n>` from main and sets the merge order |
| Build | Each issue thread | Runs steps 1 to 6 above with its PR based on `wave/<n>` instead of main; stops rebasing on main; still owns its code fixes |
| Integrate | Integrator | Merges each issue PR into `wave/<n>` in order (one merge commit per issue, so the wave branch shows each issue's history), resolves shared-file conflicts, and asks the issue thread for any code change beyond conflict wiring |
| Check | Integrator | Full CI green on the wave head, including the path-filtered jobs; a fresh-context reviewer on the combined diff |
| Hand over | Integrator | One PR `wave/<n>` → main listing each issue PR, its risk tier and notes; that PR carries the wave's `CLAUDE.md` and spec updates |
| Merge | Kirushanth | Squash-merges the wave PR (main requires linear history, so the wave lands as one commit; it holds high-risk changes, so it is always his) |

- **Go to main alone, not in a wave:** migrations, and auth, permission or security changes, so each stays easy to roll back. If a wave needs one, it merges to main first and the integrator merges main into the wave branch.
- **A broken issue** is dropped from the wave (its PR goes back to targeting the next wave) rather than holding the rest.
- **Rollback** is reverting the wave's one commit on main, or a new PR that reverts one issue's files (later issues in the wave may depend on it, so run CI on that revert).
- **Security check per wave:** the integrator says in the wave PR, issue by issue, whether anything changes auth, permissions or security; if one does and it can stand alone, it goes to main first.
- Merging into `wave/<n>` is the integrator's job; merging into main stays his.

## Protected tests

`acceptance/` is written only by the test author, whose commits carry `Ladle-Role: test-author`. 🆕 The acceptance guard (`harness/acceptance_guard.py`, H1) fails CI when a commit in the PR without the trailer touches it; a test-author commit that also touches other files is a warning the reviewer judges. The reviewer still checks every commit touching `acceptance/`, and Kirushanth's merge is the backstop. If a builder thinks a test is wrong, it stops and reports; the fix goes back through the test author and, if it changes a criterion, through Kirushanth.

## Two kinds of evals

1. **Code checks** (every push, free): unit, acceptance, red-team cases G1 to G12, hard rules, schema validation. All models, Telegram and TTS faked.
2. **Model evals** (test key, capped): the sets in tech-design 16.2. Any change to a prompt, model, effort or schema re-runs that step's set before merge. 🆕 Paid evals run only when Kirushanth asks, in an eval session the coordinator starts; no model key is stored in GitHub, and the sets never enter the public repo. Eval sets, labels, the held-out split and bars are his; agents run them through `evals/run.py` and never edit them or open the raw files.

## Caps and stop rules

- Per issue: $1 for test runs, plus evals capped per run (tech-design 16.2) and per issue in `evals/caps.yaml` ($3, locked 8 Dec): at most 2 tuning rounds and 1 held-out score. The test workspace Console limit is the backstop.
- Stop and report (don't push on) when: a cap is hit, a bar fails after 2 tuning rounds, review hits 3 rounds, an acceptance test looks wrong, or the work needs anything in `specs/gates.md`.
- Never skip, disable or loosen a test to get green.
