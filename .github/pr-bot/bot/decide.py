"""Combine deterministic gates with Claude's review into one action.

Claude proposes; this module disposes. A merge or issue addition always needs hard evidence the code can
check per entry, so a persuasive body or a prompt-injected web page cannot talk the bot into adding an
unproven entry. Normal submissions ALWAYS resolve themselves (merge/add, request_changes, or decline with
a short reason). Escalations are reserved strictly for Serg's explicit exceptions: repeatable submitters/items,
clarification requests, complaints/appeals, legal/abuse/takedown/security concerns, or repo bug reports.
"""
from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .readme import (build_readme_entry, entry_key_name_str, evidence_site_key, exact_host, extract_urls,
                     github_repo, has_path_traversal, is_shared_host, is_subdomain_tenant, normalize_url,
                     registrable_domain, url_scheme)
from .signals import HARD_LEGAL_ABUSE_RE, link_status, parse_ts

STAR_BAR = 50
FEEDBACK_BAR = 5
ARTICLE_MIN_CONFIDENCE = 0.8
# False = escalate repeat submitter when prior item was turned down/escalated/open OR on a 2nd independent addition
# (allows a 1-time follow-up maintenance edit like PR #89 to self-resolve). Set True to escalate on ANY prior item.
REPEAT_SUBMITTER_ANY_PRIOR = False
FLOOD_WINDOW_DAYS = 30

SENSITIVE_PATH_PREFIXES = (".github/", ".husky/")
SENSITIVE_FILES = {"package.json", "package-lock.json", "mkdocs.yml", "requirements.txt", "LICENSE", ".lintstagedrc",
                   ".editorconfig", ".gitignore", "CONTRIBUTING.md"}
HTML_TAG_RE = re.compile(r"</?\s*[a-zA-Z]|<!--")
MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]*)\)")
BUG_REPORT_RE = re.compile(
    r"\b(broken\s+link|dead\s+link|404|incorrect\s+link|wrong\s+link|fix\s+link|typo|bug|error|"
    r"doesn'?t\s+work|not\s+working|outdated\s+link|links\s+in\s+readme|"
    r"malware|phishing|scam|hijack\w*|compromised|vulnerab\w*|complaint|unfair|remove|take ?down)\b", re.I,
)
CODE_FORGE_HOSTS = {"github.com", "gitlab.com", "bitbucket.org", "codeberg.org"}


@dataclass
class Action:
    kind: str                      # merge | add_entry | invite_pr | decline | request_changes | escalate | skip | defer
    public_reason: str = ""
    note: str = ""
    changes: list[str] = field(default_factory=list)
    duplicate_of: dict | None = None
    proposed_entry: dict | None = None
    flood_of: int | None = None
    gate: str = ""


def _is_sensitive_file(path: str) -> bool:
    return path in SENSITIVE_FILES or any(path.startswith(p) for p in SENSITIVE_PATH_PREFIXES)


def _recent_or_open_escalation(items: list[dict], now_ts: datetime | None = None) -> int | None:
    """Flood cap: return the number of any open needs-maintainer item or escalation within 30 days."""
    ref = now_ts or datetime.now(timezone.utc)
    for item in items:
        if item.get("disposition") != "escalated":
            continue
        if item.get("state") == "open":
            return item["number"]
        ts = parse_ts(item.get("updated_at") or item.get("created_at"))
        if ts and (ref - ts) < timedelta(days=FLOOD_WINDOW_DAYS):
            return item["number"]
    return None


