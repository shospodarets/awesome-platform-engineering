"""Flow tests: the bot's PR and Issue actions against a fake GitHub, with evidence gathering and Claude mocked."""
import base64
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot.__main__ as M  # noqa: E402
from bot import comments as C  # noqa: E402
from bot.gh import GitHub, GitHubError  # noqa: E402

DENIED = GitHubError(403, '{"message":"Resource not accessible by integration","status":"403"}',
                     "https://api.github.com/repos/o/r/pulls/7/merge")
GAP = [".github/workflows/pr-review-bot.yml", "README.md"]
SAMPLE_README = """# Awesome

## Contents
- [Tooling— Authentication and Authorization](#tooling-authentication-and-authorization)

## Tooling— Authentication and Authorization
- [CAS](https://github.com/apereo/cas) - Central Authentication Service.
"""


class FakeGitHub(GitHub):
    def __init__(self, pr, comments=None, merge_errors=None, compare_files=None, issues=None, readme_text=SAMPLE_README):
        super().__init__(token="x", repo="o/r", dry_run=False)
        self.pr = pr
        self.comments = comments or []
        self.comments_by_num = {pr["number"]: self.comments}
        self.merge_errors = list(merge_errors or [])
        self.compare_files = compare_files or []
        self.gets = []
        self.open_prs = []
        self.open_issues = []
        self.closed_issues = []
        self.issues_by_num = {i["number"]: i for i in (issues or [])}
        self.blob_error = None
        self.readme_text = readme_text
        self.readme_sha = "sha111"
        self.put_readme_errors = []
        self.reviews, self.review_comments, self.reviews_error = [], [], None

    def get(self, path, **params):
        self.gets.append(path)
        if path == f"/repos/o/r/pulls/{self.pr['number']}":
            return self.pr
        if path == "/repos/o/r/contents/README.md":
            return {"content": base64.b64encode(self.readme_text.encode()).decode(), "sha": self.readme_sha}
        if path.startswith("/repos/o/r/issues/"):
            num = int(path.split("/")[-1])
            if num in self.issues_by_num:
                return self.issues_by_num[num]
            if num == self.pr["number"]:
                return {**self.pr, "pull_request": {}}
        if path == "/repos/o/r/issues":
            if params.get("state") == "closed":
                return list(self.closed_issues)
            return []
        if path.startswith("/repos/o/r/compare/"):
            return {"files": [{"filename": f} for f in self.compare_files]}
        raise AssertionError(f"unexpected GET {path} {params}")

    def paginate(self, path, max_pages=10, accept="", **params):
        if path.endswith(f"/pulls/{self.pr['number']}/reviews"):
            if self.reviews_error:
                raise self.reviews_error
            return list(self.reviews)
        if path.endswith(f"/pulls/{self.pr['number']}/comments"):
            return list(self.review_comments)
        if path.endswith("/comments"):
            num = int(path.split("/issues/")[1].split("/")[0])
            return list(self.comments_by_num.setdefault(num, []))
        if path.endswith("/pulls"):
            return list(self.open_prs)
        if path.endswith("/issues"):
            if params.get("state") == "open":
                return list(self.open_issues)
            if params.get("state") == "closed":
                return list(self.closed_issues)
            return []
        if path.endswith("/labels"):
            return []
        raise AssertionError(f"unexpected paginate {path}")

    def write(self, method, path, body=None):
        self.writes.append({"method": method, "path": path, "body": body})
        if method == "POST" and "/issues/" in path and path.endswith("/comments"):
            num = int(path.split("/issues/")[1].split("/")[0])
            self.comments_by_num.setdefault(num, []).append(
                {"id": 1000 + len(self.comments_by_num[num]), "user": {"login": "github-actions[bot]"},
                 "body": body["body"]}
            )
        if method == "PATCH" and path.endswith(f"/pulls/{self.pr['number']}"):
            self.pr["state"] = body["state"]
        if method == "PATCH" and "/issues/" in path and "/comments/" not in path:
            num = int(path.split("/")[-1])
            if num in self.issues_by_num:
                self.issues_by_num[num]["state"] = body["state"]
                if "state_reason" in body:
                    self.issues_by_num[num]["state_reason"] = body["state_reason"]
        if method == "POST" and path.endswith("/git/blobs") and self.blob_error:
            raise self.blob_error
        if method == "PUT" and path.endswith("/contents/README.md"):
            if self.put_readme_errors:
                raise self.put_readme_errors.pop(0)
            self.readme_text = base64.b64decode(body["content"]).decode()
            self.readme_sha = "sha222"
            return {"commit": {"sha": "deadbeef1234567890", "html_url": "https://github.com/o/r/commit/deadbeef1234567890"}}
        if method == "PUT" and path.endswith("/merge"):
            if self.merge_errors:
                raise self.merge_errors.pop(0)
            self.pr["merged_at"] = "2026-10-09T00:00:00Z"
        return {}


def make_pr(**over):
    pr = {"number": 7, "title": "Add X", "state": "open", "merged_at": None, "labels": [], "user": {"login": "dev"},
          "head": {"sha": "abc", "label": "dev:add-x"}, "base": {"ref": "main", "sha": "b0"}, "mergeable": True,
          "updated_at": "2026-10-09T00:00:00Z"}
    pr.update(over)
    return pr


def make_issue(**over):
    iss = {"number": 103, "title": "Suggestion: Add PDFFields JWT Decoder", "body": "Suggest adding https://pdffields.com/jwt-decoder",
           "state": "open", "labels": [], "user": {"login": "andonos[bot]", "id": 999, "type": "Bot"},
           "created_at": "2026-12-26T15:00:00Z", "updated_at": "2026-12-26T15:00:00Z"}
    iss.update(over)
    return iss


@pytest.fixture
def review(monkeypatch):
    def set_action(action):
        monkeypatch.setattr(M, "review_pr", lambda *a, **k: (action, {}, {"decision": action.kind, "confidence": 0.9}, {}))
        monkeypatch.setattr(M, "list_prs", lambda gh: [])
        monkeypatch.setattr(M, "dispatch_pages", lambda gh: gh.writes.append({"method": "DISPATCH", "path": ""}))
    return set_action


def kinds(gh):
    return [(w["method"], w["path"].split("/repos/o/r")[-1]) for w in gh.writes]


def test_merge_flow_includes_short_reason_and_redeploys(review):
    review(M.Action("merge", "Added because x/x has 280 organic stars.", gate="merge"))
    gh = FakeGitHub(make_pr())
    res = M.handle_review(gh, gh.pr, None, "opened")
    assert res["result"] == "merged"
    k = kinds(gh)
    assert k[0] == ("PUT", "/pulls/7/merge")
    assert ("POST", "/issues/7/comments") in k and ("DISPATCH", "") in k
    body = gh.comments[-1]["body"]
    assert "280 organic stars" in body
    assert C.read_state(body)["decision"] == "merge"


def test_decline_flow_comments_before_closing(review):
    review(M.Action("decline", "Only 3 stars.", gate="decline"))
    gh = FakeGitHub(make_pr())
    M.handle_review(gh, gh.pr, None, "opened")
    k = kinds(gh)
    assert k.index(("POST", "/issues/7/comments")) < k.index(("PATCH", "/pulls/7"))
    assert gh.pr["state"] == "closed"
    assert "Only 3 stars." in gh.comments[-1]["body"] and gh.comments[-1]["body"].count("_* sent by AI_") == 1


