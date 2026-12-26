"""PR & Issue review bot for shospodarets/awesome-platform-engineering.

  python -m bot plan                                # (Actions) route event -> $GITHUB_OUTPUT
  python -m bot run --prs '[77]' --issues '[103]'   # (Actions) review / triage PRs & Issues and act
  python -m bot pr-lint ...                         # (Actions, secret-free) fail-closed awesome-lint for PRs
  python -m bot issue-lint ...                      # (Actions, secret-free) fail-closed content-bound issue lint
  python -m bot issue-apply ...                     # (Actions, no API key) commit lint-bound issue additions
  python -m bot review 77 103                       # local dry-run: show what the bot would do
  python -m bot backtest 86 89 98 99 ...            # local: replay historical PRs as of creation time
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import comments as C
from . import signals as SIG
from .decide import (Action, changed_since_approval, duplicate_gate, post_llm, post_llm_issue, pre_llm,
                     pre_llm_issue)
from .gh import GitHub, GitHubError
from .lint_runner import lint_issue_additions, lint_pr_readmes
from .readme import (exact_host, find_duplicates, github_repo, insert_entry_into_readme, normalize_url, parse_readme)
from .signals import (ALERT_RE, gather, gather_issue, homepage_matches_entry, parse_ts, repo_evidence)

OWNER = C.OWNER
BOT_LOGINS = {b.lower() for b in {"github-actions[bot]", os.environ.get("PR_BOT_LOGIN", "github-actions[bot]")}}
PAGES_WORKFLOW = "readme-to-site.yml"
WORKFLOWS_DIR = ".github/workflows/"
MAINTAINER_RUNS = ("schedule", "workflow_dispatch")
PROGRESS_KEYS = ("last_comment_id", "rereviews", "triage_calls", "llm_reviews", "edited_digests")
STALE_DAYS = 14
CLOSED_SWEEP_DAYS = 7
MAX_TRIAGE_REPLIES = 2
MAX_REREVIEWS = 1
MAX_TRIAGE_CALLS = 6
MAX_LLM_REVIEWS_PER_ITEM = 3
MAX_BOT_REOPENS = 2
ALERT = ALERT_RE
LABELS = {
    "pr-bot:merged": ("0e8a16", "Merged/added by the PR review bot"),
    "pr-bot:declined": ("b60205", "Declined by the PR review bot"),
    "pr-bot:changes-requested": ("fbca04", "PR review bot asked for changes"),
    "pr-bot:approved-needs-rebase": ("1d76db", "Approved; waiting for the branch to be updated"),
    "needs-maintainer": ("d93f0b", "The PR review bot escalated this to the maintainer"),
    "pr-bot:error": ("000000", "The PR review bot failed on this item"),
    "pr-bot:health": ("000000", "The PR review bot itself needs attention"),
}
BOT_LABELS = set(LABELS) - {"pr-bot:health"}

_ALL_ITEMS_CACHE: list[dict] | None = None
_IN_RUN_ESCALATIONS: dict[str, int] = {}


def now() -> datetime:
    return datetime.now(timezone.utc)


def log(msg: str) -> None:
    print(msg, flush=True)


def _is_self_bot(user: dict | None) -> bool:
    return ((user or {}).get("login") or "").lower() in BOT_LOGINS


def _is_any_bot(user: dict | None) -> bool:
    u = user or {}
    return _is_self_bot(u) or u.get("type") == "Bot"


def _author_key(user: dict | None) -> str:
    u = user or {}
    if u.get("id") is not None:
        return f"id:{u['id']}"
    return f"login:{(u.get('login') or '').lower()}"


def _invalidate_history_cache() -> None:
    global _ALL_ITEMS_CACHE
    _ALL_ITEMS_CACHE = None


def _reset_run_state() -> None:
    _invalidate_history_cache()
    _IN_RUN_ESCALATIONS.clear()


# -- state ---------------------------------------------------------------------------------

def issue_comments(gh: GitHub, number: int) -> list[dict]:
    return gh.paginate(gh.r(f"/issues/{number}/comments"), max_pages=5)


def bot_state(comments: list[dict]) -> dict:
    for c in reversed(comments):
        if _is_self_bot(c.get("user")):
            st = C.read_state(c.get("body", ""))
            if st:
                return st
    return {}


def ensure_labels(gh: GitHub) -> None:
    if gh.dry_run:
        return
    existing = {l["name"] for l in gh.paginate(gh.r("/labels"), max_pages=3)}
    for name, (color, desc) in LABELS.items():
        if name not in existing:
            try:
                gh.write("POST", gh.r("/labels"), {"name": name, "color": color, "description": desc})
            except GitHubError:
                pass


def set_bot_label(gh: GitHub, item: dict, label: str | None) -> None:
    current = {l["name"] for l in item.get("labels", []) if isinstance(l, dict)}
    for old in (current & BOT_LABELS) - {label}:
        try:
            gh.write("DELETE", gh.r(f"/issues/{item['number']}/labels/{old}"))
        except GitHubError:
            pass
    if label and label not in current:
        gh.write("POST", gh.r(f"/issues/{item['number']}/labels"), {"labels": [label]})


def comment(gh: GitHub, number: int, body: str) -> None:
    gh.write("POST", gh.r(f"/issues/{number}/comments"), {"body": body})


def save_state(gh: GitHub, comments: list[dict], state: dict) -> None:
    for c in reversed(comments):
        if _is_self_bot(c.get("user")) and C.read_state(c.get("body", "")) is not None:
            body = C.STATE_RE.sub("", c["body"]).rstrip() + C.marker(state)
            gh.write("PATCH", gh.r(f"/issues/comments/{c['id']}"), {"body": body})
            return


def remember(gh: GitHub, comments: list[dict], state: dict) -> None:
    stored = bot_state(comments)
    if any(state.get(k) != stored.get(k) for k in PROGRESS_KEYS):
        if stored.get("decision") == "reply":
            state = {**state, "decision": "reply"}
        save_state(gh, comments, state)


def settled(state: dict) -> dict:
    return {k: v for k, v in state.items() if k not in ("refused_sha", "merge_reason")}


def digest(item: dict) -> str:
    return hashlib.sha256(f"{item.get('title') or ''}\n{item.get('body') or ''}".encode()).hexdigest()[:16]


def _comment_digest(body: str) -> str:
    return hashlib.sha256((body or "").encode()).hexdigest()[:12]


def activity_since_refusal(gh: GitHub, pr: dict, comments: list[dict], state: dict) -> str | None:
    def by(c):
        return (c.get("user") or {}).get("login")
    cut, since = state.get("read_up_to"), state.get("read_at")
    if cut is None:
        marks = [c for c in comments if _is_self_bot(c.get("user"))
                 and (C.read_state(c.get("body", "")) or {}).get("refused_sha") == pr["head"]["sha"]]
        if not marks:
            return "the refusal comment is missing"
        cut, since = marks[0]["id"], marks[0].get("created_at")
    since = since or ""
    for c in comments:
        if by(c) == OWNER and "/bot review" in c.get("body", "") and cut < c["id"] <= state.get("last_comment_id", 0):
            cut, since = c["id"], c.get("created_at") or since
    def answered(c):
        return _is_self_bot(c.get("user")) and (C.read_state(c.get("body", "")) or {}).get("decision") == "reply"
    if any(c["id"] > cut and (not _is_self_bot(c.get("user")) or answered(c)) for c in comments):
        return "a comment since the approval"
    try:
        for path, key in ((f"/pulls/{pr['number']}/reviews", "submitted_at"), (f"/pulls/{pr['number']}/comments", "created_at")):
            if any(not _is_self_bot(r.get("user")) and (r.get(key) or "") > since for r in gh.paginate(gh.r(path), max_pages=3)):
                return "a review since the approval"
    except GitHubError:
        return "the PR's reviews could not be read"
    if state.get("text") and state["text"] != digest(pr):
        return "the title or description changed since the approval"
    return None


def unhandled_comments(comments: list[dict], state: dict) -> list[dict]:
    since, read = state.get("last_comment_id", 0), state.get("read_up_to", 0)
    def by(c):
        return (c.get("user") or {}).get("login")
    return [c for c in comments if c["id"] > since and not _is_self_bot(c.get("user")) and not (by(c) == OWNER and c["id"] <= read)]


# -- lint ----------------------------------------------------------------------------------

def load_lint(gh: GitHub, pr: dict, lint_dir: str | None) -> dict | None:
    sha = pr["head"]["sha"]
    if lint_dir:
        p = Path(lint_dir) / f"lint-{pr['number']}.json"
        if p.exists():
            data = json.loads(p.read_text())
            if data.get("sha") == sha:
                return data
    try:
        runs = gh.get(gh.r(f"/commits/{sha}/check-runs"), per_page=50).get("check_runs", [])
    except GitHubError:
        return None
    for run in runs:
        if run.get("name") == "lint" and run.get("status") == "completed":
            return {"sha": sha, "ok": run.get("conclusion") == "success", "summary": "Pull Requests Linter check",
                    "source": "check-run"}
    return None


# -- acting (PRs) --------------------------------------------------------------------------

def dispatch_pages(gh: GitHub) -> bool:
    try:
        gh.write("POST", gh.r(f"/actions/workflows/{PAGES_WORKFLOW}/dispatches"), {"ref": "main"})
        return True
    except GitHubError as e:
        log(f"pages dispatch failed: {e}")
        return False


def wait_mergeable(gh: GitHub, number: int) -> dict:
    pr = gh.get(gh.r(f"/pulls/{number}"))
    for _ in range(6):
        if pr.get("mergeable") is not None:
            break
        time.sleep(5)
        pr = gh.get(gh.r(f"/pulls/{number}"))
    return pr


def integration_denied(err: GitHubError) -> bool:
    return err.status == 403 and "not accessible by integration" in (err.message or "").lower()


def can_write_contents(gh: GitHub) -> bool:
    try:
        gh.write("POST", gh.r("/git/blobs"), {"content": "pr-bot: contents permission check", "encoding": "utf-8"})
        return True
    except GitHubError:
        return False


def workflow_gap(gh: GitHub, pr: dict) -> list[str]:
    base = (pr.get("base") or {}).get("ref") or "main"
    try:
        cmp = gh.get(gh.r(f"/compare/{pr['head']['sha']}...{base}")) or {}
    except GitHubError:
        return []
    return [f["filename"] for f in cmp.get("files") or [] if f.get("filename", "").startswith(WORKFLOWS_DIR)]


def merge_pending(state: dict, pr: dict) -> bool:
    return state.get("refused_sha") == pr["head"]["sha"] and state.get("decision") in ("approved-needs-update", "reply")


def merge_refused(gh: GitHub, pr: dict, state: dict, author: str, gap: list[str], comments: list[dict],
                  merge_reason: str = "") -> str:
    n, sha = pr["number"], pr["head"]["sha"]
    log(f"#{n}: GitHub refused the merge; the branch lacks main's newer {', '.join(gap)}")
    st = {**state, "decision": "approved-needs-update", "refused_sha": sha}
    clean_reason = C._clean(merge_reason)[:300]
    if clean_reason:
        st["merge_reason"] = clean_reason
    if not merge_pending(bot_state(comments), pr):
        comment(gh, n, C.approved_needs_update(st, author))
    else:
        remember(gh, comments, st)
    set_bot_label(gh, pr, "pr-bot:approved-needs-rebase")
    return "approved-needs-update"


def retry_merge(gh: GitHub, pr: dict, state: dict, reason: str, comments: list[dict]) -> dict:
    ev = gather(gh, pr, deep=False).to_dict()
    author = (pr.get("user") or {}).get("login", "")
    for slug in state.get("linked_repos") or []:
        rep = repo_evidence(gh, slug, now(), author, deep=False)
        rep.linked_to_entry = True
        ev["repos"].append(rep.summary())
    saved_reason = state.get("merge_reason") or ""
    action = (pre_llm(ev, OWNER, skip_repeat=True) or duplicate_gate(ev) or changed_since_approval(ev)
              or Action("merge", saved_reason, gate="approved earlier; merge retried"))
    st = {**state, "prev_decision": state.get("decision"), "prev_sha": state.get("sha")}
    result = apply(gh, pr, action, st, comments)
    if result == "approved-needs-update":
        result = "waiting for branch update (merge refused again)"
    return {"pr": pr["number"], "trigger": reason, "result": result, "gate": action.gate,
            "reason": action.public_reason, "note": action.note}


def apply(gh: GitHub, pr: dict, action: Action, state: dict, comments: list[dict] | None = None) -> str:
    n = pr["number"]
    author = (pr.get("user") or {}).get("login", "")
    state = {**settled(state), "decision": action.kind, "sha": pr["head"]["sha"],
             "at": now().strftime("%Y-%m-%dT%H:%M:%SZ")}
    if action.flood_of is not None:
        state["flood_of"] = action.flood_of
    if action.kind in ("skip", "defer"):
        return action.kind
    _invalidate_history_cache()
    if action.kind == "merge":
        if pr["state"] == "closed":
            try:
                gh.write("PATCH", gh.r(f"/pulls/{n}"), {"state": "open"})
            except GitHubError:
                comment(gh, n, C.reopen_failed({**state, "decision": "reopen-failed"}, author))
                return "reopen failed"
            if not gh.dry_run:
                reopened = gh.get(gh.r(f"/pulls/{n}"))
                if reopened["head"]["sha"] != pr["head"]["sha"]:
                    return "reopened (newer commits; the next run reviews them)"
        fresh = wait_mergeable(gh, n) if not gh.dry_run else pr
        if (fresh.get("head") or {}).get("sha", pr["head"]["sha"]) != pr["head"]["sha"]:
            return "waiting (new commits since this run read the PR)"
        if fresh.get("mergeable") is False:
            st = {**state, "decision": "approved-needs-rebase"}
            if state.get("prev_decision") != "approved-needs-rebase" or state.get("prev_sha") != pr["head"]["sha"]:
                comment(gh, n, C.approved_needs_rebase(st, author))
            else:
                remember(gh, comments or [], st)
            set_bot_label(gh, pr, "pr-bot:approved-needs-rebase")
            return "approved-needs-rebase"
        try:
            gh.write("PUT", gh.r(f"/pulls/{n}/merge"), {
                "merge_method": "merge", "sha": pr["head"]["sha"],
                "commit_title": f"Merge pull request #{n} from {pr['head'].get('label', '')}",
                "commit_message": pr["title"],
            })
        except GitHubError as e:
            gap = workflow_gap(gh, pr) if integration_denied(e) else []
            if not gap or not can_write_contents(gh):
                raise
            return merge_refused(gh, pr, state, author, gap, comments or [], merge_reason=action.public_reason)
        comment(gh, n, C.merged(state, author, reason=action.public_reason))
        set_bot_label(gh, pr, "pr-bot:merged")
        dispatch_pages(gh)
        return "merged"
    if action.kind == "decline":
        if action.flood_of is not None:
            body = C.flood_declined(action.flood_of, state, author)
        elif action.duplicate_of:
            body = C.declined_duplicate(action.duplicate_of["name"], action.duplicate_of["section"], state, author)
        else:
            body = C.declined(action.public_reason, state, author)
        comment(gh, n, body)
        set_bot_label(gh, pr, "pr-bot:declined")
        if pr["state"] == "open":
            gh.write("PATCH", gh.r(f"/pulls/{n}"), {"state": "closed"})
        return "declined"
    if action.kind == "request_changes":
        comment(gh, n, C.changes_requested(action.public_reason, action.changes, state, author))
        set_bot_label(gh, pr, "pr-bot:changes-requested")
        return "changes-requested"
    escalate(gh, pr, action, state, is_issue=False)
    return "escalated"


def escalate(gh: GitHub, item: dict, action: Action, state: dict, is_issue: bool = False) -> None:
    n = item["number"]
    _invalidate_history_cache()
    akey = _author_key(item.get("user"))
    if akey:
        _IN_RUN_ESCALATIONS[akey] = n
    st = {**settled(state), "decision": "escalate", "gate": (action.gate or "escalate")[:80],
          "escalated_at": now().strftime("%Y-%m-%dT%H:%M:%SZ"),
          "at": now().strftime("%Y-%m-%dT%H:%M:%SZ")}
    gh.write("POST", gh.r(f"/issues/{n}/assignees"), {"assignees": [OWNER]})
    set_bot_label(gh, item, "needs-maintainer")
    author = (item.get("user") or {}).get("login", "")
    body = C.issue_escalated(action.public_reason, st, author) if is_issue else C.escalated(action.public_reason, st, author)
    comment(gh, n, body)


# -- acting (Issues) -----------------------------------------------------------------------

def apply_issue(gh: GitHub, issue: dict, action: Action, state: dict,
                additions_out: list[dict] | None = None, maintainer_forced: bool = False,
                read_comment_id: int = 0) -> str:
    n = issue["number"]
    author = (issue.get("user") or {}).get("login", "")
    st = {**settled(state), "decision": action.kind, "digest": digest(issue),
          "at": now().strftime("%Y-%m-%dT%H:%M:%SZ")}
    if action.flood_of is not None:
        st["flood_of"] = action.flood_of
    if action.kind in ("skip", "defer"):
        return action.kind
    _invalidate_history_cache()
    if action.kind == "add_entry":
        pe = action.proposed_entry or {}
        if additions_out is not None and pe.get("line") and pe.get("section"):
            safe_name = re.sub(r"[\r\n\x00-\x1f]+", " ", pe.get("name") or "entry").strip()[:80]
            additions_out.append({
                "number": n,
                "author": author,
                "digest": digest(issue),
                "expected_state": issue.get("state", "open"),
                "maintainer_forced": bool(maintainer_forced),
                "read_comment_id": max(read_comment_id, st.get("last_comment_id", 0)),
                "reason": C._clean(action.public_reason)[:400],
                "section": pe["section"],
                "line": pe["line"],
                "name": safe_name or "entry",
                "url": pe.get("url") or "",
                "state": st,
            })
            return "queued-for-lint"
        action = Action("invite_pr", action.public_reason, action.note, proposed_entry={}, gate="issue invite_pr")
    if action.kind == "invite_pr":
        pe = action.proposed_entry or {}
        st_inv = {**st, "decision": "invited-pr"}
        comment(gh, n, C.issue_invited_pr(action.public_reason, pe.get("section", ""), pe.get("line", ""), st_inv, author))
        set_bot_label(gh, issue, None)  # clear any stale pr-bot:declined / needs-maintainer label
        gh.write("PATCH", gh.r(f"/issues/{n}"), {"state": "closed", "state_reason": "completed"})
        return "invited-pr"
    if action.kind == "decline":
        if action.flood_of is not None:
            body = C.flood_declined(action.flood_of, st, author)
        elif action.duplicate_of:
            body = C.issue_declined_duplicate(action.duplicate_of["name"], action.duplicate_of["section"], st, author)
        else:
            body = C.issue_declined(action.public_reason, st, author)
        comment(gh, n, body)
        set_bot_label(gh, issue, "pr-bot:declined")
        if issue.get("state") == "open":
            gh.write("PATCH", gh.r(f"/issues/{n}"), {"state": "closed", "state_reason": "not_planned"})
        return "declined"
    escalate(gh, issue, action, st, is_issue=True)
    return "escalated"


# -- review / triage -----------------------------------------------------------------------

def add_identified_repo(gh: GitHub, ev: dict, review: dict, as_of: datetime | None,
                        is_issue: bool = False, proposed_url: str = "") -> bool:
    """Verify a GitHub repository identified by Claude via exact host match (never cross-domain redirects)."""
    slug = github_repo(f"https://github.com/{(review.get('github_repository') or '').strip().strip('/')}")
    if not slug or any(r["repo"].lower() == slug.lower() for r in ev.get("repos") or []):
        return False
    if is_issue:
        entry_urls = [proposed_url] if (proposed_url and not github_repo(proposed_url)) else []
    else:
        entry_urls = [e["url"] for e in ev["entries"]["added"] + [m["new"] for m in ev["entries"]["modified"]]
                      if not e.get("github_repo")]
    # Include final_url ONLY when exact_host did not change (blocks cross-domain redirect star-borrowing!)
    entry_urls += [
        lk["final_url"] for lk in ev.get("link_check") or []
        if lk.get("final_url") and exact_host(lk.get("url", "")) == exact_host(lk["final_url"])
        and (not is_issue or normalize_url(lk.get("url", "")) == normalize_url(proposed_url))
    ]
    if not entry_urls:
        return False
    rep = SIG.repo_evidence(gh, slug, as_of or now(), ev["author"]["login"])
    if not rep.exists or not rep.homepage:
        return False
    matched = [u for u in entry_urls if homepage_matches_entry(rep.homepage, u)]
    if not matched:
        return False
    rep.source, rep.linked_to_entry, rep.matched_entry_urls = "identified", True, matched
    ev["repos"].append(rep.summary())
    if is_issue:
        ev.setdefault("allowed_urls", [])
        nu = normalize_url(f"https://github.com/{rep.repo}")
        if nu and nu not in ev["allowed_urls"]:
            ev["allowed_urls"].append(nu)
    return True


def review_pr(gh: GitHub, pr: dict, lint_dir: str | None, extra_context: str = "", as_of: datetime | None = None,
              all_prs: list[dict] | None = None, use_llm: bool = True,
              maintainer_context: str = "", skip_repeat: bool = False,
              in_run_escalation: int | None = None) -> tuple[Action, dict, dict, dict]:
    lint = load_lint(gh, pr, lint_dir)
    ev = gather(gh, pr, as_of=as_of, lint=lint, all_prs=all_prs).to_dict()
    gate = pre_llm(ev, OWNER, skip_repeat=skip_repeat, in_run_escalation=in_run_escalation)
    if gate:
        return gate, ev, {}, {}
    if not use_llm:
        return Action("skip", gate="llm disabled"), ev, {}, {}
    from .llm import ModelNoDecision, review_submission
    try:
        review, usage = review_submission(ev, extra_context, maintainer_context)
    except ModelNoDecision as e:
        return Action("escalate", "", f"The model gave no usable decision: {e}", gate="no model decision"), ev, {}, {}
    action = post_llm(ev, review)
    if action.gate == "decline: bar not met" and add_identified_repo(gh, ev, review, as_of, is_issue=False):
        action = post_llm(ev, review)
    return action, ev, review, usage


def review_issue_item(gh: GitHub, issue: dict, extra_context: str = "", as_of: datetime | None = None,
                      all_items: list[dict] | None = None, use_llm: bool = True,
                      maintainer_context: str = "", skip_repeat: bool = False,
                      in_run_escalation: int | None = None) -> tuple[Action, dict, dict, dict]:
    ev = gather_issue(gh, issue, as_of=as_of, all_items=all_items)
    ev["_live_link_check"] = True
    gate = pre_llm_issue(ev, OWNER, skip_repeat=skip_repeat, in_run_escalation=in_run_escalation)
    if gate:
        return gate, ev, {}, {}
    if not use_llm:
        return Action("skip", gate="llm disabled"), ev, {}, {}
    from .llm import ModelNoDecision, review_issue
    try:
        review, usage = review_issue(ev, extra_context, maintainer_context)
    except ModelNoDecision as e:
        return Action("escalate", "", f"The model gave no usable decision: {e}", gate="no model decision"), ev, {}, {}
    action = post_llm_issue(ev, review)
    proposed_url = ((review.get("proposed_entry") or {}).get("url") or "").strip()
    if action.gate == "issue decline: bar not met" and add_identified_repo(
        gh, ev, review, as_of, is_issue=True, proposed_url=proposed_url
    ):
        action = post_llm_issue(ev, review)
    return action, ev, review, usage


def conversation_text(comments: list[dict]) -> list[dict]:
    return [{"author": (c.get("user") or {}).get("login"), "at": c.get("created_at"),
             "body": C.strip_marker(c.get("body", ""))[:3000]} for c in comments]


_WITHDRAW_RE = re.compile(r"^\s*(?:never ?mind|withdrawing|please close this|closing this|i'?m closing this)\b", re.I)
_TRIVIAL_THANKS_RE = re.compile(r"^\s*(?:thanks?!*|thank you!?|got it!?|fair enough[,.! ]*(?:thanks?!*)?|understood[.! ]*|sounds good[.! ]*|ok(?:ay)?[,.! ]*(?:thanks?!*)?)\s*$", re.I)


def _check_early_withdrawal(comments: list[dict], author_login: str) -> bool:
    if author_login.lower() == OWNER.lower():
        return False
    return any(
        (c.get("user") or {}).get("login") == author_login
        and len((c.get("body") or "").strip()) <= 200
        and _WITHDRAW_RE.search(c.get("body", ""))
        for c in comments
    )


def _bot_already_reacted_plus_one(gh: GitHub, comment_obj: dict) -> bool:
    if (comment_obj.get("reactions") or {}).get("+1", 0) <= 0:
        return False
    try:
        rxns = gh.get(gh.r(f"/issues/comments/{comment_obj['id']}/reactions"), per_page=30) or []
        return any(r.get("content") == "+1" and _is_self_bot(r.get("user")) for r in rxns)
    except GitHubError:
        return False


def handle_review(gh: GitHub, pr: dict, lint_dir: str | None, reason: str, force: bool = False,
                  seen_up_to: int | None = None, skip_repeat: bool = False,
                  maintainer_override: bool = False, escalate_on_repeat_decline: bool = False) -> dict:
    n = pr["number"]
    read_at = now().strftime("%Y-%m-%dT%H:%M:%SZ")
    comments = issue_comments(gh, n)
    state = bot_state(comments)
    labels = {l["name"] for l in pr.get("labels", []) if isinstance(l, dict)}
    author_login = (pr.get("user") or {}).get("login", "")
    if pr.get("merged_at"):
        return {"pr": n, "result": "already merged"}
    if pr.get("state") != "open" and not (force or maintainer_override):
        return {"pr": n, "result": "closed"}
    if "needs-maintainer" in labels and not maintainer_override:
        return {"pr": n, "result": "waiting for maintainer"}
    if merge_pending(state, pr) and not (force or maintainer_override):
        if pr.get("state") != "open":
            return {"pr": n, "result": "closed"}
        if reason not in MAINTAINER_RUNS:
            return {"pr": n, "result": "waiting for branch update"}
        pr = gh.get(gh.r(f"/pulls/{n}"))
        if pr.get("merged_at") or pr.get("state") != "open" or not merge_pending(state, pr) \
                or "needs-maintainer" in {l["name"] for l in pr.get("labels", []) if isinstance(l, dict)}:
            return {"pr": n, "result": "waiting (the PR changed during this run)"}
        why = activity_since_refusal(gh, pr, comments, state)
        if why:
            return {"pr": n, "result": f"waiting for branch update ({why})"}
        if unhandled_comments(comments, state):
            return {"pr": n, "result": "waiting for branch update (comments to handle first)"}
        return retry_merge(gh, pr, state, reason, comments)
    if state.get("sha") == pr["head"]["sha"] and state.get("decision") not in (None, "error") and not (force or maintainer_override):
        return {"pr": n, "result": f"already reviewed ({state.get('decision')})"}
    # Early withdrawal before first bot decision -> close quietly instead of merging!
    if not state and not maintainer_override and pr.get("state") == "open" and _check_early_withdrawal(comments, author_login):
        st_w = {"v": 2, "decision": "withdrawn", "sha": pr["head"]["sha"],
                "last_comment_id": max([c["id"] for c in comments], default=0),
                "at": now().strftime("%Y-%m-%dT%H:%M:%SZ")}
        comment(gh, n, C.withdrawn(st_w, author_login, item_kind="PR"))
        gh.write("PATCH", gh.r(f"/pulls/{n}"), {"state": "closed"})
        return {"pr": n, "result": "closed (withdrawn)"}
    # Paid LLM review cap: escalate once rather than silently abandoning a corrected PR!
    if not maintainer_override and state.get("llm_reviews", 0) >= MAX_LLM_REVIEWS_PER_ITEM:
        escalate(gh, pr, Action("escalate", "this PR reached the automated review limit and needs a quick check",
                                gate="review cap"),
                 {**state, "v": 2, "sha": pr["head"]["sha"]}, is_issue=False)
        return {"pr": n, "result": "escalated (review cap)"}

    convo = conversation_text(comments)
    extra = json.dumps([c for c in convo if c["author"] != OWNER][-10:]) if convo else ""
    owner_notes = "\n\n".join(c["body"] for c in convo if c["author"] == OWNER and c["body"])[-4000:]
    effective_skip_repeat = bool(
        maintainer_override
        or (skip_repeat and not state.get("flood_of"))
        or state.get("repeat_cleared")
    )
    in_run = _IN_RUN_ESCALATIONS.get(_author_key(pr.get("user")))
    action, ev, review, usage = review_pr(
        gh, pr, lint_dir, extra_context=extra, all_prs=list_prs(gh),
        maintainer_context=owner_notes, skip_repeat=effective_skip_repeat, in_run_escalation=in_run,
    )
    if escalate_on_repeat_decline and action.kind == "decline":
        action = Action(
            "escalate",
            "new evidence was submitted after a decline, and the automated check still could not approve it",
            action.note or action.public_reason,
            gate="repeat decline after appeal",
        )
    paid_call = bool(review)
    state_out = {"v": 2, "prev_decision": state.get("decision"), "prev_sha": state.get("sha"),
                 "rereviews": state.get("rereviews", 0) + (1 if (force and not maintainer_override) else 0),
                 "llm_reviews": state.get("llm_reviews", 0) + (1 if paid_call else 0),
                 "triage_calls": state.get("triage_calls", 0),
                 "last_comment_id": seen_up_to if seen_up_to is not None else (
                     state.get("last_comment_id", 0) if state else max([c["id"] for c in comments], default=0))}
    if maintainer_override or state.get("repeat_cleared"):
        state_out["repeat_cleared"] = True
    if state.get("edited_digests"):
        state_out["edited_digests"] = state["edited_digests"]
    if action.kind == "merge":
        state_out["text"] = digest(pr)
        state_out["read_up_to"], state_out["read_at"] = max([c["id"] for c in comments], default=0), read_at
        linked = [r["repo"] for r in (ev or {}).get("repos", []) if r.get("linked_to_entry") and r.get("source") != "entry"]
        if linked:
            state_out["linked_repos"] = linked
    if action.kind == "defer" and now() - parse_ts(pr["created_at"]) > timedelta(hours=48):
        raise RuntimeError(f"No awesome-lint result for PR #{n} after 48 hours")
    result = apply(gh, pr, action, state_out, comments)
    return {"pr": n, "trigger": reason, "result": result, "gate": action.gate, "reason": action.public_reason,
            "note": action.note, "confidence": review.get("confidence"), "model_decision": review.get("decision"),
            "usage": usage}


def handle_issue_review(gh: GitHub, issue: dict, reason: str, force: bool = False,
                        seen_up_to: int | None = None, skip_repeat: bool = False,
                        maintainer_override: bool = False, additions_out: list[dict] | None = None,
                        escalate_on_repeat_decline: bool = False) -> dict:
    n = issue["number"]
    comments = issue_comments(gh, n)
    state = bot_state(comments)
    labels = {l["name"] for l in issue.get("labels", []) if isinstance(l, dict)}
    author_login = (issue.get("user") or {}).get("login", "")
    if "pr-bot:health" in labels or _is_self_bot(issue.get("user")):
        return {"pr": n, "kind": "issue", "result": "skipped (bot/health issue)"}
    if issue.get("state") != "open" and not (force or maintainer_override):
        return {"pr": n, "kind": "issue", "result": "closed"}
    if "needs-maintainer" in labels and not maintainer_override:
        return {"pr": n, "kind": "issue", "result": "waiting for maintainer"}
    # Reconcile partially completed issue addition (e.g. if a previous close failed after commit)
    if state.get("decision") == "add_entry" and issue.get("state") == "open":
        set_bot_label(gh, issue, "pr-bot:merged")
        gh.write("PATCH", gh.r(f"/issues/{n}"), {"state": "closed", "state_reason": "completed"})
        if not state.get("pages_dispatched"):
            dispatch_pages(gh)
        return {"pr": n, "kind": "issue", "result": "reconciled (closed completed addition)"}
    cur_digest = digest(issue)
    if state.get("digest") == cur_digest and state.get("decision") not in (None, "error") and not (force or maintainer_override):
        return {"pr": n, "kind": "issue", "result": f"already reviewed ({state.get('decision')})"}
    if not state and not maintainer_override and issue.get("state") == "open" and _check_early_withdrawal(comments, author_login):
        st_w = {"v": 2, "decision": "withdrawn", "digest": cur_digest,
                "last_comment_id": max([c["id"] for c in comments], default=0),
                "at": now().strftime("%Y-%m-%dT%H:%M:%SZ")}
        comment(gh, n, C.withdrawn(st_w, author_login, item_kind="issue"))
        gh.write("PATCH", gh.r(f"/issues/{n}"), {"state": "closed", "state_reason": "not_planned"})
        return {"pr": n, "kind": "issue", "result": "closed (withdrawn)"}
    if not maintainer_override and state.get("llm_reviews", 0) >= MAX_LLM_REVIEWS_PER_ITEM:
        escalate(gh, issue, Action("escalate", "this issue reached the automated review limit and needs a quick check",
                                   gate="review cap"),
                 {**state, "v": 2, "digest": cur_digest}, is_issue=True)
        return {"pr": n, "kind": "issue", "result": "escalated (review cap)"}

    convo = conversation_text(comments)
    extra = json.dumps([c for c in convo if c["author"] != OWNER][-10:]) if convo else ""
    owner_notes = "\n\n".join(c["body"] for c in convo if c["author"] == OWNER and c["body"])[-4000:]
    effective_skip_repeat = bool(
        maintainer_override
        or (skip_repeat and not state.get("flood_of"))
        or state.get("repeat_cleared")
    )
    in_run = _IN_RUN_ESCALATIONS.get(_author_key(issue.get("user")))
    action, ev, review, usage = review_issue_item(
        gh, issue, extra_context=extra, all_items=list_prs(gh),
        maintainer_context=owner_notes, skip_repeat=effective_skip_repeat, in_run_escalation=in_run,
    )
    if escalate_on_repeat_decline and action.kind == "decline":
        action = Action(
            "escalate",
            "new evidence was submitted after a decline, and the automated check still could not approve it",
            action.note or action.public_reason,
            gate="repeat decline after appeal",
        )
    paid_call = bool(review)
    state_out = {"v": 2, "prev_decision": state.get("decision"), "prev_digest": state.get("digest"),
                 "rereviews": state.get("rereviews", 0) + (1 if (force and not maintainer_override) else 0),
                 "llm_reviews": state.get("llm_reviews", 0) + (1 if paid_call else 0),
                 "triage_calls": state.get("triage_calls", 0),
                 "last_comment_id": seen_up_to if seen_up_to is not None else (
                     state.get("last_comment_id", 0) if state else max([c["id"] for c in comments], default=0))}
    if maintainer_override or state.get("repeat_cleared"):
        state_out["repeat_cleared"] = True
    if state.get("edited_digests"):
        state_out["edited_digests"] = state["edited_digests"]
    result = apply_issue(gh, issue, action, state_out, additions_out=additions_out,
                         maintainer_forced=maintainer_override,
                         read_comment_id=max([c["id"] for c in comments], default=0))
    return {"pr": n, "kind": "issue", "trigger": reason, "result": result, "gate": action.gate,
            "reason": action.public_reason, "note": action.note, "confidence": review.get("confidence"),
            "model_decision": review.get("decision"), "usage": usage}


def handle_comments(gh: GitHub, item: dict, lint_dir: str | None, is_issue: bool = False,
                    additions_out: list[dict] | None = None, edited_comment: dict | None = None) -> dict:
    """Unified comment triage for BOTH PRs and Issues (handles created AND edited comments)."""
    n = item["number"]
    comments = issue_comments(gh, n)
    state = bot_state(comments)
    labels = {l["name"] for l in item.get("labels", []) if isinstance(l, dict)}
    if "pr-bot:health" in labels:
        return {"pr": n, "result": "skipped (health issue)"}
    since = state.get("last_comment_id", 0)
    edited_digests = dict(state.get("edited_digests") or {})

    new_human = [c for c in comments if c["id"] > since and not _is_any_bot(c.get("user"))]
    # Also include an edited comment whose revision digest was not yet processed
    if edited_comment and not _is_any_bot(edited_comment.get("user")):
        ecid = edited_comment.get("id")
        edig = _comment_digest(edited_comment.get("body", ""))
        if ecid and ecid <= since and edited_digests.get(str(ecid)) != edig:
            edited_digests[str(ecid)] = edig
            live_ec = next((c for c in comments if c["id"] == ecid), edited_comment)
            new_human.append(live_ec)
        elif ecid and ecid > since:
            edited_digests[str(ecid)] = edig

    # Keep edited_digests bounded to latest 15 entries
    if len(edited_digests) > 15:
        for old_k in list(edited_digests)[:-15]:
            edited_digests.pop(old_k, None)

    top = max([c["id"] for c in comments], default=0)

    owner_cmds = [c for c in new_human if (c.get("user") or {}).get("login") == OWNER and "/bot review" in c.get("body", "")]
    if owner_cmds:
        if is_issue:
            return handle_issue_review(gh, item, "maintainer asked for a re-review", force=True, seen_up_to=top,
                                       skip_repeat=True, maintainer_override=True, additions_out=additions_out)
        return handle_review(gh, item, lint_dir, "maintainer asked for a re-review", force=True, seen_up_to=top,
                             skip_repeat=True, maintainer_override=True)

    if "needs-maintainer" in labels:
        return {"pr": n, "result": "waiting for maintainer"}

    author_user = item.get("user") or {}
    author_login = author_user.get("login") or ""
    bot_authored = _is_any_bot(author_user)
    others = [c for c in new_human if (c.get("user") or {}).get("login") not in (author_login, OWNER)]
    author_new = [c for c in new_human if (c.get("user") or {}).get("login") == author_login]

    # Third-party takedown/abuse/legal/security/complaint report always escalates with zero LLM call
    if any(ALERT.search(c.get("body", "")) for c in others):
        escalate(gh, item, Action("escalate", "a third party reported a removal, abuse, legal, or security concern",
                                  gate="third-party alert"),
                 {**state, "v": 2, "last_comment_id": top, "edited_digests": edited_digests}, is_issue=is_issue)
        return {"pr": n, "result": "escalated (third-party report)"}

    # On bot-authored items (e.g. andonos[bot] Issue #103), allow human follow-up clarification/complaints to be triaged!
    human_for_bot_item = bool(bot_authored and not author_new and others)
    active_comments = others if human_for_bot_item else author_new
    active_author = (active_comments[-1].get("user") or {}).get("login", "") if active_comments else author_login

    if not state:
        if not active_comments:
            return {"pr": n, "result": "no bot history"}
        if item.get("state") == "closed":
            # Ignore comments already answered by Serg (an OWNER comment posted after the latest contributor comment)
            owner_last = max([c["id"] for c in comments if (c.get("user") or {}).get("login") == OWNER], default=0)
            after_owner = [c for c in active_comments if c["id"] > owner_last]
            if not after_owner:
                return {"pr": n, "result": "no new comments after maintainer"}
            # Skip comments this bot already acknowledged with +1 so the 7-day closed sweep doesn't re-triage daily
            latest_c = after_owner[-1]
            if not edited_comment and _bot_already_reacted_plus_one(gh, latest_c):
                return {"pr": n, "result": "no new comments (already acknowledged)"}
            if any(ALERT.search(c.get("body", "")) for c in after_owner):
                escalate(gh, item, Action("escalate", "the contributor replied on a closed submission with a concern",
                                          gate="pre-bot closed comment"),
                         {"v": 2, "last_comment_id": top}, is_issue=is_issue)
                return {"pr": n, "result": "escalated (pre-bot closed item)"}
            from .llm import triage_comment
            summary = {"title": item.get("title", ""), "state": item.get("state", ""), "author": author_login,
                       "merged": bool(item.get("merged_at")), "kind": "issue" if is_issue else "pr"}
            joined = {"author": active_author, "body": "\n\n---\n\n".join(c.get("body", "") for c in after_owner)[:6000]}
            after_ids = {c["id"] for c in after_owner}
            prior = [c for c in comments if c["id"] not in after_ids]
            try:
                tri, _ = triage_comment(summary, conversation_text(prior)[-10:], joined, {})
            except Exception:
                escalate(gh, item, Action("escalate", "the contributor replied on a previously closed submission",
                                          gate="pre-bot closed comment"),
                         {"v": 2, "last_comment_id": top}, is_issue=is_issue)
                return {"pr": n, "result": "escalated (pre-bot closed item)"}
            if not tri.get("needs_maintainer") and tri["intent"] in ("acknowledgement", "spam", "withdrawal"):
                if tri["intent"] == "acknowledgement":
                    try:
                        gh.write("POST", gh.r(f"/issues/comments/{latest_c['id']}/reactions"), {"content": "+1"})
                    except GitHubError:
                        pass
                return {"pr": n, "result": f"no reply ({tri['intent']})"}
            escalate(gh, item, Action("escalate", "the contributor asked for clarification or follow-up on a closed submission",
                                      gate="pre-bot closed follow-up"),
                     {"v": 2, "last_comment_id": top}, is_issue=is_issue)
            return {"pr": n, "result": "escalated (pre-bot closed item)"}
        if is_issue:
            return handle_issue_review(gh, item, "comment before bot review", seen_up_to=top,
                                       additions_out=additions_out)
        return handle_review(gh, item, lint_dir, "comment before bot review", seen_up_to=top)

    if not active_comments:
        if others:
            save_state(gh, comments, {**state, "last_comment_id": top, "edited_digests": edited_digests})
        return {"pr": n, "result": "no new comments from the author"}

    is_merged = bool(item.get("merged_at")) or state.get("decision") in ("merge", "add_entry")
    if is_merged and any(ALERT.search(c.get("body", "")) for c in active_comments):
        escalate(gh, item, Action("escalate", "the contributor raised a concern about the merged entry",
                                  gate="merged item concern"),
                 {**state, "v": 2, "last_comment_id": top, "edited_digests": edited_digests}, is_issue=is_issue)
        return {"pr": n, "result": "escalated (merged item concern)"}

    joined_body = "\n\n---\n\n".join(c.get("body", "") for c in active_comments)[:6000]
    latest = active_comments[-1]
    base_state = {**state, "v": 2, "last_comment_id": top, "triage_calls": state.get("triage_calls", 0) + 1}
    if edited_digests:
        base_state["edited_digests"] = edited_digests

    # Zero-cost deterministic fast path for trivial thanks (never burns paid calls or trips triage cap!)
    if _TRIVIAL_THANKS_RE.match(joined_body):
        try:
            gh.write("POST", gh.r(f"/issues/comments/{latest['id']}/reactions"), {"content": "+1"})
        except GitHubError:
            pass
        save_state(gh, comments, {**base_state, "triage_calls": state.get("triage_calls", 0)})
        return {"pr": n, "trigger": "comment", "intent": "acknowledgement", "result": "no reply (acknowledgement)"}

    # Enforce triage cap BEFORE making a paid LLM call!
    if state.get("triage_calls", 0) >= MAX_TRIAGE_CALLS:
        escalate(gh, item, Action("escalate", "the conversation needs the maintainer", gate="triage cap"),
                 {**base_state, "triage_calls": 0}, is_issue=is_issue)
        return {"pr": n, "result": "escalated (triage cap)"}

    from .llm import triage_comment
    summary = {"title": item.get("title", ""), "state": item.get("state", ""), "author": author_login,
               "merged": is_merged, "kind": "issue" if is_issue else "pr",
               "commenter_is_author": not human_for_bot_item}
    joined = {"author": active_author, "body": joined_body}
    new_ids = {c["id"] for c in active_comments}
    prior = [c for c in comments if c["id"] not in new_ids]

    try:
        tri, usage = triage_comment(summary, conversation_text(prior)[-12:], joined, state)
    except Exception:
        escalate(gh, item, Action("escalate", "the contributor's reply could not be triaged automatically",
                                  gate="triage failed"),
                 {**state, "v": 2, "last_comment_id": top, "edited_digests": edited_digests}, is_issue=is_issue)
        return {"pr": n, "result": "escalated (triage failed)"}

    intent = tri["intent"]
    out = {"pr": n, "trigger": "comment", "intent": intent, "usage": usage}

    # Check explicit needs_maintainer / clarification / complaint FIRST (never let quiet intents override!)
    if intent in ("clarification", "complaint") or tri.get("needs_maintainer"):
        pub = ("a contributor asked for clarification about the decision"
               if intent == "clarification" else "a contributor raised a complaint or asked for the maintainer")
        escalate(gh, item, Action("escalate", pub, gate=f"comment {intent}"), base_state, is_issue=is_issue)
        return {**out, "result": "escalated"}

    # Quiet intents checked after needs_maintainer
    if intent == "fix_pushed" and not is_issue and not human_for_bot_item:
        if item.get("state") == "closed":
            # GitHub freezes head.sha on closed PRs; check live fork branch tip if available
            head = item.get("head") or {}
            head_repo = (head.get("repo") or {}).get("full_name")
            head_ref = head.get("ref")
            live_sha = head.get("sha")
            if head_repo and head_ref:
                try:
                    live_sha = (gh.get(f"/repos/{head_repo}/commits/{head_ref}") or {}).get("sha") or live_sha
                except GitHubError:
                    pass
            if live_sha and live_sha != state.get("sha"):
                res = handle_review(gh, item, lint_dir, "fix pushed on closed PR", force=True, seen_up_to=top,
                                    skip_repeat=not bool(state.get("flood_of")))
                return {**out, **res}
        save_state(gh, comments, base_state)
        return {**out, "result": "no reply (fix_pushed)"}

    if intent in ("acknowledgement", "spam"):
        if intent == "acknowledgement":
            try:
                gh.write("POST", gh.r(f"/issues/comments/{latest['id']}/reactions"), {"content": "+1"})
            except GitHubError:
                pass
        save_state(gh, comments, base_state)
        return {**out, "result": f"no reply ({intent})"}

    if intent == "withdrawal":
        if not human_for_bot_item and item.get("state") == "open":
            comment(gh, n, C.withdrawn({**settled(base_state), "decision": "withdrawn"}, author_login,
                                       item_kind="issue" if is_issue else "PR"))
            if is_issue:
                gh.write("PATCH", gh.r(f"/issues/{n}"), {"state": "closed", "state_reason": "not_planned"})
            else:
                gh.write("PATCH", gh.r(f"/pulls/{n}"), {"state": "closed"})
        else:
            save_state(gh, comments, base_state)
        return {**out, "result": "closed (withdrawn)" if (not human_for_bot_item and item.get("state") == "open") else "no reply (withdrawal)"}

    if is_merged:
        save_state(gh, comments, base_state)
        return {**out, "result": "already merged"}

    is_declined = state.get("decision") == "decline" or (item.get("state") == "closed" and not is_merged)

    if (tri.get("rereview") or intent == "new_evidence") and not human_for_bot_item:
        if state.get("flood_of"):
            # Flood-closed repeat submission cannot bypass repeat gate via comment re-review!
            escalate(gh, item, Action("escalate", "a contributor followed up on a repeat submission",
                                      gate="repeat follow-up"), base_state, is_issue=is_issue)
            return {**out, "result": "escalated"}
        if state.get("rereviews", 0) >= MAX_REREVIEWS:
            escalate(gh, item, Action("escalate", "the contributor provided additional evidence after a prior re-review",
                                      gate="rereview cap"), base_state, is_issue=is_issue)
            return {**out, "result": "escalated"}
        if is_issue:
            res = handle_issue_review(gh, item, "new evidence in comments", force=True, seen_up_to=top,
                                      skip_repeat=True, additions_out=additions_out,
                                      escalate_on_repeat_decline=is_declined)
        else:
            res = handle_review(gh, item, lint_dir, "new evidence in comments", force=True, seen_up_to=top,
                                skip_repeat=True, escalate_on_repeat_decline=is_declined)
        return {**out, **res}

    if is_declined or human_for_bot_item:
        escalate(gh, item, Action("escalate", "a contributor asked for clarification after a decline",
                                  gate="post-decline clarification"), base_state, is_issue=is_issue)
        return {**out, "result": "escalated"}

    bot_replies = sum(1 for c in comments if _is_self_bot(c.get("user"))
                      and (C.read_state(c.get("body", "")) or {}).get("decision") == "reply")
    if not is_issue and intent == "technical_question" and tri.get("reply") and bot_replies < MAX_TRIAGE_REPLIES:
        kept = base_state if merge_pending(state, item) else settled(base_state)
        comment(gh, n, C.reply(tri["reply"], {**kept, "decision": "reply"}))
        return {**out, "result": "replied"}

    escalate(gh, item, Action("escalate", "the conversation needs the maintainer's clarification",
                              gate="comment escalation"), base_state, is_issue=is_issue)
    return {**out, "result": "escalated"}


def handle_stale(gh: GitHub, pr: dict) -> dict | None:
    labels = {l["name"] for l in pr.get("labels", []) if isinstance(l, dict)}
    if not labels & {"pr-bot:changes-requested", "pr-bot:approved-needs-rebase"}:
        return None
    updated = parse_ts(pr["updated_at"])
    if now() - updated < timedelta(days=STALE_DAYS):
        return None
    comments = issue_comments(gh, pr["number"])
    state = bot_state(comments)
    # Never stale-close a PR whose head SHA changed since the last reviewed commit
    if state.get("sha") and pr.get("head", {}).get("sha") != state.get("sha"):
        return None
    if merge_pending(state, pr):
        escalate(gh, pr, Action("escalate", "the entry is approved, but GitHub refused the bot's merge and the "
                                "branch was not updated", gate="stale refused merge"),
                 {**state, "v": 2}, is_issue=False)
        return {"pr": pr["number"], "result": "escalated (merge refused for two weeks)"}
    st = {**settled(state), "decision": "stale-closed"}
    comment(gh, pr["number"], C.stale_closed(st))
    set_bot_label(gh, pr, "pr-bot:declined")
    gh.write("PATCH", gh.r(f"/pulls/{pr['number']}"), {"state": "closed"})
    return {"pr": pr["number"], "result": "closed (stale)"}


def list_all_items(gh: GitHub) -> list[dict]:
    global _ALL_ITEMS_CACHE
    if _ALL_ITEMS_CACHE is None:
        _ALL_ITEMS_CACHE = gh.paginate(gh.r("/issues"), max_pages=10, state="all")
    return _ALL_ITEMS_CACHE


list_prs = list_all_items


# -- Option A: content-bound atomic issue-apply --------------------------------------------

def apply_issue_additions(gh: GitHub, additions_file: str, lint_dir: str) -> list[dict]:
    """Commit content-bound lint-verified issue additions to main (or fall back to Option B invited-pr)."""
    p = Path(additions_file)
    if not p.exists():
        return []
    additions = json.loads(p.read_text(encoding="utf-8"))
    results: list[dict] = []
    ensure_labels(gh)
    for item in additions:
        n = item["number"]
        author = item.get("author", "")
        section = item["section"]
        line = item["line"]
        reason = item.get("reason", "")
        expected_state = item.get("expected_state", "open")
        maintainer_forced = bool(item.get("maintainer_forced"))
        st_base = item.get("state") or {"v": 2, "digest": item.get("digest")}
        try:
            live = gh.get(gh.r(f"/issues/{n}"))
            live_labels = {l["name"] for l in live.get("labels", []) if isinstance(l, dict)}
            if live.get("state") != expected_state:
                results.append({"pr": n, "kind": "issue", "result": "skipped (issue state changed)"})
                continue
            if "needs-maintainer" in live_labels and not maintainer_forced:
                results.append({"pr": n, "kind": "issue", "result": "skipped (waiting for maintainer)"})
                continue
            if digest(live) != item.get("digest"):
                results.append({"pr": n, "kind": "issue", "result": "skipped (issue edited during run)"})
                continue
            comments = issue_comments(gh, n)
            read_cid = item.get("read_comment_id", st_base.get("last_comment_id", 0))
            if any(c["id"] > read_cid and not _is_self_bot(c.get("user")) for c in comments):
                results.append({"pr": n, "kind": "issue", "result": "skipped (new comments during run)"})
                continue

            lint_file = Path(lint_dir) / f"lint-issue-{n}.json"
            lint_res = json.loads(lint_file.read_text(encoding="utf-8")) if lint_file.exists() else {"ok": False, "summary": "lint result missing"}
            if not lint_res.get("ok"):
                st_inv = {**settled(st_base), "decision": "invited-pr", "digest": item.get("digest"),
                          "at": now().strftime("%Y-%m-%dT%H:%M:%SZ")}
                comment(gh, n, C.issue_invited_pr(reason, section, line, st_inv, author))
                set_bot_label(gh, live, None)
                gh.write("PATCH", gh.r(f"/issues/{n}"), {"state": "closed", "state_reason": "completed"})
                results.append({"pr": n, "kind": "issue", "result": "invited-pr (lint fallback)",
                                "reason": lint_res.get("summary", "")})
                continue

            # Content-bound check: verify live main README matches the exact blob SHA & candidate SHA-256 that passed lint!
            content_obj = gh.get(gh.r("/contents/README.md"), ref="main")
            fresh_readme = base64.b64decode(content_obj["content"]).decode("utf-8", "replace")
            candidate = insert_entry_into_readme(fresh_readme, section, line)
            if candidate is None:
                # Check if an identical entry landed concurrently -> decline cleanly as duplicate
                from .readme import Entry
                url = item.get("url") or ""
                dups = find_duplicates([Entry(item.get("name", ""), url, "", section, 0, line)], parse_readme(fresh_readme))
                if dups:
                    st_dup = {**settled(st_base), "decision": "decline", "digest": item.get("digest"),
                              "at": now().strftime("%Y-%m-%dT%H:%M:%SZ")}
                    comment(gh, n, C.issue_declined_duplicate(dups[0][1].name, dups[0][1].section, st_dup, author))
                    set_bot_label(gh, live, "pr-bot:declined")
                    gh.write("PATCH", gh.r(f"/issues/{n}"), {"state": "closed", "state_reason": "not_planned"})
                    results.append({"pr": n, "kind": "issue", "result": "declined (already added concurrently)"})
                else:
                    st_inv = {**settled(st_base), "decision": "invited-pr", "digest": item.get("digest"),
                              "at": now().strftime("%Y-%m-%dT%H:%M:%SZ")}
                    comment(gh, n, C.issue_invited_pr(reason, section, line, st_inv, author))
                    set_bot_label(gh, live, None)
                    gh.write("PATCH", gh.r(f"/issues/{n}"), {"state": "closed", "state_reason": "completed"})
                    results.append({"pr": n, "kind": "issue", "result": "invited-pr (README structure changed)"})
                continue

            cand_hash = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
            expected_blob = lint_res.get("base_blob_sha") or ""
            expected_cand = lint_res.get("candidate_sha256") or ""
            # Fail closed: BOTH hashes must be non-empty AND match the live main README byte-for-byte!
            if not expected_blob or content_obj.get("sha") != expected_blob or not expected_cand or cand_hash != expected_cand:
                if maintainer_forced:
                    # Clear needs-maintainer if owner-forced addition was deferred so next sweep retries
                    set_bot_label(gh, live, None)
                results.append({"pr": n, "kind": "issue", "result": "deferred (README changed or missing lint hash; will retry)"})
                continue

            safe_name = re.sub(r"[\r\n\x00-\x1f]+", " ", item.get("name") or "entry").strip()[:80] or "entry"
            payload = {
                "message": f"Add {safe_name} (#{n})",
                "content": base64.b64encode(candidate.encode("utf-8")).decode("ascii"),
                "sha": content_obj["sha"],
                "branch": "main",
            }
            try:
                resp = gh.write("PUT", gh.r("/contents/README.md"), payload) or {}
            except GitHubError as e:
                if e.status == 409:
                    # main advanced right at commit time: defer to next sweep for fresh lint rather than committing unlinted!
                    results.append({"pr": n, "kind": "issue", "result": "deferred (409 conflict; will re-lint)"})
                    continue
                raise

            commit = resp.get("commit") or {}
            commit_sha = commit.get("sha") or ""
            commit_url = commit.get("html_url") or (f"https://github.com/{gh.repo}/commit/{commit_sha}" if commit_sha else "")
            pages_ok = dispatch_pages(gh)
            st_done = {**settled(st_base), "decision": "add_entry", "digest": item.get("digest"),
                       "commit": commit_sha[:12], "pages_dispatched": pages_ok,
                       "at": now().strftime("%Y-%m-%dT%H:%M:%SZ")}
            comment(gh, n, C.issue_added(reason, commit_sha, commit_url, st_done, author))
            set_bot_label(gh, live, "pr-bot:merged")
            gh.write("PATCH", gh.r(f"/issues/{n}"), {"state": "closed", "state_reason": "completed"})
            results.append({"pr": n, "kind": "issue", "result": "added", "reason": reason})
        except Exception as e:
            results.append(on_error(gh, {"number": n}, e))
    return results


# -- event plumbing ------------------------------------------------------------------------

def _parse_dispatch_numbers(dispatch_prs: str) -> list[int]:
    tokens = [t for t in dispatch_prs.replace(" ", "").split(",") if t]
    nums: list[int] = []
    for t in tokens:
        if not t.isdigit() or int(t) <= 0:
            raise ValueError(f"Invalid PR/Issue number in dispatch input: {t!r}")
        nums.append(int(t))
    return nums


def plan(event_name: str, event: dict, dispatch_prs: str = "") -> dict:
    """Route GitHub Actions events into PR and Issue lists + whether PR awesome-lint is needed."""
    empty = {"prs": [], "issues": [], "run": "false", "needs_pr_lint": "false"}
    if event_name == "pull_request_target":
        pr = event["pull_request"]
        action = event.get("action")
        if _is_self_bot(event.get("sender")) or _is_self_bot(pr.get("user")):
            return empty
        if action == "edited" and pr.get("state") != "open":
            return empty
        return {"prs": [pr["number"]], "issues": [], "run": "true", "needs_pr_lint": "true"}

    if event_name == "issues":
        issue = event["issue"]
        action = event.get("action")
        labels = {l["name"] for l in issue.get("labels", []) if isinstance(l, dict)}
        if _is_self_bot(event.get("sender")) or _is_self_bot(issue.get("user")) or "pr-bot:health" in labels:
            return empty
        if action == "edited" and issue.get("state") != "open":
            return empty
        return {"prs": [], "issues": [issue["number"]], "run": "true", "needs_pr_lint": "false"}

    if event_name == "issue_comment":
        issue = event.get("issue") or {}
        user = (event.get("comment") or {}).get("user") or {}
        labels = {l["name"] for l in issue.get("labels", []) if isinstance(l, dict)}
        if _is_any_bot(user) or "pr-bot:health" in labels:
            return empty
        if "pull_request" in issue:
            return {"prs": [issue["number"]], "issues": [], "run": "true", "needs_pr_lint": "true"}
        return {"prs": [], "issues": [issue["number"]], "run": "true", "needs_pr_lint": "false"}

    if event_name in ("workflow_dispatch", "schedule"):
        raw = (dispatch_prs or "").strip()
        if raw == "selftest":
            return {"prs": [], "issues": [], "run": "true", "needs_pr_lint": "false"}
        if raw and raw not in ("open", "all-open"):
            nums = _parse_dispatch_numbers(raw)
            return {"prs": nums, "issues": [], "run": "true", "needs_pr_lint": "true"}
        return {"prs": [], "issues": [], "run": "true", "needs_pr_lint": "true"}

    return empty


def selftest_escalation(gh: GitHub) -> list[dict]:
    """Prove the escalation path end to end using the exact production assign-then-comment sequence."""
    issue = gh.write("POST", gh.r("/issues"), {
        "title": "PR review bot: escalation self-test",
        "body": "Self-test of the escalation path: the bot assigns the maintainer and posts the escalation "
                "marker, which must arrive unread and starred in Gmail. This issue closes itself." + C.FOOTER})
    if not issue:
        return [{"pr": "selftest", "result": "dry-run"}]
    n = issue["number"]
    gh.write("POST", gh.r(f"/issues/{n}/assignees"), {"assignees": [OWNER]})
    comment(gh, n, f"@{OWNER} escalation self-test: this email should be unread and starred "
                   f"({C.ESCALATION_MARKER})." + C.FOOTER)
    time.sleep(20)
    gh.write("PATCH", gh.r(f"/issues/{n}"), {"state": "closed", "state_reason": "completed"})
    return [{"pr": f"issue #{n}", "result": "self-test sent"}]


def _run_issue_event(gh: GitHub, issue: dict, event_name: str, event: dict,
                     additions_out: list[dict] | None) -> dict:
    n = issue["number"]
    if event_name == "issue_comment":
        edited_c = event.get("comment") if event.get("action") == "edited" else None
        return handle_comments(gh, issue, None, is_issue=True, additions_out=additions_out, edited_comment=edited_c)
    if event_name == "issues" and event.get("action") == "reopened":
        sender = event.get("sender") or {}
        labels = {l["name"] for l in issue.get("labels", []) if isinstance(l, dict)}
        if (sender.get("login") or "") == OWNER:
            set_bot_label(gh, issue, "needs-maintainer")
            return {"pr": n, "kind": "issue", "result": "reopened by the maintainer; left to him"}
        if "needs-maintainer" in labels:
            return {"pr": n, "kind": "issue", "result": "waiting for maintainer"}
        comments = issue_comments(gh, n)
        state = bot_state(comments)
        if _is_any_bot(sender) and state.get("decision") == "decline":
            reopens = state.get("bot_reopens", 0) + 1
            save_state(gh, comments, {**state, "bot_reopens": reopens})
            gh.write("PATCH", gh.r(f"/issues/{n}"), {"state": "closed", "state_reason": "not_planned"})
            if reopens >= MAX_BOT_REOPENS:
                try:
                    gh.write("PUT", gh.r(f"/issues/{n}/lock"), {"lock_reason": "spam"})
                except GitHubError:
                    pass
            return {"pr": n, "kind": "issue", "result": "re-closed (bot reopened declined issue)"}
        if state.get("decision") == "decline":
            escalate(gh, issue, Action("escalate", "the contributor reopened a declined issue",
                                       gate="reopened declined issue"),
                     {**state, "v": 2}, is_issue=True)
            return {"pr": n, "kind": "issue", "result": "escalated (reopened declined issue)"}
        return handle_issue_review(gh, issue, "reopened", force=True, additions_out=additions_out)
    return handle_issue_review(gh, issue, event_name, additions_out=additions_out)


def run(gh: GitHub, event_name: str, event: dict, prs: list[int], lint_dir: str | None,
        issues: list[int] | None = None, additions_out: list[dict] | None = None) -> list[dict]:
    _reset_run_state()
    if event_name == "workflow_dispatch" and os.environ.get("PR_BOT_DISPATCH_PRS", "").strip() == "selftest":
        return selftest_escalation(gh)
    ensure_labels(gh)
    results = []
    issues = issues or []

    # Full backstop sweep (daily schedule or empty workflow_dispatch)
    if event_name in ("workflow_dispatch", "schedule") and not prs and not issues:
        open_prs = gh.paginate(gh.r("/pulls"), max_pages=5, state="open", sort="created", direction="asc")
        for pr in open_prs:
            try:
                results.append(handle_stale(gh, pr) or review_and_catch_up(gh, pr, lint_dir, event_name))
            except Exception as e:
                results.append(on_error(gh, pr, e))

        open_issues = [i for i in gh.paginate(gh.r("/issues"), max_pages=5, state="open", sort="created", direction="asc")
                       if "pull_request" not in i]
        for iss in open_issues:
            labels = {l["name"] for l in iss.get("labels", []) if isinstance(l, dict)}
            if "pr-bot:health" in labels or _is_self_bot(iss.get("user")):
                continue
            try:
                results.append(issue_review_and_catch_up(gh, iss, event_name, additions_out))
            except Exception as e:
                results.append(on_error(gh, iss, e))

        # Catch missed comments on recently updated closed PRs & Issues (paginated with `since`)
        cutoff_iso = (now() - timedelta(days=CLOSED_SWEEP_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recent_closed = gh.paginate(gh.r("/issues"), max_pages=3, state="closed", since=cutoff_iso,
                                    sort="updated", direction="desc")
        for item in recent_closed:
            labels = {l["name"] for l in item.get("labels", []) if isinstance(l, dict)}
            if "pr-bot:health" in labels or "needs-maintainer" in labels or _is_self_bot(item.get("user")):
                continue
            try:
                if "pull_request" in item:
                    pr_obj = gh.get(gh.r(f"/pulls/{item['number']}"))
                    cres = handle_comments(gh, pr_obj, lint_dir, is_issue=False)
                else:
                    cres = handle_comments(gh, item, None, is_issue=True, additions_out=additions_out)
                if not str(cres.get("result", "")).startswith(("no new comments", "no bot history", "already merged", "waiting")):
                    results.append(cres)
            except Exception as e:
                results.append(on_error(gh, item, e))
        return results

    # Explicit PRs (or mixed numbers from workflow_dispatch)
    for n in prs:
        try:
            if event_name == "workflow_dispatch":
                item = gh.get(gh.r(f"/issues/{n}"))
                if "pull_request" not in item:
                    results.append(_run_issue_event(gh, item, event_name, event, additions_out))
                    continue
            pr = gh.get(gh.r(f"/pulls/{n}"))
            if event_name == "issue_comment":
                edited_c = event.get("comment") if event.get("action") == "edited" else None
                results.append(handle_comments(gh, pr, lint_dir, is_issue=False, edited_comment=edited_c))
            elif event_name == "pull_request_target" and event.get("action") == "reopened":
                sender = event.get("sender") or {}
                labels = {l["name"] for l in pr.get("labels", []) if isinstance(l, dict)}
                if (sender.get("login") or "") == OWNER:
                    set_bot_label(gh, pr, "needs-maintainer")
                    results.append({"pr": n, "result": "reopened by the maintainer; left to him"})
                elif "needs-maintainer" in labels:
                    results.append({"pr": n, "result": "waiting for maintainer"})
                else:
                    comments = issue_comments(gh, n)
                    state = bot_state(comments)
                    if state.get("decision") == "decline":
                        escalate(gh, pr, Action("escalate", "the contributor reopened a declined PR",
                                                gate="reopened declined pr"),
                                 {**state, "v": 2}, is_issue=False)
                        results.append({"pr": n, "result": "escalated (reopened declined PR)"})
                    else:
                        results.append(handle_review(gh, pr, lint_dir, "reopened", force=True))
            else:
                results.append(handle_review(gh, pr, lint_dir, event_name))
        except Exception as e:
            results.append(on_error(gh, {"number": n}, e))

    # Explicit Issues
    for n in issues:
        try:
            issue = gh.get(gh.r(f"/issues/{n}"))
            results.append(_run_issue_event(gh, issue, event_name, event, additions_out))
        except Exception as e:
            results.append(on_error(gh, {"number": n}, e))

    return results


def review_and_catch_up(gh: GitHub, pr: dict, lint_dir: str | None, event_name: str) -> dict:
    res = handle_review(gh, pr, lint_dir, event_name)
    if str(res.get("result", "")).startswith(("already reviewed", "waiting", "escalated (review cap)")):
        cres = handle_comments(gh, pr, lint_dir, is_issue=False)
        if not str(cres.get("result", "")).startswith(("no new comments", "no bot history")):
            res = cres
    return res


def issue_review_and_catch_up(gh: GitHub, issue: dict, event_name: str,
                              additions_out: list[dict] | None) -> dict:
    res = handle_issue_review(gh, issue, event_name, additions_out=additions_out)
    if str(res.get("result", "")).startswith(("already reviewed", "waiting", "escalated (review cap)")):
        cres = handle_comments(gh, issue, None, is_issue=True, additions_out=additions_out)
        if not str(cres.get("result", "")).startswith(("no new comments", "no bot history")):
            res = cres
    return res


def on_error(gh: GitHub, item: dict, err: Exception) -> dict:
    traceback.print_exc()
    try:
        gh.write("POST", gh.r(f"/issues/{item['number']}/labels"), {"labels": ["pr-bot:error"]})
    except Exception:
        pass
    return {"pr": item["number"], "result": "error", "error": f"{type(err).__name__}: {err}"[:500]}


def report_failures(gh: GitHub, results: list[dict]) -> None:
    errors = [r for r in results if r.get("result") == "error"]
    if not errors or gh.dry_run:
        return
    open_issues = [i for i in gh.get(gh.r("/issues"), state="open", labels="pr-bot:health", per_page=10) or []
                   if "pull_request" not in i]
    if open_issues:
        return
    # Keep raw exception details out of public issues; link to the Actions run for diagnostics
    summary_items = "\n".join(f"- #{r['pr']}: `{r['error'].split(':', 1)[0]}`" for r in errors)
    body = (f"The PR review bot encountered an error on:\n\n{summary_items}\n\n"
            f"Run: {os.environ.get('GITHUB_SERVER_URL', '')}/{gh.repo}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}\n\n"
            f"It retries daily; close this issue once fixed ({C.ESCALATION_MARKER})." + C.FOOTER)
    issue = gh.write("POST", gh.r("/issues"), {"title": "PR review bot needs attention", "body": body,
                                               "labels": ["pr-bot:health"], "assignees": [OWNER]})
    log(f"opened failure issue: {(issue or {}).get('html_url')}")


def summarize(results: list[dict]) -> None:
    lines = ["| Item | result | gate / intent | reason |", "|---|---|---|---|"]
    for r in results:
        why = (r.get("reason") or r.get("note") or r.get("error") or "").replace("|", "/").replace("\n", " ")[:200]
        lines.append(f"| #{r.get('pr')} | {r.get('result')} | {r.get('gate') or r.get('intent') or ''} | {why} |")
    text = "\n".join(lines)
    log(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write("## PR & Issue review bot\n\n" + text + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan")
    p_run = sub.add_parser("run")
    p_run.add_argument("--prs", default="[]")
    p_run.add_argument("--issues", default="[]")
    p_run.add_argument("--lint-dir", default=os.environ.get("PR_BOT_LINT_DIR"))
    p_run.add_argument("--issue-additions-out", default=os.environ.get("PR_BOT_ISSUE_ADDITIONS_OUT"))
    p_prl = sub.add_parser("pr-lint")
    p_prl.add_argument("--prs", default="[]")
    p_prl.add_argument("--out-dir", required=True)
    p_prl.add_argument("--repo-dir", default=".")
    p_il = sub.add_parser("issue-lint")
    p_il.add_argument("--additions", required=True)
    p_il.add_argument("--out-dir", required=True)
    p_il.add_argument("--repo-dir", default=".")
    p_apply = sub.add_parser("issue-apply")
    p_apply.add_argument("--additions", required=True)
    p_apply.add_argument("--lint-dir", required=True)
    p_rev = sub.add_parser("review")
    p_rev.add_argument("numbers", nargs="+", type=int)
    p_rev.add_argument("--lint-dir")
    p_rev.add_argument("--no-llm", action="store_true")
    p_bt = sub.add_parser("backtest")
    p_bt.add_argument("numbers", nargs="+", type=int)
    p_bt.add_argument("--out", default="backtest.jsonl")
    p_bt.add_argument("--no-llm", action="store_true")
    args = ap.parse_args(argv)

    dry = os.environ.get("PR_BOT_DRY_RUN", "").lower() in ("1", "true", "yes")
    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    event = {}
    if os.environ.get("GITHUB_EVENT_PATH") and Path(os.environ["GITHUB_EVENT_PATH"]).exists():
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())

    if args.cmd == "plan":
        routed = plan(event_name, event, os.environ.get("PR_BOT_DISPATCH_PRS", ""))
        out = {
            "prs": json.dumps(routed["prs"]),
            "issues": json.dumps(routed["issues"]),
            "run": routed["run"],
            "needs_pr_lint": routed["needs_pr_lint"],
        }
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                for k, v in out.items():
                    f.write(f"{k}={v}\n")
        log(json.dumps(out))
        return 0

    if args.cmd == "pr-lint":
        res = lint_pr_readmes(json.loads(args.prs), args.out_dir, args.repo_dir)
        log(json.dumps(res, indent=1))
        return 0

    if args.cmd == "issue-lint":
        res = lint_issue_additions(args.additions, args.out_dir, args.repo_dir)
        log(json.dumps(res, indent=1))
        return 0

    if args.cmd == "run":
        gh = GitHub(dry_run=dry)
        additions_out: list[dict] = []
        results = run(gh, event_name, event, json.loads(args.prs), args.lint_dir,
                      issues=json.loads(args.issues), additions_out=additions_out)
        if args.issue_additions_out and additions_out and not dry:
            out_p = Path(args.issue_additions_out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(additions_out, indent=1))
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write(f"has_issue_additions={'true' if (additions_out and not dry) else 'false'}\n")
        summarize(results)
        if dry:
            log(json.dumps(gh.writes, indent=1)[:20000])
            if additions_out:
                log("DRY-RUN ISSUE ADDITIONS:\n" + json.dumps(additions_out, indent=1))
        report_failures(gh, results)
        return 0

    if args.cmd == "issue-apply":
        gh = GitHub(dry_run=dry)
        results = apply_issue_additions(gh, args.additions, args.lint_dir)
        summarize(results)
        report_failures(gh, results)
        return 0

    if args.cmd == "review":
        gh = GitHub(dry_run=True)
        for n in args.numbers:
            item = gh.get(gh.r(f"/issues/{n}"))
            if "pull_request" in item:
                pr = gh.get(gh.r(f"/pulls/{n}"))
                action, ev, review, usage = review_pr(gh, pr, args.lint_dir, use_llm=not args.no_llm,
                                                      all_prs=list_all_items(gh))
                log(json.dumps({"pr": n, "action": action.__dict__, "review": review, "usage": usage,
                                "repos": ev["repos"], "hard": ev["hard_findings"],
                                "author_prior": ev["author_prior_prs"], "related_prior": ev["related_prior_prs"]},
                               indent=1, default=str))
            else:
                action, ev, review, usage = review_issue_item(gh, item, use_llm=not args.no_llm,
                                                              all_items=list_all_items(gh))
                log(json.dumps({"issue": n, "action": action.__dict__, "review": review, "usage": usage,
                                "repos": ev["repos"], "hard": ev["hard_findings"],
                                "author_prior": ev["author_prior_prs"], "related_prior": ev["related_prior_prs"]},
                               indent=1, default=str))
        return 0

    if args.cmd == "backtest":
        gh = GitHub(dry_run=True)
        with open(args.out, "a") as f:
            for n in args.numbers:
                pr = gh.get(gh.r(f"/pulls/{n}"))
                actual = "merged" if pr.get("merged_at") else pr["state"]
                try:
                    action, ev, review, usage = review_pr(gh, pr, None, as_of=parse_ts(pr["created_at"]),
                                                          all_prs=list_all_items(gh), use_llm=not args.no_llm)
                    rec = {"pr": n, "actual": actual, "bot": action.kind, "gate": action.gate,
                           "reason": action.public_reason, "note": action.note, "review": review, "usage": usage,
                           "repos": [{k: r[k] for k in ("repo", "stars_as_of", "stars_now", "forks", "outside_issue_authors", "age_days_as_of",
                                                        "fake_star_flags", "submitter_affiliated")} for r in ev["repos"]]}
                except Exception as e:
                    traceback.print_exc()
                    rec = {"pr": n, "actual": actual, "bot": "error", "error": str(e)[:300]}
                f.write(json.dumps(rec, default=str) + "\n")
                f.flush()
                log(f"#{n}: actual={actual} bot={rec['bot']} ({rec.get('gate')})")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