def repeat_gate(ev: dict, is_addition: bool, is_exact_first_duplicate: bool = False,
                skip_repeat: bool = False, in_run_escalation: int | None = None) -> Action | None:
    """Escalate repeatable submitters or repeatable items to Serg, with a per-submitter & per-item flood cap."""
    if skip_repeat:
        return None
    now_ts = parse_ts(ev.get("as_of")) or datetime.now(timezone.utc)
    prior_author = ev.get("author_prior_prs") or []
    prior_item = ev.get("related_prior_prs") or []

    author_flood = in_run_escalation or _recent_or_open_escalation(prior_author, now_ts)
    item_flood = _recent_or_open_escalation(prior_item, now_ts)

    # 1. Repeatable item (only for new additions, never for maintenance edits of existing entries)
    if is_addition and prior_item:
        flagged_items = [p for p in prior_item if p.get("disposition") in ("declined", "escalated", "open")]
        if flagged_items:
            flood_num = author_flood or item_flood
            if flood_num is not None:
                return Action("decline", flood_of=flood_num, gate="repeat flood cap",
                              note=f"Repeat item already covered by escalation #{flood_num}")
            refs = ", ".join(f"#{p['number']}" for p in flagged_items[:3])
            return Action(
                "escalate",
                f"this project was already submitted before ({refs})",
                f"Repeatable item matching prior {refs}",
                gate="repeatable item",
            )

    # 2. Repeatable submitter
    if prior_author or in_run_escalation is not None:
        meaningful = [p for p in prior_author if p.get("disposition") != "completed_issue"]
        turned_down = [p for p in meaningful if p.get("disposition") in ("declined", "escalated", "open")]
        should_escalate = False
        if in_run_escalation is not None:
            should_escalate = True
        elif REPEAT_SUBMITTER_ANY_PRIOR and meaningful:
            should_escalate = True
        elif turned_down:
            should_escalate = True
        elif is_addition and meaningful and not is_exact_first_duplicate:
            should_escalate = True

        if should_escalate:
            if author_flood is not None:
                return Action("decline", flood_of=author_flood, gate="repeat flood cap",
                              note=f"Repeat submitter already escalated in #{author_flood}")
            relevant = turned_down or meaningful
            refs = ", ".join(f"#{p['number']}" for p in relevant[:3])
            return Action(
                "escalate",
                f"this contributor has earlier submissions on this repo ({refs})",
                f"Repeatable submitter matching prior {refs}",
                gate="repeatable submitter",
            )
    return None


def _exact_duplicates(ev: dict) -> list[dict]:
    return [
        d for d in ev["entries"].get("duplicates") or []
        if (normalize_url(d["added"]["url"]) and normalize_url(d["added"]["url"]) == normalize_url(d["existing"]["url"]))
        or (d["added"].get("github_repo")
            and d["added"]["github_repo"].lower() == (d["existing"].get("github_repo") or "").lower())
    ]