def test_escalation_assigns_owner_and_marks_mail(review):
    review(M.Action("escalate", "this contributor has earlier submissions (#48)", gate="repeatable submitter"))
    gh = FakeGitHub(make_pr())
    M.handle_review(gh, gh.pr, None, "opened")
    assert ("POST", "/issues/7/assignees") in kinds(gh)
    body = gh.comments[-1]["body"]
    assert "@shospodarets" in body and C.ESCALATION_MARKER in body


def test_same_head_is_not_reviewed_twice(review):
    review(M.Action("decline", "x", gate="decline"))
    gh = FakeGitHub(make_pr())
    M.handle_review(gh, gh.pr, None, "opened")
    n = len(gh.writes)
    gh.pr["state"] = "open"
    res = M.handle_review(gh, gh.pr, None, "edited")
    assert res["result"].startswith("already reviewed") and len(gh.writes) == n


def test_conflicting_approved_pr_waits_for_rebase(review, monkeypatch):
    review(M.Action("merge", "ok", gate="merge"))
    gh = FakeGitHub(make_pr(mergeable=False))
    monkeypatch.setattr(M, "wait_mergeable", lambda g, n: g.pr)
    res = M.handle_review(gh, gh.pr, None, "opened")
    assert res["result"] == "approved-needs-rebase"
    assert not any(w["path"].endswith("/merge") for w in gh.writes)


def test_new_evidence_on_closed_pr_reopens_and_merges(review, monkeypatch):
    st = {"v": 2, "decision": "decline", "sha": "abc", "last_comment_id": 1}
    comments = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "declined" + C.marker(st)},
                {"id": 2, "user": {"login": "dev"}, "body": "We now have 120 stars: https://github.com/x/x"}]
    gh = FakeGitHub(make_pr(state="closed"), comments)
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (
        {"intent": "new_evidence", "needs_maintainer": False, "rereview": True, "reply": "", "maintainer_note": ""}, {}))
    review(M.Action("merge", "Now has 120 stars.", gate="merge"))
    monkeypatch.setattr(M, "wait_mergeable", lambda g, n: g.pr)
    res = M.handle_comments(gh, gh.pr, None)
    assert res["result"] == "merged"
    k = kinds(gh)
    assert k.index(("PATCH", "/pulls/7")) < k.index(("PUT", "/pulls/7/merge"))


def test_new_evidence_that_still_declines_escalates_instead_of_second_decline(review, monkeypatch):
    st = {"v": 2, "decision": "decline", "sha": "abc", "last_comment_id": 1, "rereviews": 0}
    comments = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "declined" + C.marker(st)},
                {"id": 2, "user": {"login": "dev"}, "body": "Here are 2 blog mentions."}]
    gh = FakeGitHub(make_pr(state="closed"), comments)
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (
        {"intent": "new_evidence", "needs_maintainer": False, "rereview": True, "reply": "", "maintainer_note": ""}, {}))
    review(M.Action("decline", "Still below bar.", gate="decline"))
    res = M.handle_comments(gh, gh.pr, None)
    assert res["result"] == "escalated" and ("POST", "/issues/7/assignees") in kinds(gh)


def test_clarification_question_after_decline_always_escalates(monkeypatch):
    st = {"v": 2, "decision": "decline", "sha": "abc", "last_comment_id": 1}
    comments = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "declined" + C.marker(st)},
                {"id": 2, "user": {"login": "dev"}, "body": "Why was this declined? Can you clarify?"}]
    gh = FakeGitHub(make_pr(state="closed"), comments)
    # Even if the model mistakenly labels it technical_question, hard post-decline invariant escalates!
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (
        {"intent": "technical_question", "needs_maintainer": False, "rereview": False, "reply": "Because...", "maintainer_note": ""}, {}))
    assert M.handle_comments(gh, gh.pr, None)["result"] == "escalated"
    assert ("POST", "/issues/7/assignees") in kinds(gh)


def test_complaint_escalates_and_is_not_triaged_again(monkeypatch):
    st = {"v": 2, "decision": "decline", "sha": "abc", "last_comment_id": 1}
    comments = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "declined" + C.marker(st)},
                {"id": 2, "user": {"login": "dev"}, "body": "This is unfair, I want a human."}]
    gh = FakeGitHub(make_pr(state="closed"), comments)
    calls = []
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: calls.append(1) or (
        {"intent": "complaint", "needs_maintainer": True, "rereview": False, "reply": "", "maintainer_note": "upset"}, {}))
    assert M.handle_comments(gh, gh.pr, None)["result"] == "escalated"
    gh.pr["labels"] = [{"name": "needs-maintainer"}]
    gh.comments.append({"id": 3, "user": {"login": "dev"}, "body": "hello?"})
    assert M.handle_comments(gh, gh.pr, None)["result"] == "waiting for maintainer"
    assert len(calls) == 1


def test_acknowledgement_is_recorded_without_a_new_comment(monkeypatch):
    st = {"v": 2, "decision": "decline", "sha": "abc", "last_comment_id": 1}
    comments = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "declined" + C.marker(st)},
                {"id": 2, "user": {"login": "dev"}, "body": "Fair enough, thanks!"}]
    gh = FakeGitHub(make_pr(state="closed"), comments)
    calls = []
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: calls.append(1) or (
        {"intent": "acknowledgement", "needs_maintainer": False, "rereview": False, "reply": "", "maintainer_note": ""}, {}))
    M.handle_comments(gh, gh.pr, None)
    patched = [w for w in gh.writes if w["method"] == "PATCH" and "/issues/comments/1" in w["path"]]
    assert patched and C.read_state(patched[0]["body"]["body"])["last_comment_id"] == 2
    assert not any(w["method"] == "POST" and w["path"].endswith("/issues/7/comments") for w in gh.writes)


def test_owner_command_forces_review_and_bypasses_repeat_gate(review, monkeypatch):
    st = {"v": 2, "decision": "decline", "sha": "abc", "last_comment_id": 1}
    comments = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "x" + C.marker(st)},
                {"id": 2, "user": {"login": "shospodarets"}, "body": "/bot review"}]
    seen_skip = []
    def fake_review(*a, **k):
        seen_skip.append(k.get("skip_repeat"))
        return M.Action("merge", "Approved.", gate="merge"), {}, {"decision": "merge", "confidence": 0.9}, {}
    monkeypatch.setattr(M, "review_pr", fake_review)
    monkeypatch.setattr(M, "list_prs", lambda gh: [])
    monkeypatch.setattr(M, "dispatch_pages", lambda gh: None)
    gh = FakeGitHub(make_pr(state="closed"), comments)
    monkeypatch.setattr(M, "wait_mergeable", lambda g, n: g.pr)
    assert M.handle_comments(gh, gh.pr, None)["result"] == "merged"
    assert seen_skip == [True]


