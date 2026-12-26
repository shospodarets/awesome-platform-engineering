# PR & Issue review bot

Reviews pull requests and GitHub issues on `shospodarets/awesome-platform-engineering` with Claude
(`claude-opus-5-6`) and resolves them automatically without interrupting the maintainer:

| Outcome | What the bot does |
|---|---|
| PR Merge | merges, posts a short factual reason why it was merged, redeploys the GitHub Pages site |
| Issue Addition (Option A) | builds a sanitized single-line entry, runs secret-free `awesome-lint`, commits to `main`, redeploys Pages, posts commit link + short reason, closes issue as `completed` (falls back to PR invite if lint fails) |
| Merge refused by GitHub | asks the contributor to update the branch; retries in maintainer runs (preserving the merge reason); escalates after 14 quiet days |
| Decline (PR or Issue) | explains the factual reason, closes the PR or closes the issue as `not_planned` |
| Request changes (PR) | lists the fixes (e.g. awesome-lint errors or stray files); re-checks on every push; closes after 14 quiet days |
| Escalate | assigns `@shospodarets`, labels `needs-maintainer`, comments with `pr-bot-escalation` |

Every comment ends with `_* sent by AI_`.

## When the maintainer is notified (strict escalation boundary)

Normal PRs and tool-suggestion issues (including bot-opened suggestions like `andonos[bot]`) always
resolve automatically with a short reason. The bot brings an item to the maintainer's email ONLY when:

1. **Repeatable submitter or repeatable item** (deterministic, across all PRs and Issues):
   - A submitter with a prior turned-down/escalated/open item, or submitting another independent addition
     (1-time maintenance edits to an already-listed entry like PR #89 and PRs invited from a `completed`
     issue like Issue #102 still self-resolve).
   - A project/URL/repo/domain that appeared in a prior declined, escalated, or open PR/Issue.
   - Protected by a **per-submitter flood cap**: if a submitter already has an open or recent (30-day)
     escalation, subsequent flood items are closed automatically referencing the existing escalation.
2. **Clarifications, complaints, or appeals** (in comments on PRs or Issues, open or closed):
   - Asking why a submission was declined, questioning the criteria/decision, complaining, disputing, or
     asking for a human -> escalates immediately.
   - Post-decline replies never trigger bot arguments; calm `new_evidence` gets at most 1 automatic
     re-review and escalates if it would decline again.
   - Simple acknowledgements ("thanks"), withdrawals, `fix_pushed`, and spam stay quiet.
3. **Legal, takedown, abuse, security, or real repo/README bug reports** (e.g. broken links or site bugs).
4. **Bot health / infrastructure failures** (deduplicated `pr-bot:health` issue) or an approved fork merge
   refused by GitHub for 14 days.

## How a decision is made

1. **Deterministic evidence** (`bot/signals.py`): README diff at the merge base (with 1-for-1 same-section
   rename detection), secret-free `awesome-lint`, SSRF-safe link checks (including `old_link_check`
   redirects and GitHub repo-ID checks for renames), per-entry repository stats (stars at submission,
   fake-star flags, forks, contributors, releases, outside issue authors, ghost-forker audit), and unified
   PR+Issue prior history.
2. **Hard gates** (`bot/decide.py`): drafts, maintainer items, and `pr-bot:health` skipped; prompt
   injections declined; repeat submitters/items escalated (with flood cap); non-README/sensitive file edits
   declined; exact first-time duplicates auto-declined.
3. **Claude Opus 5.6 review** (`bot/llm.py`, `web_search` max 8, `web_fetch` max 10 @ 8k tokens) against
   [`policy.md`](policy.md).
4. **Hard safety net** (`post_llm` / `post_llm_issue`): per-entry popularity proof (50+ organic stars on
   the entry's own linked repo, or 5+ unique retrieved independent URLs across 3+ domains); authoritative
   verification for `same_host_link_fix` and renames; strict URL pinning and secret-free `issue-lint` ->
   atomic `issue-apply` for Issue additions. Unproven suggestions decline deterministically with measured
   facts rather than escalating.

## Maintainer controls

- Comment `/bot review` on any PR or Issue to force a fresh review (bypasses the repeat gate).
- Escalated items (`needs-maintainer`) are left alone for the maintainer to decide.
- Reopening a bot-closed PR or Issue as `@shospodarets` labels `needs-maintainer` and hands it to him.
- Edit [`policy.md`](policy.md) to adjust judgment; edit `bot/decide.py` for hard thresholds or
  `REPEAT_SUBMITTER_ANY_PRIOR`.
- Actions -> *PR review bot* -> *Run workflow*: comma-separated PR or Issue numbers (empty = full sweep of
  open PRs, open issues, and recent closed comments), `dry_run`, or `selftest` for a test escalation email.

## Notifications & Actions policy

- **GitHub Actions Policy 6980** restricts `.github/workflows/pr-review-bot.yml` to
  `["pull_request_target", "issues", "issue_comment", "workflow_dispatch", "schedule"]`.
- **Gmail (`shospodarets@gmail.com`)**:
  - Filter A archives and marks read routine PR and Issue notifications from this repo (`{subject:PR subject:Issue}`),
    excluding `cc:assign@noreply.github.com`, `cc:ci_activity@noreply.github.com`,
    `cc:security_alert@noreply.github.com`, `cc:review_requested@noreply.github.com`, and
    `(from:"github-actions" "pr-bot-escalation")`.
  - Filter B stars, labels `Other/Open Source`, and marks important those escalations/alerts so they stay
    unread.

## Cost and keys

`ANTHROPIC_API_KEY` is a repository secret (`awesome-platform-engineering-pr-bot` in the personal Claude
Console workspace, $30/month spend cap, $20 alert). Per-item review caps (`MAX_REVIEWS_PER_ITEM = 3`),
content-digest deduplication, and deterministic declines keep monthly spend well under the cap.

## Development

```bash
cd .github/pr-bot
uv run --with pytest --with anthropic python3 -m pytest -q tests
GITHUB_TOKEN=... ANTHROPIC_API_KEY=... python3 -m bot review 103       # dry run on a PR or Issue
GITHUB_TOKEN=... ANTHROPIC_API_KEY=... python3 -m bot backtest 86 89 99
```