def pre_llm(ev: dict, owner: str, skip_repeat: bool = False, in_run_escalation: int | None = None) -> Action | None:
    """Deterministic PR gates that decide without a model call. Returns None when Claude should review."""
    pr = ev["pr"]
    if pr.get("draft"):
        return Action("skip", gate="draft")
    if pr.get("author_association") in ("OWNER", "MEMBER", "COLLABORATOR") or ev["author"]["login"].lower() == owner:
        return Action("skip", gate="maintainer PR")

    injected = [h for h in ev.get("hard_findings", []) if h.startswith("hidden instructions")]
    if injected:
        return Action("decline", "This PR contains hidden text addressed to automated reviewers, so it cannot be "
                      "accepted.", injected[0], gate="prompt injection")

    entries = ev["entries"]
    added = entries.get("added") or []
    removed = entries.get("removed") or []
    modified = entries.get("modified") or []
    exact = _exact_duplicates(ev)
    is_exact_all_dup = bool(exact and len(exact) == len(added) and not modified and not removed)

    # Pure removal with unambiguous legal/takedown/security language escalates (respecting flood cap)
    if removed and HARD_LEGAL_ABUSE_RE.search(f"{pr.get('title') or ''}\n{pr.get('body') or ''}"):
        now_ts = parse_ts(ev.get("as_of")) or datetime.now(timezone.utc)
        flood = in_run_escalation or _recent_or_open_escalation(ev.get("author_prior_prs") or [], now_ts)
        if flood is not None:
            return Action("decline", flood_of=flood, gate="repeat flood cap", note=f"Flood capped by #{flood}")
        names = ", ".join(e["name"] for e in removed)
        return Action("escalate", "it requests removing an existing entry for a legal, takedown, or security reason",
                      f"Alert-flagged removal: {names}", gate="removal alert")

    rep = repeat_gate(ev, is_addition=bool(added), is_exact_first_duplicate=is_exact_all_dup,
                      skip_repeat=skip_repeat, in_run_escalation=in_run_escalation)
    if rep:
        return rep

    if not ev["readme_only"]:
        files = ev.get("files") or []
        other_files = [f for f in files if f != "README.md"]
        if "README.md" not in files or any(_is_sensitive_file(f) for f in other_files):
            return Action(
                "decline",
                "This repository only accepts automated contributions to `README.md`. "
                "If this is an intentional repository maintenance fix, please reply here to flag the maintainer.",
                "Changes non-README files: " + ", ".join(files),
                gate="non-readme files",
            )
        return Action(
            "request_changes",
            "Please keep this PR limited to `README.md` only:",
            "Includes extra non-README files: " + ", ".join(other_files),
            changes=[f"Remove unrelated file changes ({', '.join(other_files[:5])}) so only `README.md` is modified."],
            gate="extra non-readme files",
        )

    if is_exact_all_dup:
        return Action("decline", duplicate_of=exact[0]["existing"], gate="exact duplicate",
                      note=f"Already listed: {exact[0]['existing']['name']}")
    if exact and len(added) > 1:
        dup_names = ", ".join(d["existing"]["name"] for d in exact[:3])
        return Action(
            "request_changes",
            "Part of this PR duplicates an entry already on the list:",
            f"Multi-entry PR includes existing entries: {dup_names}",
            changes=[f"Remove the duplicate entry ({dup_names}) and keep only new additions."],
            gate="partial duplicate",
        )

    # Check raw HTML/XSS across BOTH non-entry lines AND added/modified entry lines!
    other_add = [l for l in entries.get("other_added_lines") or [] if l.strip()]
    other_rem = [l for l in entries.get("other_removed_lines") or [] if l.strip()]
    all_new_raw = other_add + [e.get("raw", "") for e in added] + [m["new"].get("raw", "") for m in modified]
    if any(HTML_TAG_RE.search(l) for l in all_new_raw):
        return Action(
            "decline",
            "Raw HTML or hidden markup is not allowed in `README.md` list submissions.",
            "Raw HTML added to README",
            gate="raw html",
        )

    # Reject non-http(s) entry URL schemes, path-traversal dot segments, markdown XSS, and extra embedded links
    for e in added:
        raw = e.get("raw", "")
        md_targets = MD_LINK_RE.findall(raw)
        all_targets = [e.get("url", "")] + md_targets
        if any(url_scheme(t) not in ("http", "https") or has_path_traversal(t) for t in all_targets if t is not None):
            return Action("decline", "Only clean public `http://` or `https://` links without path-traversal segments are allowed.",
                          f"Invalid URL or markdown link in entry: {e.get('name')}", gate="invalid url scheme")
        if len(md_targets) > 1 or len(extract_urls(raw)) > 1:
            return Action(
                "request_changes",
                "Each list entry should contain only one primary link:",
                f"Multiple URLs in entry: {e.get('name')}",
                changes=["Keep a single primary link in `- [Name](URL) - Short description.` without extra links in the description."],
                gate="extra links in entry",
            )
    for m in modified:
        raw = m["new"].get("raw", "")
        old_raw = m["old"].get("raw", "")
        md_targets = MD_LINK_RE.findall(raw)
        all_targets = [m["new"].get("url", "")] + md_targets
        if any(url_scheme(t) not in ("http", "https") or has_path_traversal(t) for t in all_targets if t is not None):
            return Action("decline", "Only clean public `http://` or `https://` links without path-traversal segments are allowed.",
                          f"Invalid URL or markdown link in modified entry: {m['new'].get('name')}", gate="invalid url scheme")
        old_md_cnt = len(MD_LINK_RE.findall(old_raw))
        old_u_cnt = len(extract_urls(old_raw))
        if len(md_targets) > max(1, old_md_cnt) or len(extract_urls(raw)) > max(1, old_u_cnt):
            return Action(
                "request_changes",
                "Each list entry should contain only one primary link:",
                f"Extra URL added to modified entry: {m['new'].get('name')}",
                changes=["Keep only the entry's primary link without adding extra links to the description."],
                gate="extra links in entry",
            )

    if other_rem:
        return Action(
            "request_changes",
            "This PR deletes headings or non-entry lines from `README.md`:",
            "Non-entry lines removed: " + " | ".join(other_rem[:3])[:300],
            changes=["Restore the deleted headings/non-entry lines and limit the diff to list entries only."],
            gate="non-entry removals",
        )
    if other_add:
        return Action(
            "request_changes",
            "This PR edits `README.md` outside the standard bullet-list entry format:",
            "Non-entry lines added: " + " | ".join(other_add[:3])[:300],
            changes=["Format additions as `- [Name](URL) - Short description.` under an existing section without adding extra prose or headings."],
            gate="non-entry changes",
        )

    if removed:
        old_checks = {lk.get("old_url"): lk for lk in ev.get("old_link_check") or []}
        all_dead = all(
            (old_checks.get(e["url"]) or {}).get("status") in (404, 410)
            or (old_checks.get(e["url"]) or {}).get("broken")
            for e in removed
        )
        if not all_dead:
            names = ", ".join(e["name"] for e in removed[:3])
            return Action(
                "decline",
                f"This PR removes existing live list entries ({names}). Existing working entries are not removed "
                "automatically; if an entry should be taken down or corrected, please reply with the reason.",
                f"Removes live entries: {names}",
                gate="removes live entries",
            )

    if not added and not modified and not removed:
        return Action(
            "decline",
            "This PR does not add or update a list entry in `README.md`. Please use `- [Name](URL) - Short description.` "
            "under an existing section.",
            "No list entry detected",
            gate="no entry",
        )
    return None