def test_third_party_comments_are_ignored_unless_alert(monkeypatch):
    st = {"v": 2, "decision": "decline", "sha": "abc", "last_comment_id": 1}
    comments = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "declined" + C.marker(st)},
                {"id": 2, "user": {"login": "stranger"}, "body": "Please close this, the author withdraws it."}]
    gh = FakeGitHub(make_pr(state="open"), comments)
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    assert M.handle_comments(gh, gh.pr, None)["result"].startswith("no new comments")
    assert gh.pr["state"] == "open"
    assert all(w["method"] == "PATCH" and "/issues/comments/" in w["path"] for w in gh.writes)


def test_third_party_takedown_report_escalates(monkeypatch):
    st = {"v": 2, "decision": "merge", "sha": "abc", "last_comment_id": 1}
    comments = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "merged" + C.marker(st)},
                {"id": 2, "user": {"login": "victim"}, "body": "This links to a phishing copy of our site, please remove it"}]
    gh = FakeGitHub(make_pr(state="closed", merged_at="2026-10-01T00:00:00Z"), comments)
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    assert M.handle_comments(gh, gh.pr, None)["result"] == "escalated (third-party report)"


def test_merge_waits_for_lint_of_the_reviewed_commit():
    from bot.decide import post_llm
    ev = {"lint": None, "entries": {"added": [{"url": "https://github.com/x/x", "github_repo": "x/x", "section": "S"}],
                                    "modified": [], "duplicates": []},
          "repos": [{"repo": "x/x", "exists": True, "stars_now": 900, "age_days_as_of": 300, "fake_star_flags": [],
                     "linked_to_entry": True, "homepage": None}],
          "hard_findings": [], "old_link_check": []}
    act = post_llm(ev, {"decision": "merge", "confidence": 0.95, "category": "tool"})
    assert act.kind == "defer"
    ev["lint"] = {"ok": False, "summary": "x"}
    assert post_llm(ev, {"decision": "merge", "confidence": 0.95, "category": "tool"}).kind == "request_changes"
    ev["repos"][0]["stars_now"] = 3
    assert post_llm(ev, {"decision": "merge", "confidence": 0.95, "category": "tool"}).kind == "decline"


def test_maintainer_reopen_is_left_to_him(monkeypatch):
    gh = FakeGitHub(make_pr())
    monkeypatch.setattr(M, "handle_review", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no review")))
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    res = M.run(gh, "pull_request_target", {"action": "reopened", "sender": {"login": "shospodarets"}}, [7], None)
    assert "maintainer" in res[0]["result"]
    assert any(w["path"].endswith("/issues/7/labels") for w in gh.writes)


def test_complaint_on_merged_pr_escalates_without_model(monkeypatch):
    st = {"v": 2, "decision": "merge", "sha": "abc", "last_comment_id": 1}
    comments = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "merged" + C.marker(st)},
                {"id": 2, "user": {"login": "dev"}, "body": "Please remove our entry, the link is outdated"}]
    gh = FakeGitHub(make_pr(state="closed", merged_at="2026-10-01T00:00:00Z"), comments)
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    assert M.handle_comments(gh, gh.pr, None)["result"].startswith("escalated")


def test_pre_bot_closed_item_thanks_stays_quiet_and_question_escalates(monkeypatch):
    comments = [{"id": 5, "user": {"login": "shospodarets"}, "body": "Please drop a pr, thank you"},
                {"id": 6, "user": {"login": "dev"}, "body": "Sure, thanks!"}]
    gh = FakeGitHub(make_pr(state="closed"), comments)
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (
        {"intent": "acknowledgement", "needs_maintainer": False, "rereview": False, "reply": "", "maintainer_note": ""}, {}))
    assert M.handle_comments(gh, gh.pr, None)["result"] == "no reply (acknowledgement)"
    # Only adds a +1 reaction (so the 7-day closed sweep skips re-triaging it); never comments or reopens
    assert [w["path"] for w in gh.writes] == ["/repos/o/r/issues/comments/6/reactions"]

    # Asking why on a pre-bot closed item escalates instead of silently reopening
    gh.comments.append({"id": 7, "user": {"login": "dev"}, "body": "Why was this closed?"})
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (
        {"intent": "clarification", "needs_maintainer": True, "rereview": False, "reply": "", "maintainer_note": ""}, {}))
    assert M.handle_comments(gh, gh.pr, None)["result"] == "escalated (pre-bot closed item)"


# -- Issue flows (Issue #103 decline, Option A commit + Pages, Option B lint fallback, bot reopen) --

def test_issue_103_bot_suggestion_declines_and_closes_not_planned(monkeypatch):
    iss = make_issue()
    gh = FakeGitHub(make_pr(), issues=[iss])
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    monkeypatch.setattr(M, "list_prs", lambda g: [])
    monkeypatch.setattr(M, "review_issue_item", lambda *a, **k: (
        M.Action("decline", "No 50-star GitHub repo or 5 independent public feedbacks found yet.", gate="issue decline"),
        {}, {"decision": "decline", "confidence": 0.95}, {},
    ))
    res = M.run(gh, "issues", {"action": "opened", "issue": iss, "sender": iss["user"]}, [], None, issues=[103])
    assert res[0]["result"] == "declined"
    assert iss["state"] == "closed" and iss["state_reason"] == "not_planned"
    assert "50-star" in gh.comments_by_num[103][-1]["body"]