def _entry_same_destination_or_redirect(m: dict, old_by_url: dict[str, dict]) -> bool:
    """True ONLY when a modified entry stays on the exact same project destination, or the OLD URL itself
    authoritatively redirects to the NEW URL, or both GitHub repos share the same repository ID."""
    old_u, new_u = m["old"]["url"], m["new"]["url"]
    if normalize_url(old_u) and normalize_url(old_u) == normalize_url(new_u):
        return True
    old_gh, new_gh = github_repo(old_u), github_repo(new_u)
    lk = old_by_url.get(old_u) or {}
    if old_gh and new_gh:
        return old_gh.lower() == new_gh.lower() or bool(lk.get("same_github_repo_id"))
    if is_shared_host(old_u) or is_shared_host(new_u):
        # Shared hosts (youtube.com/watch, js.org, artifacthub.io, npmjs.com, etc.): only allow same
        # per-tenant subdomain (e.g. alice.github.io/a -> alice.github.io/b); never swap items or tenants!
        return (is_subdomain_tenant(old_u) and is_subdomain_tenant(new_u)
                and exact_host(old_u) == exact_host(new_u))
    if exact_host(old_u) and exact_host(old_u) == exact_host(new_u):
        return True
    final_u = lk.get("final_url") or ""
    if final_u and exact_host(final_u) == exact_host(new_u) and not is_shared_host(new_u):
        return True
    return False


def same_host_link_fix(ev: dict) -> bool:
    """True ONLY when a PR modifies existing entries without swapping destinations to an unrelated host/item."""
    mods = ev["entries"].get("modified") or []
    added = ev["entries"].get("added") or []
    removed = ev["entries"].get("removed") or []
    if not mods or added or removed:
        return False
    old_by_url = {lk.get("old_url"): lk for lk in ev.get("old_link_check") or []}
    return all(_entry_same_destination_or_redirect(m, old_by_url) for m in mods)


def _rename_verified(ev: dict, review: dict) -> tuple[bool, str]:
    """EVERY modified entry whose destination changed (whether same name OR rename_candidate!) needs either
    deterministic continuity proof (same-host / old-URL redirect / GitHub repo ID) OR official retrieved rebrand
    evidence plus proven popularity for the new destination."""
    mods = ev["entries"].get("modified") or []
    if not mods:
        return True, ""
    old_by_url = {lk.get("old_url"): lk for lk in ev.get("old_link_check") or []}
    changed_dest = [m for m in mods if not _entry_same_destination_or_redirect(m, old_by_url)]
    if not changed_dest:
        return True, "destination continuity verified"
    if len(changed_dest) > 1:
        return False, "multiple unrelated destination changes in a single PR require separate PRs with per-entry continuity"
    seen = {normalize_url(u) for u in review.get("_seen_urls") or []}
    ev_url = (review.get("rename_evidence_url") or "").strip()
    if review.get("verified_rename") and ev_url and normalize_url(ev_url) in seen:
        new_entries = [m["new"] for m in changed_dest]
        ok, why = popularity_proven(ev, review, entries_override=new_entries)
        if ok:
            return True, f"verified rebrand ({ev_url}) and {why}"
        return False, f"rename announced at {ev_url} but popularity bar not proven ({why})"
    return False, "could not deterministically verify continuity or official rename for the changed URL"


def _vendor_domains(ev: dict, entries: list[dict]) -> set[str]:
    doms = set()
    for e in entries:
        u = e.get("url") or ""
        if u and not e.get("github_repo"):
            d = registrable_domain(u)
            if d:
                doms.add(d)
    for r in ev.get("repos") or []:
        if r.get("homepage"):
            d = registrable_domain(r["homepage"])
            if d:
                doms.add(d)
    return {d for d in doms if d}


def _repo_passes(r: dict) -> bool:
    return bool(
        r.get("exists")
        and (r.get("stars_as_of") or r.get("stars_now", 0)) >= STAR_BAR
        and not r.get("fake_star_flags")
        and not r.get("archived")
    )


def _unique_independent_evidence(ev: dict, review: dict, entries: list[dict],
                                 entry_name_filter: str | None = None) -> tuple[int, int]:
    """Count distinct retrieved independent URLs and distinct sites (excluding vendor domains & code forges)."""
    vendor = _vendor_domains(ev, entries)
    owners = {r["repo"].split("/")[0].lower() for r in ev.get("repos") or [] if "/" in (r.get("repo") or "")}
    seen = {normalize_url(u) for u in review.get("_seen_urls") or [] if normalize_url(u)}
    uniq_urls: set[str] = set()
    sites: set[str] = set()
    target_key = entry_key_name_str(entry_name_filter or "") if entry_name_filter else ""
    for item in review.get("independent_evidence") or []:
        if target_key:
            ename_key = entry_key_name_str(item.get("entry_name") or "")
            if not ename_key or ename_key != target_key:
                continue
        url = item.get("url", "")
        nu = normalize_url(url)
        if not nu or nu not in seen or nu in uniq_urls:
            continue
        host = exact_host(url)
        if not host or host in CODE_FORGE_HOSTS:
            continue  # code-hosting repos go through the 50-star check, never independent user feedback
        dom = registrable_domain(url)
        if not dom or dom in vendor:
            continue
        if any(host == f"{o}.github.io" for o in owners):
            continue
        site = evidence_site_key(url)
        if not site:
            continue
        uniq_urls.add(nu)
        sites.add(site)
    return len(uniq_urls), len(sites)


def _repo_matches_entry(r: dict, e: dict) -> bool:
    """Strict per-entry repository match: exact GitHub repo slug or verified matched_entry_urls."""
    if not r.get("linked_to_entry", True):
        return False
    e_url = e.get("url") or ""
    e_gh = (e.get("github_repo") or github_repo(e_url) or "").lower()
    r_slug = (r.get("repo") or "").lower()
    if e_gh and r_slug == e_gh:
        return True
    matched_urls = {normalize_url(u) for u in r.get("matched_entry_urls") or [] if normalize_url(u)}
    if e_url and normalize_url(e_url) in matched_urls:
        return True
    # Backward-compatible support for unit-test dicts without matched_entry_urls ONLY when homepage matches
    if not r.get("matched_entry_urls") and e_url and r.get("homepage") and exact_host(r["homepage"]) == exact_host(e_url):
        return True
    return False


def popularity_proven(ev: dict, review: dict, entries_override: list[dict] | None = None) -> tuple[bool, str]:
    """Verify popularity strictly PER ENTRY so no repo or evidence set can vouch for an unrelated entry."""
    if entries_override is not None:
        entries = entries_override
    else:
        entries = (ev.get("entries") or {}).get("added", []) + [m["new"] for m in (ev.get("entries") or {}).get("modified", [])]
    repos = ev.get("repos") or []
    if not entries:
        return False, "no candidate entry to verify"

    reasons = []
    multi = len(entries) > 1
    for e in entries:
        matched_repo = next((r for r in repos if _repo_matches_entry(r, e) and _repo_passes(r)), None)
        if matched_repo:
            reasons.append(f"{matched_repo['repo']} ({matched_repo.get('stars_as_of') or matched_repo['stars_now']} stars)")
            continue
        cnt, sites = _unique_independent_evidence(ev, review, entries, entry_name_filter=e.get("name") if multi else None)
        if cnt >= FEEDBACK_BAR and sites >= 3:
            reasons.append(f"{cnt} independent links across {sites} sites")
            continue
        label = e.get("name") or e.get("url") or "entry"
        return False, f"{label}: no matching repository with 50+ organic stars and fewer than 5 distinct independent usage sources"
    return True, "; ".join(reasons)


def _deterministic_decline_reason(ev: dict, why: str, entries: list[dict] | None = None) -> str:
    target_entries = entries or []
    for r in ev.get("repos") or []:
        if target_entries and not any(_repo_matches_entry(r, e) for e in target_entries):
            continue
        if not r.get("linked_to_entry", True):
            continue
        if not r.get("exists"):
            return f"The linked repository `{r['repo']}` could not be found, so I cannot add it right now."
        if r.get("archived"):
            return f"The linked repository `{r['repo']}` is archived, so I am passing on adding it to the list."
        if r.get("fake_star_flags"):
            return (f"The organic adoption of `{r['repo']}` could not be confirmed yet, so let's postpone adding it "
                    "until broader independent community usage is established.")
        stars = r.get("stars_as_of") or r.get("stars_now", 0)
        if stars < STAR_BAR:
            age = r.get("age_days_as_of")
            age_txt = f" and is {age} days old" if age is not None and age < 90 else ""
            return (f"`{r['repo']}` currently has {stars} stars{age_txt}, which is below the 50-star threshold, "
                    "and fewer than 5 independent public usage feedbacks could be verified yet. Let's please postpone "
                    "the addition until traction grows.")
    return ("I could not confirm 50+ organic GitHub stars or at least 5 independent public user feedbacks for this "
            "project yet. Let's please postpone adding it until public adoption is easier to verify.")