def test_bot_reopening_declined_issue_is_silently_reclosed_without_llm(monkeypatch):
    iss = make_issue()
    st = {"v": 2, "decision": "decline", "digest": M.digest(iss), "last_comment_id": 1}
    gh = FakeGitHub(make_pr(), issues=[iss])
    gh.comments_by_num[103] = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "declined" + C.marker(st)}]
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    monkeypatch.setattr(M, "review_issue_item", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no llm")))
    res = M.run(gh, "issues", {"action": "reopened", "issue": iss, "sender": iss["user"]}, [], None, issues=[103])
    assert res[0]["result"].startswith("re-closed")
    assert iss["state"] == "closed" and iss["state_reason"] == "not_planned"


def test_human_reopening_declined_issue_escalates_without_llm(monkeypatch):
    iss = make_issue(user={"login": "alice", "id": 42, "type": "User"})
    st = {"v": 2, "decision": "decline", "digest": M.digest(iss), "last_comment_id": 1}
    gh = FakeGitHub(make_pr(), issues=[iss])
    gh.comments_by_num[103] = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "declined" + C.marker(st)}]
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    monkeypatch.setattr(M, "review_issue_item", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no llm")))
    res = M.run(gh, "issues", {"action": "reopened", "issue": iss, "sender": iss["user"]}, [], None, issues=[103])
    assert res[0]["result"] == "escalated (reopened declined issue)"
    assert ("POST", "/issues/103/assignees") in kinds(gh)


def test_option_a_issue_addition_lints_commits_atomically_and_redeploys(tmp_path, monkeypatch):
    import hashlib
    from bot.readme import git_blob_sha
    iss = make_issue(title="Add CoolAuth", body="https://github.com/cool/auth",
                     user={"login": "alice", "id": 42, "type": "User"})
    gh = FakeGitHub(make_pr(), issues=[iss])
    gh.readme_sha = git_blob_sha(SAMPLE_README)
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    monkeypatch.setattr(M, "list_prs", lambda g: [])
    monkeypatch.setattr(M, "dispatch_pages", lambda g: g.writes.append({"method": "DISPATCH", "path": ""}) or True)
    monkeypatch.setattr(M, "review_issue_item", lambda *a, **k: (
        M.Action("add_entry", "Added because cool/auth has 320 organic stars.",
                 proposed_entry={"name": "CoolAuth", "url": "https://github.com/cool/auth",
                                 "description": "Open-source auth service.",
                                 "section": "Tooling— Authentication and Authorization",
                                 "line": "- [CoolAuth](https://github.com/cool/auth) - Open-source auth service."},
                 gate="issue add_entry"),
        {}, {"decision": "add_entry", "confidence": 0.95}, {},
    ))
    additions = []
    res = M.run(gh, "issues", {"action": "opened", "issue": iss, "sender": iss["user"]}, [], None,
                issues=[103], additions_out=additions)
    assert res[0]["result"] == "queued-for-lint" and len(additions) == 1

    add_file = tmp_path / "additions.json"
    add_file.write_text(json.dumps(additions))
    readme_file = tmp_path / "README.md"
    readme_file.write_text(SAMPLE_README)
    lint_dir = tmp_path / "issue-lint"
    from bot import lint_runner as LR
    monkeypatch.setattr(LR, "run_awesome_lint", lambda cwd=".": (0, "", LR.Counter()))
    LR.lint_issue_additions(str(add_file), str(lint_dir), str(tmp_path))
    lint_json = json.loads((lint_dir / "lint-issue-103.json").read_text())
    assert lint_json["ok"] is True and lint_json["base_blob_sha"] == gh.readme_sha

    applied = M.apply_issue_additions(gh, str(add_file), str(lint_dir))
    assert applied[0]["result"] == "added"
    assert "- [CoolAuth](https://github.com/cool/auth) - Open-source auth service." in gh.readme_text
    assert iss["state"] == "closed" and iss["state_reason"] == "completed"
    assert ("DISPATCH", "") in kinds(gh)
    body = gh.comments_by_num[103][-1]["body"]
    assert "320 organic stars" in body and "deadbee" in body


def test_issue_apply_defers_when_main_readme_changed_since_lint(tmp_path, monkeypatch):
    from bot.readme import git_blob_sha
    iss = make_issue(title="Add CoolAuth", body="https://github.com/cool/auth",
                     user={"login": "alice", "id": 42, "type": "User"})
    gh = FakeGitHub(make_pr(), issues=[iss])
    gh.readme_sha = "different_blob_sha_after_concurrent_push"
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    add_file = tmp_path / "additions.json"
    add_file.write_text(json.dumps([{
        "number": 103, "author": "alice", "digest": M.digest(iss), "expected_state": "open",
        "reason": "Meets bar.", "section": "Tooling— Authentication and Authorization",
        "line": "- [CoolAuth](https://github.com/cool/auth) - Open-source auth.", "name": "CoolAuth",
        "url": "https://github.com/cool/auth", "state": {"v": 2, "last_comment_id": 0},
    }]))
    lint_dir = tmp_path / "issue-lint"
    lint_dir.mkdir()
    (lint_dir / "lint-issue-103.json").write_text(json.dumps({
        "number": 103, "ok": True, "summary": "",
        "base_blob_sha": git_blob_sha(SAMPLE_README), "candidate_sha256": "abc",
    }))
    applied = M.apply_issue_additions(gh, str(add_file), str(lint_dir))
    assert applied[0]["result"].startswith("deferred")
    assert not any(w["method"] == "PUT" and "/contents/README.md" in w["path"] for w in gh.writes)


def test_closed_issue_approved_on_new_evidence_applies_via_issue_apply(tmp_path, monkeypatch):
    from bot.readme import git_blob_sha, insert_entry_into_readme
    import hashlib
    iss = make_issue(state="closed", title="Add CoolAuth", body="https://github.com/cool/auth",
                     user={"login": "alice", "id": 42, "type": "User"},
                     labels=[{"name": "pr-bot:declined"}])
    gh = FakeGitHub(make_pr(), issues=[iss])
    gh.readme_sha = git_blob_sha(SAMPLE_README)
    line = "- [CoolAuth](https://github.com/cool/auth) - Open-source auth."
    cand = insert_entry_into_readme(SAMPLE_README, "Tooling— Authentication and Authorization", line)
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    monkeypatch.setattr(M, "dispatch_pages", lambda g: True)
    add_file = tmp_path / "additions.json"
    add_file.write_text(json.dumps([{
        "number": 103, "author": "alice", "digest": M.digest(iss), "expected_state": "closed",
        "maintainer_forced": False, "reason": "Now has 80 stars.",
        "section": "Tooling— Authentication and Authorization", "line": line, "name": "CoolAuth",
        "url": "https://github.com/cool/auth", "state": {"v": 2, "last_comment_id": 0},
    }]))
    lint_dir = tmp_path / "issue-lint"
    lint_dir.mkdir()
    (lint_dir / "lint-issue-103.json").write_text(json.dumps({
        "number": 103, "ok": True, "summary": "",
        "base_blob_sha": gh.readme_sha,
        "candidate_sha256": hashlib.sha256(cand.encode()).hexdigest(),
    }))
    applied = M.apply_issue_additions(gh, str(add_file), str(lint_dir))
    assert applied[0]["result"] == "added" and iss["state_reason"] == "completed"


def test_option_b_fallback_when_issue_lint_fails(tmp_path, monkeypatch):
    iss = make_issue(title="Add CoolAuth", body="https://github.com/cool/auth",
                     user={"login": "alice", "id": 42, "type": "User"})
    gh = FakeGitHub(make_pr(), issues=[iss])
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    add_file = tmp_path / "additions.json"
    add_file.write_text(json.dumps([{
        "number": 103, "author": "alice", "digest": M.digest(iss),
        "reason": "Meets the 50-star bar.", "section": "Tooling— Authentication and Authorization",
        "line": "- [CoolAuth](https://github.com/cool/auth) - Open-source auth.", "name": "CoolAuth",
        "url": "https://github.com/cool/auth", "state": {"v": 2, "last_comment_id": 0},
    }]))
    lint_dir = tmp_path / "issue-lint"
    lint_dir.mkdir()
    (lint_dir / "lint-issue-103.json").write_text(json.dumps({"number": 103, "ok": False, "summary": "lint err"}))
    applied = M.apply_issue_additions(gh, str(add_file), str(lint_dir))
    assert applied[0]["result"] == "invited-pr (lint fallback)"
    assert iss["state"] == "closed" and iss["state_reason"] == "completed"
    assert C.read_state(gh.comments_by_num[103][-1]["body"])["decision"] == "invited-pr"


def test_workflow_dispatch_routes_issue_number_cleanly(monkeypatch):
    iss = make_issue()
    gh = FakeGitHub(make_pr(), issues=[iss])
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    monkeypatch.setattr(M, "list_prs", lambda g: [])
    monkeypatch.setattr(M, "review_issue_item", lambda *a, **k: (
        M.Action("decline", "Below bar.", gate="issue decline"), {}, {}, {},
    ))
    res = M.run(gh, "workflow_dispatch", {}, [103], None)
    assert res[0]["result"] == "declined" and iss["state"] == "closed"


def test_sweep_catches_missed_clarification_on_closed_issue(monkeypatch):
    from datetime import datetime, timezone
    iss = make_issue(state="closed", user={"login": "alice", "id": 42, "type": "User"},
                     updated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    st = {"v": 2, "decision": "decline", "digest": M.digest(iss), "last_comment_id": 1}
    gh = FakeGitHub(make_pr(), issues=[iss])
    gh.closed_issues = [iss]
    gh.comments_by_num[103] = [
        {"id": 1, "user": {"login": "github-actions[bot]"}, "body": "declined" + C.marker(st)},
        {"id": 2, "user": {"login": "alice"}, "body": "Can you clarify why this was declined?"},
    ]
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (
        {"intent": "clarification", "needs_maintainer": True, "rereview": False, "reply": "", "maintainer_note": ""}, {}))
    res = M.run(gh, "schedule", {}, [], None)
    assert any(r["pr"] == 103 and r["result"] == "escalated" for r in res)


# -- GitHub refuses the Actions token's merge (#90) ----------------------------------------

PENDING = {"v": 2, "decision": "approved-needs-update", "sha": "abc", "refused_sha": "abc", "last_comment_id": 1,
           "rereviews": 0, "triage_calls": 0, "read_up_to": 0, "read_at": "2026-11-25T16:44:00Z",
           "merge_reason": "Added because Kumoss has 150 organic stars."}


def pending_merge(*extra_comments, **over):
    comments = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "approved" + C.marker(PENDING),
                 "created_at": "2026-11-25T16:45:30Z"}, *extra_comments]
    return FakeGitHub(make_pr(labels=[{"name": "pr-bot:approved-needs-rebase"}]), comments, **over)


def evidence_for_retry(duplicates=(), hard_findings=(), repos=()):
    added = {"name": "Kumoss", "url": "https://www.kumoss.io", "github_repo": None, "section": "Tooling",
             "description": "", "raw": "- [Kumoss](https://www.kumoss.io) - IaC assistant."}
    return {"pr": {"draft": False, "author_association": "CONTRIBUTOR", "title": "Add Kumoss", "body": ""},
            "as_of": "2026-11-26T00:00:00Z",
            "author": {"login": "dev"},
            "hard_findings": list(hard_findings), "readme_only": True, "files": ["README.md"], "lint": None,
            "repos": list(repos), "author_prior_prs": [], "related_prior_prs": [], "old_link_check": [],
            "entries": {"added": [added], "removed": [], "modified": [], "other_added_lines": [],
                        "other_removed_lines": [],
                        "duplicates": [{"added": added, "existing": {**added, "url": e}} for e in duplicates]}}


@pytest.fixture
def no_review(monkeypatch):
    import types
    evidence = {"duplicates": (), "hard_findings": (), "repos": ()}
    monkeypatch.setattr(M, "review_pr", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no model review")))
    monkeypatch.setattr(M, "load_lint", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no re-lint")))
    monkeypatch.setattr(M, "gather", lambda gh, pr, **k: types.SimpleNamespace(
        to_dict=lambda: evidence_for_retry(**evidence)))
    monkeypatch.setattr(M, "wait_mergeable", lambda g, n: g.pr)
    monkeypatch.setattr(M, "dispatch_pages", lambda gh: gh.writes.append({"method": "DISPATCH", "path": ""}))
    return evidence


def test_refused_fork_merge_asks_for_a_branch_update_not_a_health_issue(review, monkeypatch):
    review(M.Action("merge", "Has 150 stars.", gate="merge"))
    gh = FakeGitHub(make_pr(labels=[{"name": "pr-bot:error"}]), merge_errors=[DENIED], compare_files=GAP)
    monkeypatch.setattr(M, "wait_mergeable", lambda g, n: g.pr)
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    res = M.run(gh, "pull_request_target", {"action": "opened"}, [7], None)
    assert res[0]["result"] == "approved-needs-update" and not gh.pr["merged_at"]
    body = gh.comments[-1]["body"]
    st = C.read_state(body)
    assert st["decision"] == "approved-needs-update" and st["merge_reason"] == "Has 150 stars."
    M.report_failures(gh, res)
    assert ("POST", "/issues") not in kinds(gh)


def test_unexplained_merge_refusal_is_still_reported(review, monkeypatch):
    review(M.Action("merge", "ok", gate="merge"))
    gh = FakeGitHub(make_pr(), merge_errors=[DENIED], compare_files=["README.md"])
    monkeypatch.setattr(M, "wait_mergeable", lambda g, n: g.pr)
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    res = M.run(gh, "pull_request_target", {"action": "opened"}, [7], None)
    assert res[0]["result"] == "error" and "not accessible by integration" in res[0]["error"]
    M.report_failures(gh, res)
    assert ("POST", "/issues") in kinds(gh)


def test_maintainer_run_retries_the_refused_merge_and_keeps_merge_reason(no_review):
    gh = pending_merge()
    res = M.handle_review(gh, gh.pr, None, "schedule")
    assert res["result"] == "merged" and gh.pr["merged_at"]
    body = gh.comments[-1]["body"]
    assert "150 organic stars" in body
    assert C.read_state(body)["decision"] == "merge"
    assert ("DISPATCH", "") in kinds(gh)


def test_refused_retry_stays_quiet_and_contributor_events_just_wait(no_review):
    gh = pending_merge(merge_errors=[DENIED], compare_files=GAP)
    res = M.handle_review(gh, gh.pr, None, "workflow_dispatch")
    assert res["result"].startswith("waiting for branch update") and not gh.pr["merged_at"]
    assert not any(w["method"] == "POST" and w["path"].endswith("/comments") for w in gh.writes)
    n = len(gh.writes)
    assert M.handle_review(gh, gh.pr, None, "pull_request_target")["result"] == "waiting for branch update"
    assert len(gh.writes) == n


def test_retry_declines_an_entry_that_landed_on_main_meanwhile(no_review):
    no_review["duplicates"] = ("https://www.kumoss.io/",)
    gh = pending_merge()
    assert M.handle_review(gh, gh.pr, None, "schedule")["result"] == "declined"
    assert not any(w["path"].endswith("/merge") for w in gh.writes) and gh.pr["state"] == "closed"


@pytest.mark.parametrize("change", [
    {"hard_findings": ["broken link: https://www.kumoss.io (404)"]},
    {"repos": [{"repo": "x/kumoss", "exists": True, "archived": True, "linked_to_entry": True}]},
    {"repos": [{"repo": "x/kumoss", "exists": False, "archived": False, "linked_to_entry": True}]},
])
def test_retry_declines_an_entry_that_broke_since_the_approval(no_review, change):
    no_review.update(change)
    gh = pending_merge()
    res = M.handle_review(gh, gh.pr, None, "schedule")
    assert res["result"] == "declined" and res["gate"] == "changed since approval"
    assert not any(w["path"].endswith("/merge") for w in gh.writes)


def test_retry_ignores_a_repo_merely_named_in_the_pr_body(no_review):
    no_review["repos"] = [{"repo": "big/other", "exists": False, "archived": False, "linked_to_entry": False}]
    gh = pending_merge()
    assert M.handle_review(gh, gh.pr, None, "schedule")["result"] == "merged"


def test_unhandled_comments_are_read_before_a_retry_merges(no_review, monkeypatch):
    from datetime import datetime, timezone
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    gh = pending_merge({"id": 2, "user": {"login": "victim"},
                        "body": "Do not merge: this repository was compromised and ships malware"})
    gh.pr["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    gh.open_prs = [gh.pr]
    res = M.run(gh, "schedule", {}, [], None)
    assert res[0]["result"] == "escalated (third-party report)"
    assert not any(w["path"].endswith("/merge") for w in gh.writes)


def test_a_maintainer_note_holds_the_retry_until_a_fresh_review(no_review):
    gh = pending_merge({"id": 2, "user": {"login": "shospodarets"}, "body": "Please hold, I want to check the licence"})
    assert M.handle_review(gh, gh.pr, None, "schedule")["result"] == "waiting for branch update (a comment since the approval)"
    assert not gh.writes
    gh = pending_merge()
    gh.comments.insert(0, {"id": 0, "user": {"login": "shospodarets"}, "body": "Older note"})
    assert M.handle_review(gh, gh.pr, None, "schedule")["result"] == "merged"


def triage_replies(monkeypatch, text="Use the Update branch button."):
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (
        {"intent": "technical_question", "needs_maintainer": False, "rereview": False, "reply": text, "maintainer_note": ""}, {}))


def test_a_reply_to_a_pending_merge_keeps_it_pending(no_review, monkeypatch):
    triage_replies(monkeypatch)
    gh = pending_merge({"id": 2, "user": {"login": "dev"}, "body": "How do I update the branch?"})
    assert M.handle_comments(gh, gh.pr, None)["result"] == "replied"
    st = C.read_state(gh.comments[-1]["body"])
    assert st["decision"] == "reply" and st["refused_sha"] == "abc" and M.merge_pending(st, gh.pr)


def test_two_quiet_weeks_escalate_an_approved_entry_instead_of_closing_it():
    gh = pending_merge()
    gh.pr["updated_at"] = "2026-01-01T00:00:00Z"
    res = M.handle_stale(gh, gh.pr)
    assert res["result"].startswith("escalated") and gh.pr["state"] == "open"
    body = gh.comments[-1]["body"]
    assert C.ESCALATION_MARKER in body and "approved" in body and C.read_state(body)["decision"] == "escalate"


def test_stale_conflicting_pr_is_still_closed():
    st = {"v": 2, "decision": "approved-needs-rebase", "sha": "abc", "last_comment_id": 1}
    comments = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "conflict" + C.marker(st)}]
    gh = FakeGitHub(make_pr(labels=[{"name": "pr-bot:approved-needs-rebase"}], updated_at="2026-01-01T00:00:00Z"),
                    comments)
    assert M.handle_stale(gh, gh.pr)["result"] == "closed (stale)" and gh.pr["state"] == "closed"