def duplicate_gate(ev: dict, note: str = "") -> Action | None:
    exact = _exact_duplicates(ev)
    if exact:
        return Action("decline", duplicate_of=exact[0]["existing"], gate="exact duplicate",
                      note=f"Already listed: {exact[0]['existing']['name']}")
    if ev["entries"].get("duplicates"):
        return Action("decline", duplicate_of=ev["entries"]["duplicates"][0]["existing"], gate="duplicate", note=note)
    return None


def lint_gate(ev: dict, note: str = "") -> Action | None:
    lint = ev.get("lint") or {}
    if not ev.get("lint"):
        return Action("defer", "", "No awesome-lint result for this commit yet", gate="lint pending")
    if lint.get("ok") is False:
        return Action("request_changes", "The entry looks good, but the README linter (awesome-lint) fails on "
                      "this change:", note,
                      changes=[f"Fix the awesome-lint error: {lint.get('summary') or 'see the failed check'}"],
                      gate="merge blocked by lint")
    return None


def changed_since_approval(ev: dict) -> Action | None:
    gone = [h for h in ev.get("hard_findings", []) if h.startswith(("broken link", "blocked link"))]
    gone += [f"{r['repo']} is {'archived' if r.get('exists') else 'gone'}" for r in ev.get("repos", [])
             if r.get("linked_to_entry") and (not r.get("exists") or r.get("archived"))]
    if gone:
        return Action(
            "decline",
            "Since the earlier approval, the linked page or repository became unavailable or archived "
            f"({'; '.join(gone[:2])}), so I am closing this PR for now.",
            ("Changed since approval: " + "; ".join(gone))[:300],
            gate="changed since approval",
        )
    return None


def post_llm(ev: dict, review: dict) -> Action:
    """Turn Claude's PR proposal into a deterministic action. Always resolves except genuine legal/security."""
    if review.get("legal_or_security_concern"):
        detail = (review.get("concern_detail") or review.get("maintainer_note") or "legal, abuse, or security concern").strip()
        return Action("escalate", "it raises a legal, takedown, abuse, or security concern", detail,
                      gate="legal or security concern")

    decision = review["decision"]
    conf = float(review.get("confidence") or 0)
    reason = (review.get("reason_for_submitter") or "").strip()
    note = (review.get("maintainer_note") or "").strip()
    category = review.get("category")

    if decision == "merge":
        if review.get("is_duplicate_of_existing") and ev["entries"].get("duplicates"):
            return Action("decline", duplicate_of=ev["entries"]["duplicates"][0]["existing"],
                          note=note, gate="confirmed duplicate")
        bad_links = [h for h in ev.get("hard_findings", []) if h.startswith(("broken link", "blocked link"))]
        if bad_links:
            return Action(
                "request_changes",
                "The linked URL could not be reached or is not a public web URL:",
                note,
                changes=[f"Fix the link ({bad_links[0]})."],
                gate="broken link",
            )
        ren_ok, ren_why = _rename_verified(ev, review)
        if not ren_ok:
            return Action(
                "decline",
                f"I could not verify that this replaces the existing entry with an official rename ({ren_why}). "
                "If this is an official rebrand, please reply with a link to the announcement.",
                note,
                gate="unverified rename",
            )
        old_by_url = {lk.get("old_url"): lk for lk in ev.get("old_link_check") or []}
        # Only demand popularity proof for newly added entries + modified entries whose destination changed!
        # A PR that adds a valid 50+ star tool AND fixes a typo on an existing entry should not decline.
        entries_needing_proof = list(ev["entries"].get("added") or []) + [
            m["new"] for m in ev["entries"].get("modified") or []
            if not _entry_same_destination_or_redirect(m, old_by_url)
        ]
        entries = entries_needing_proof
        links_github = any(e.get("github_repo") for e in entries)
        in_tooling = any((e.get("section") or "").lower().startswith("tooling") for e in entries)
        is_pure_edit = (not entries) and (bool(ev["entries"].get("modified")) or bool(ev["entries"].get("removed")))
        needs_bar = (
            not is_pure_edit
            and (category in ("tool", "list") or links_github or in_tooling
                 or any(any(_repo_matches_entry(r, e) for e in entries) for r in ev.get("repos") or []))
        )
        proof_why = ""
        if needs_bar:
            ok, proof_why = popularity_proven(ev, review, entries_override=entries)
            if not ok:
                return Action(
                    "decline",
                    _deterministic_decline_reason(ev, proof_why, entries=entries),
                    f"Hard bar not proven ({proof_why}). {note}".strip(),
                    gate="decline: bar not met",
                )
        elif not is_pure_edit and conf < ARTICLE_MIN_CONFIDENCE:
            return Action(
                "decline",
                "I could not confirm sufficient independent community credibility for this resource yet, so let's "
                "postpone adding it for now.",
                f"Article/resource below quality bar ({conf:.2f}). {note}".strip(),
                gate="decline: article bar not met",
            )
        if not reason:
            reason = (f"Added after verifying {proof_why}." if proof_why
                      else "Merged the verified update to the list.")
        return lint_gate(ev, note) or Action("merge", reason, note, gate="merge")

    if decision == "decline":
        if review.get("is_duplicate_of_existing") and ev["entries"].get("duplicates"):
            return Action("decline", duplicate_of=ev["entries"]["duplicates"][0]["existing"], note=note, gate="duplicate")
        return Action("decline", reason or "This submission does not meet the list criteria yet.", note, gate="decline")

    if decision == "request_changes":
        changes = [c for c in review.get("requested_changes") or [] if c.strip()]
        if not changes:
            changes = [reason or "Please update the entry formatting to match CONTRIBUTING.md."]
        return Action("request_changes", reason, note, changes=changes, gate="request changes")

    return Action("decline", reason or "This submission does not meet the list criteria yet.", note, gate="decline")