def test_a_push_between_review_and_merge_is_left_to_its_own_run(review, monkeypatch):
    review(M.Action("merge", "ok", gate="merge"))
    gh = FakeGitHub(make_pr())
    monkeypatch.setattr(M, "wait_mergeable", lambda g, n: {**g.pr, "head": {"sha": "def"}})
    res = M.handle_review(gh, gh.pr, None, "opened")
    assert res["result"] == "waiting (new commits since this run read the PR)"
    assert not gh.writes


def test_a_conflict_ends_the_pending_merge_and_a_later_reply_does_not_revive_it(no_review, monkeypatch):
    gh = pending_merge()
    gh.pr["mergeable"] = False
    assert M.handle_review(gh, gh.pr, None, "schedule")["result"] == "approved-needs-rebase"
    conflict = C.read_state(gh.comments[-1]["body"])
    assert conflict["decision"] == "approved-needs-rebase" and "refused_sha" not in conflict
    triage_replies(monkeypatch, "Merge main into your branch to resolve it.")
    gh.comments.append({"id": 50, "user": {"login": "dev"}, "body": "What conflict?"})
    assert M.handle_comments(gh, gh.pr, None)["result"] == "replied"
    assert "refused_sha" not in C.read_state(gh.comments[-1]["body"])
    n = len(gh.writes)
    assert M.handle_review(gh, gh.pr, None, "schedule")["result"] == "already reviewed (reply)" and len(gh.writes) == n


@pytest.mark.parametrize("source", ["identified", "pr_body"])
def test_a_repo_the_approval_rested_on_is_stored_and_rechecked(monkeypatch, no_review, source):
    import types
    ev = {"repos": [{"repo": "kumoss/kumoss", "source": source, "linked_to_entry": True},
                    {"repo": "kumoss/entry", "source": "entry", "linked_to_entry": True}]}
    monkeypatch.setattr(M, "review_pr", lambda *a, **k: (M.Action("merge", "ok", gate="merge"), ev, {}, {}))
    monkeypatch.setattr(M, "list_prs", lambda gh: [])
    gh = FakeGitHub(make_pr(), merge_errors=[DENIED], compare_files=GAP)
    assert M.handle_review(gh, gh.pr, None, "opened")["result"] == "approved-needs-update"
    st = C.read_state(gh.comments[-1]["body"])
    assert st["linked_repos"] == ["kumoss/kumoss"] and st["text"] == M.digest(gh.pr)
    gone = types.SimpleNamespace(linked_to_entry=False, summary=lambda: {
        "repo": "kumoss/kumoss", "exists": True, "archived": True, "linked_to_entry": True})
    monkeypatch.setattr(M, "repo_evidence", lambda *a, **k: gone)
    gh2 = FakeGitHub(make_pr(labels=[{"name": "pr-bot:approved-needs-rebase"}]),
                     [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "x" + C.marker(st),
                       "created_at": "2026-11-25T16:45:30Z"}])
    res = M.handle_review(gh2, gh2.pr, None, "schedule")
    assert res["result"] == "declined" and res["gate"] == "changed since approval"


def test_a_token_without_contents_write_is_reported_not_blamed_on_the_branch(review, monkeypatch):
    review(M.Action("merge", "ok", gate="merge"))
    gh = FakeGitHub(make_pr(), merge_errors=[DENIED], compare_files=GAP)
    gh.blob_error = GitHubError(403, '{"message":"Resource not accessible by integration"}', "u")
    monkeypatch.setattr(M, "wait_mergeable", lambda g, n: g.pr)
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    res = M.run(gh, "pull_request_target", {"action": "opened"}, [7], None)
    assert res[0]["result"] == "error" and not gh.comments
    M.report_failures(gh, res)
    assert ("POST", "/issues") in kinds(gh)


def test_quiet_retries_do_not_touch_the_pr(no_review):
    gh = pending_merge(merge_errors=[DENIED, DENIED], compare_files=GAP)
    M.handle_review(gh, gh.pr, None, "schedule")
    M.handle_review(gh, gh.pr, None, "schedule")
    assert kinds(gh) == [("PUT", "/pulls/7/merge"), ("POST", "/git/blobs")] * 2


@pytest.mark.parametrize("where, item, held", [
    ("reviews", {"user": {"login": "shospodarets"}, "state": "CHANGES_REQUESTED", "submitted_at": "2026-11-26T10:00:00Z"}, True),
    ("reviews", {"user": {"login": "stranger"}, "state": "COMMENTED", "submitted_at": "2026-11-26T10:00:00Z"}, True),
    ("review_comments", {"user": {"login": "shospodarets"}, "created_at": "2026-11-26T10:00:00Z"}, True),
    ("reviews", {"user": {"login": "shospodarets"}, "state": "COMMENTED", "submitted_at": "2026-11-20T10:00:00Z"}, False),
    ("reviews", {"user": {"login": "github-actions[bot]"}, "state": "COMMENTED", "submitted_at": "2026-11-26T10:00:00Z"}, False),
])
def test_a_review_since_the_refusal_holds_the_retry(no_review, where, item, held):
    gh = pending_merge()
    getattr(gh, where).append(item)
    res = M.handle_review(gh, gh.pr, None, "schedule")
    assert (res["result"] == "waiting for branch update (a review since the approval)") is held
    assert bool(gh.pr["merged_at"]) is not held


def test_comments_posted_while_the_approving_review_ran_still_hold_the_retry(monkeypatch, no_review):
    gh = FakeGitHub(make_pr(), merge_errors=[DENIED], compare_files=GAP)

    def reviewing(*a, **k):
        gh.comments += [{"id": 2, "user": {"login": "shospodarets"}, "body": "Hold: I want to check the licence"},
                        {"id": 3, "user": {"login": "fan"}, "body": "Great tool!"}]
        return M.Action("merge", "ok", gate="merge"), {}, {}, {}
    monkeypatch.setattr(M, "review_pr", reviewing)
    monkeypatch.setattr(M, "list_prs", lambda gh: [])
    assert M.handle_review(gh, gh.pr, None, "opened")["result"] == "approved-needs-update"
    assert M.handle_comments(gh, gh.pr, None)["result"].startswith("no new comments")
    res = M.handle_review(gh, gh.pr, None, "schedule")
    assert res["result"] == "waiting for branch update (a comment since the approval)" and not gh.pr["merged_at"]


@pytest.mark.parametrize("edit, result", [
    ({"title": "[DO NOT MERGE] Add X"}, "waiting for branch update (the title or description changed since the approval)"),
    ({"head": {"sha": "def", "label": "dev:add-x"}}, "waiting (the PR changed during this run)"),
    ({"labels": [{"name": "needs-maintainer"}]}, "waiting (the PR changed during this run)"),
])
def test_the_retry_checks_the_pr_as_it_is_now_not_the_sweeps_list(no_review, monkeypatch, edit, result):
    import copy
    from datetime import datetime, timezone
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    gh = pending_merge()
    gh.comments[0]["body"] = "approved" + C.marker({**PENDING, "text": M.digest(gh.pr)})
    gh.pr["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    gh.open_prs = [copy.deepcopy(gh.pr)]
    gh.pr.update(edit)
    res = M.run(gh, "schedule", {}, [], None)
    assert res[0]["result"] == result and not gh.pr["merged_at"]
    assert not any(w["path"].endswith("/merge") for w in gh.writes)


def test_reopening_escalated_pr_or_issue_never_bypasses_maintainer_hold(monkeypatch):
    pr = make_pr(labels=[{"name": "needs-maintainer"}])
    iss = make_issue(labels=[{"name": "needs-maintainer"}], user={"login": "alice", "id": 42, "type": "User"})
    gh = FakeGitHub(pr, issues=[iss])
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    monkeypatch.setattr(M, "review_pr", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no bypass")))
    monkeypatch.setattr(M, "review_issue_item", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no bypass")))
    res_pr = M.run(gh, "pull_request_target", {"action": "reopened", "sender": {"login": "dev"}}, [7], None)
    assert res_pr[0]["result"] == "waiting for maintainer"
    res_iss = M.run(gh, "issues", {"action": "reopened", "sender": {"login": "alice"}, "issue": iss}, [], None, issues=[103])
    assert res_iss[0]["result"] == "waiting for maintainer"


def test_human_clarification_on_bot_authored_issue_escalates(monkeypatch):
    iss = make_issue(state="closed", user={"login": "andonos[bot]", "id": 999, "type": "Bot"})
    st = {"v": 2, "decision": "decline", "digest": M.digest(iss), "last_comment_id": 1}
    gh = FakeGitHub(make_pr(), issues=[iss])
    gh.comments_by_num[103] = [
        {"id": 1, "user": {"login": "github-actions[bot]"}, "body": "declined" + C.marker(st)},
        {"id": 2, "user": {"login": "pdffields-dev", "type": "User"}, "body": "Why was our suggestion declined?"},
    ]
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (
        {"intent": "clarification", "needs_maintainer": True, "rereview": False, "reply": "", "maintainer_note": ""}, {}))
    assert M.handle_comments(gh, iss, None, is_issue=True)["result"] == "escalated"
    assert ("POST", "/issues/103/assignees") in kinds(gh)


def test_edited_comment_is_triaged_once(monkeypatch):
    st = {"v": 2, "decision": "decline", "sha": "abc", "last_comment_id": 2}
    edited_c = {"id": 2, "user": {"login": "dev", "type": "User"}, "body": "Actually, why was this declined?"}
    gh = FakeGitHub(make_pr(state="closed"), [
        {"id": 1, "user": {"login": "github-actions[bot]"}, "body": "declined" + C.marker(st)},
        edited_c,
    ])
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (
        {"intent": "clarification", "needs_maintainer": True, "rereview": False, "reply": "", "maintainer_note": ""}, {}))
    assert M.handle_comments(gh, gh.pr, None, edited_comment=edited_c)["result"] == "escalated"


def test_needs_maintainer_overrides_quiet_intent(monkeypatch):
    st = {"v": 2, "decision": "decline", "sha": "abc", "last_comment_id": 1}
    comments = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "declined" + C.marker(st)},
                {"id": 2, "user": {"login": "dev"}, "body": "Thanks, though I think this violates policy."}]
    gh = FakeGitHub(make_pr(state="closed"), comments)
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (
        {"intent": "acknowledgement", "needs_maintainer": True, "rereview": False, "reply": "", "maintainer_note": ""}, {}))
    assert M.handle_comments(gh, gh.pr, None)["result"] == "escalated"