# -- Issue decision gates ------------------------------------------------------------------

def pre_llm_issue(ev: dict, owner: str, skip_repeat: bool = False,
                  in_run_escalation: int | None = None) -> Action | None:
    """Deterministic Issue gates before calling Claude."""
    issue = ev["issue"]
    labels = set(issue.get("labels") or [])
    if "pr-bot:health" in labels:
        return Action("skip", gate="health issue")
    if issue.get("author_association") in ("OWNER", "MEMBER", "COLLABORATOR") or ev["author"]["login"].lower() == owner:
        return Action("skip", gate="maintainer issue")

    injected = [h for h in ev.get("hard_findings", []) if h.startswith("hidden instructions")]
    if injected:
        return Action("decline", "This issue contains hidden text addressed to automated reviewers, so it cannot be "
                      "accepted.", injected[0], gate="prompt injection")

    title_body = f"{issue.get('title') or ''}\n{issue.get('body') or ''}"
    now_ts = parse_ts(ev.get("as_of")) or datetime.now(timezone.utc)
    if ev.get("alert_match"):
        flood = in_run_escalation or _recent_or_open_escalation(ev.get("author_prior_prs") or [], now_ts)
        if flood is not None:
            return Action("decline", flood_of=flood, gate="repeat flood cap", note=f"Flood capped by #{flood}")
        return Action("escalate", "it mentions a removal, takedown, legal, or security notice",
                      "HARD_LEGAL_ABUSE keyword matched in issue", gate="issue alert")

    # Never pre-decline a bug/broken-link report as a duplicate or flood-close a linkless clarification appeal!
    looks_like_bug = bool(BUG_REPORT_RE.search(title_body))
    urls = ev.get("urls") or []
    dups = ev.get("duplicates") or []
    is_exact_dup = bool(dups and len(urls) <= 1 and not looks_like_bug)

    if urls and not looks_like_bug:
        rep = repeat_gate(ev, is_addition=True, is_exact_first_duplicate=is_exact_dup,
                          skip_repeat=skip_repeat, in_run_escalation=in_run_escalation)
        if rep:
            return rep

    if is_exact_dup:
        return Action("decline", duplicate_of=dups[0]["existing"], gate="exact duplicate",
                      note=f"Already listed: {dups[0]['existing']['name']}")
    return None