def test_in_run_flood_cap_prevents_multiple_escalations_in_one_sweep(monkeypatch):
    from datetime import datetime, timezone
    u = {"login": "spammer", "id": 777, "type": "User"}
    iss1 = make_issue(number=201, title="Add Spam 1", body="https://spam1.example", user=u)
    iss2 = make_issue(number=202, title="Add Spam 2", body="https://spam2.example", user=u)
    gh = FakeGitHub(make_pr(), issues=[iss1, iss2])
    gh.open_issues = [iss1, iss2]
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    # Seed prior declined item #100 so both #201 and #202 hit repeat_gate
    prior_100 = {"number": 100, "title": "Add Spam 0", "body": "", "state": "closed", "state_reason": "not_planned",
                 "labels": [{"name": "pr-bot:declined"}], "user": u, "created_at": "2026-12-01T00:00:00Z"}
    monkeypatch.setattr(M, "list_prs", lambda g: [prior_100])
    monkeypatch.setattr(M, "gather_issue", lambda g, iss, **k: {
        "issue": {"number": iss["number"], "title": iss["title"], "body": iss["body"], "author_association": "NONE", "labels": []},
        "as_of": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "author": u, "urls": [iss["body"]], "allowed_urls": [], "repos": [], "duplicates": [],
        "list_sections": [], "author_prior_prs": [{"number": 100, "disposition": "declined", "state": "closed"}],
        "related_prior_prs": [], "hard_findings": [], "link_check": [], "alert_match": False,
    })
    res = M.run(gh, "schedule", {}, [], None)
    assert [r["result"] for r in res] == ["escalated", "declined"]
    assert "#201" in gh.comments_by_num[202][-1]["body"]


def test_review_cap_escalates_and_never_stale_closes_unreviewed_sha():
    st = {"v": 2, "decision": "request_changes", "sha": "old_sha", "llm_reviews": 3, "last_comment_id": 1}
    comments = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "fix" + C.marker(st)}]
    gh = FakeGitHub(make_pr(head={"sha": "new_sha", "label": "dev:x"},
                            labels=[{"name": "pr-bot:changes-requested"}], updated_at="2026-01-01T00:00:00Z"),
                    comments)
    assert M.handle_stale(gh, gh.pr) is None  # new_sha was never reviewed, so do NOT stale-close!
    assert M.handle_review(gh, gh.pr, None, "synchronize")["result"] == "escalated (review cap)"


def test_early_withdrawal_before_first_review_closes_without_merging(monkeypatch):
    gh = FakeGitHub(make_pr(), [{"id": 1, "user": {"login": "dev"}, "body": "Nevermind, please close this PR."}])
    monkeypatch.setattr(M, "review_pr", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not review")))
    assert M.handle_review(gh, gh.pr, None, "opened")["result"] == "closed (withdrawn)"
    assert gh.pr["state"] == "closed"


def test_pre_bot_closed_comment_after_owner_reply_is_skipped(monkeypatch):
    comments = [
        {"id": 4, "user": {"login": "dev"}, "body": "Why?"},
        {"id": 5, "user": {"login": "shospodarets"}, "body": "Please drop a pr, thank you"},
    ]
    gh = FakeGitHub(make_pr(state="closed"), comments)
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    assert M.handle_comments(gh, gh.pr, None)["result"] == "no new comments after maintainer"


def test_owner_bot_review_persists_repeat_cleared_across_push(monkeypatch):
    st = {"v": 2, "decision": "escalate", "sha": "s1", "last_comment_id": 1}
    comments = [{"id": 1, "user": {"login": "github-actions[bot]"}, "body": "esc" + C.marker(st)},
                {"id": 2, "user": {"login": "shospodarets"}, "body": "/bot review"}]
    seen = []
    def fake_rev(*a, **k):
        seen.append(k.get("skip_repeat"))
        kind = "request_changes" if len(seen) == 1 else "merge"
        return M.Action(kind, "Fix lint." if kind == "request_changes" else "Fixed.", changes=["lint"], gate=kind), {}, {"decision": kind}, {}
    monkeypatch.setattr(M, "review_pr", fake_rev)
    monkeypatch.setattr(M, "list_prs", lambda g: [])
    monkeypatch.setattr(M, "dispatch_pages", lambda g: True)
    gh = FakeGitHub(make_pr(head={"sha": "s1", "label": "dev:x"}, labels=[{"name": "needs-maintainer"}]), comments)
    monkeypatch.setattr(M, "wait_mergeable", lambda g, n: g.pr)
    assert M.handle_comments(gh, gh.pr, None)["result"] == "changes-requested"
    # Now contributor pushes s2 -> repeat_cleared persists so repeat_gate stays skipped!
    gh.pr["head"]["sha"] = "s2"
    gh.pr["labels"] = [{"name": "pr-bot:changes-requested"}]
    assert M.handle_review(gh, gh.pr, None, "synchronize")["result"] == "merged"
    assert seen == [True, True]


def test_author_closed_pr_or_issue_is_never_merged_or_queued(monkeypatch):
    gh = FakeGitHub(make_pr(state="closed"), issues=[make_issue(state="closed")])
    monkeypatch.setattr(M, "review_pr", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not review")))
    monkeypatch.setattr(M, "review_issue_item", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not review")))
    assert M.handle_review(gh, gh.pr, None, "opened")["result"] == "closed"
    assert M.handle_issue_review(gh, gh.issues_by_num[103], "opened")["result"] == "closed"


def test_triage_cap_runs_before_paid_llm_call_while_trivial_thanks_is_free(monkeypatch):
    st = {"v": 2, "decision": "decline", "sha": "abc", "last_comment_id": 1, "triage_calls": 6}
    # Trivial thanks costs 0 LLM calls and stays quiet even at triage_calls == 6
    gh = FakeGitHub(make_pr(state="closed"), [
        {"id": 1, "user": {"login": "github-actions[bot]"}, "body": "declined" + C.marker(st)},
        {"id": 2, "user": {"login": "dev"}, "body": "Fair enough, thanks!"},
    ])
    monkeypatch.setattr("bot.llm.triage_comment", lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not call llm")))
    assert M.handle_comments(gh, gh.pr, None)["result"] == "no reply (acknowledgement)"

    # Non-trivial comment at triage_calls == 6 escalates BEFORE calling LLM!
    gh2 = FakeGitHub(make_pr(state="closed"), [
        {"id": 1, "user": {"login": "github-actions[bot]"}, "body": "declined" + C.marker(st)},
        {"id": 2, "user": {"login": "dev"}, "body": "Still wondering about this long edge case..."},
    ])
    assert M.handle_comments(gh2, gh2.pr, None)["result"] == "escalated (triage cap)"


def test_issue_apply_fails_closed_when_lint_hashes_missing(tmp_path, monkeypatch):
    iss = make_issue(title="Add CoolAuth", body="https://github.com/cool/auth",
                     user={"login": "alice", "id": 42, "type": "User"})
    gh = FakeGitHub(make_pr(), issues=[iss])
    monkeypatch.setattr(M, "ensure_labels", lambda g: None)
    add_file = tmp_path / "additions.json"
    add_file.write_text(json.dumps([{
        "number": 103, "author": "alice", "digest": M.digest(iss), "expected_state": "open",
        "reason": "Meets bar.", "section": "Tooling— Authentication and Authorization",
        "line": "- [CoolAuth](https://github.com/cool/auth) - Open-source auth.", "name": "CoolAuth",
        "url": "https://github.com/cool/auth", "state": {"v": 2, "last_comment_id": 0},
    }]))
    lint_dir = tmp_path / "issue-lint"
    lint_dir.mkdir()
    (lint_dir / "lint-issue-103.json").write_text(json.dumps({"number": 103, "ok": True, "summary": ""}))
    applied = M.apply_issue_additions(gh, str(add_file), str(lint_dir))
    assert applied[0]["result"].startswith("deferred")
    assert not any(w["method"] == "PUT" and "/contents/README.md" in w["path"] for w in gh.writes)