def post_llm_issue(ev: dict, review: dict) -> Action:
    """Turn Claude's Issue review into add_entry (Option A), invite_pr (fallback), decline, or escalate."""
    kind = review.get("issue_kind") or "suggestion"
    decision = review.get("decision") or "decline"
    conf = float(review.get("confidence") or 0)
    reason = (review.get("reason_for_submitter") or "").strip()
    note = (review.get("maintainer_note") or "").strip()
    category = review.get("category") or "tool"

    if kind in ("clarification_or_appeal", "complaint_or_legal", "bug_or_fix"):
        pub = {
            "clarification_or_appeal": "it asks for clarification or appeals an earlier decision",
            "complaint_or_legal": "it raises a complaint, takedown, legal, or security concern",
            "bug_or_fix": "it reports a bug or fix needed in the list or site",
        }[kind]
        return Action("escalate", pub, note or reason, gate=f"issue {kind}")

    if kind == "spam_or_other" or decision == "decline":
        if review.get("is_duplicate_of_existing") and ev.get("duplicates"):
            return Action("decline", duplicate_of=ev["duplicates"][0]["existing"], note=note, gate="issue duplicate")
        return Action("decline", reason or "This suggestion does not meet the list criteria yet.", note, gate="issue decline")

    if decision != "add_entry":
        return Action("decline", reason or "This suggestion does not meet the list criteria yet.", note, gate="issue decline")

    if review.get("is_duplicate_of_existing") and ev.get("duplicates"):
        return Action("decline", duplicate_of=ev["duplicates"][0]["existing"], note=note, gate="issue duplicate")

    # Unpack and bind proposed_entry BEFORE popularity check (closes borrowed-stars & vendor-exclusion bypass!)
    pe = review.get("proposed_entry") or {}
    p_name = (pe.get("name") or "").strip()
    p_url = (pe.get("url") or "").strip()
    p_desc = (pe.get("description") or "").strip()
    p_sec = (pe.get("section") or "").strip()

    if not p_url or url_scheme(p_url) not in ("http", "https") or has_path_traversal(p_url):
        return Action("decline", reason or "No valid public URL was provided for the suggested entry.", note,
                      gate="issue invalid url")

    cand_entry = [{"name": p_name or "entry", "url": p_url, "github_repo": github_repo(p_url)}]

    # Ensure EVERY proposed destination is SSRF/availability-checked (even if >3rd URL in issue body!)
    p_norm = normalize_url(p_url)
    checked_links = list(ev.get("link_check") or [])
    matched_lk = next(
        (lk for lk in checked_links
         if normalize_url(lk.get("url", "")) == p_norm or normalize_url(lk.get("final_url", "")) == p_norm),
        None,
    )
    if matched_lk is None and ev.get("_live_link_check", False):
        matched_lk = link_status(p_url)
    if matched_lk and (matched_lk.get("blocked") or matched_lk.get("status") in (404, 410) or matched_lk.get("broken")):
        return Action(
            "decline",
            f"The suggested URL (`{p_url}`) could not be reached or is not a valid public URL, so I cannot add it right now.",
            note,
            gate="issue broken link",
        )

    needs_bar = (
        category in ("tool", "list")
        or bool(github_repo(p_url))
        or p_sec.lower().startswith("tooling")
        or any(_repo_matches_entry(r, cand_entry[0]) for r in ev.get("repos") or [])
    )
    proof_why = ""
    if needs_bar:
        ok, proof_why = popularity_proven(ev, review, entries_override=cand_entry)
        if not ok:
            return Action(
                "decline",
                _deterministic_decline_reason(ev, proof_why, entries=cand_entry),
                f"Issue hard bar not proven ({proof_why}). {note}".strip(),
                gate="issue decline: bar not met",
            )
    elif conf < ARTICLE_MIN_CONFIDENCE:
        return Action(
            "decline",
            "I could not confirm sufficient independent community credibility for this resource yet, so let's "
            "postpone adding it for now.",
            f"Issue article/resource below bar ({conf:.2f}). {note}".strip(),
            gate="issue decline: article bar not met",
        )

    # Strict URL pinning + entry builder for Option A
    allowed = set(ev.get("allowed_urls") or [])
    for r in ev.get("repos") or []:
        if _repo_matches_entry(r, cand_entry[0]):
            allowed.add(normalize_url(f"https://github.com/{r['repo']}"))

    entry_line = build_readme_entry(p_name, p_url, p_desc) if (
        p_sec in (ev.get("list_sections") or [])
        and p_norm in allowed
    ) else None

    final_reason = reason or (f"Added after verifying {proof_why}." if proof_why else "The project meets the list adoption criteria.")

    if not entry_line:
        # Option B fallback: NEVER echo unpinned/rejected URLs or invalid sections!
        return Action(
            "invite_pr",
            final_reason,
            f"Fallback to PR invite (entry pinning/section check failed). {note}".strip(),
            proposed_entry={},
            gate="issue invite_pr fallback",
        )

    return Action(
        "add_entry",
        final_reason,
        note,
        proposed_entry={"name": p_name, "url": p_url, "description": p_desc, "section": p_sec, "line": entry_line},
        gate="issue add_entry",
    )
