"""Deterministic evidence about a PR or Issue, gathered from the GitHub API.

Everything here is computed "as of" a timestamp, so the same code serves live reviews
(as_of = now) and backtests of historical PRs (as_of = the PR's creation time).
"""
from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import re
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone

from .gh import GitHub, GitHubError
from .readme import (Entry, EntryDiff, canonical_item_keys, diff_entries, exact_host, extract_urls, find_duplicates,
                     github_repo, is_shared_host, normalize_url, parse_readme, sections, word_boundary_match)

ALERT_RE = re.compile(
    r"\b(remove|removal|take ?down|delete|incorrect|outdated|legal|copyright|dmca|trademark|lawyer|"
    r"unfair|complain\w*|misleading|malware|miner|hijack\w*|compromised|security|vulnerab\w*|scam|"
    r"phishing)\b", re.I,
)
# Narrow unambiguous legal/takedown regex for brand-new issues and removals (never triggers on normal
# security-tool descriptions like "for debugging and security reviews" or "phishing/malware detection").
HARD_LEGAL_ABUSE_RE = re.compile(
    r"\b(take ?down|dmca|copyright\s+infringement|cease\s+and\s+desist|trademark\s+infringement|"
    r"legal\s+notice|lawyer|crypto[- ]?miner|compromised\s+repo)\b", re.I,
)
BLOCKED_EXPLICIT_IPS = {ipaddress.ip_address("168.63.129.16")}  # Azure WireServer / metadata
PERMANENT_DNS_ERRNOS = {e for e in (getattr(socket, "EAI_NONAME", None), getattr(socket, "EAI_NODATA", None)) if e is not None}


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def iso(d: datetime | None) -> str | None:
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if d else None


@dataclass
class RepoEvidence:
    repo: str
    exists: bool = True
    repo_id: int | None = None
    stars_now: int = 0
    stars_as_of: int = 0
    forks: int = 0
    watchers: int = 0
    open_issues: int = 0
    created_at: str | None = None
    pushed_at: str | None = None
    age_days_as_of: int = 0
    stars_per_day: float = 0.0
    archived: bool = False
    fork: bool = False
    license: str | None = None
    owner_type: str | None = None
    description: str | None = None
    homepage: str | None = None
    contributors: int = 0
    releases: int = 0
    max_14d_star_share: float | None = None
    max_7d_star_share: float | None = None
    biggest_star_day: int | None = None
    stars_last_30d_as_of: int | None = None
    forkers_sampled: int = 0
    ghost_forker_share: float | None = None
    issues_and_prs_seen: int = 0
    outside_issue_authors: int = 0
    submitter_affiliated: bool = False
    affiliation_evidence: str = ""
    fake_star_flags: list[str] = field(default_factory=list)
    star_warnings: list[str] = field(default_factory=list)
    star_history_available: bool = False
    linked_to_entry: bool = False
    matched_entry_urls: list[str] = field(default_factory=list)
    source: str = "entry"  # entry | pr_body | issue_body | identified

    def summary(self) -> dict:
        return asdict(self)


@dataclass
class Evidence:
    pr: dict
    as_of: str
    author: dict
    files: list[str]
    readme_only: bool
    entries: dict
    lint: dict | None
    repos: list[RepoEvidence]
    other_urls: list[str]
    author_prior_prs: list[dict]
    related_prior_prs: list[dict]
    hard_findings: list[str]
    link_check: list[dict] = field(default_factory=list)
    old_link_check: list[dict] = field(default_factory=list)
    item_keys: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["repos"] = [r.summary() for r in self.repos]
        return d


# -- GitHub repo evidence ------------------------------------------------------------------

def star_days(gh: GitHub, repo: str, max_pages: int = 20) -> list[tuple[datetime, int]]:
    days: list[tuple[datetime, int]] = []
    for page in range(1, max_pages + 1):
        weeks = gh._request("GET", f"/repos/{repo}/stargazers/history?per_page=30&page={page}",
                            api_version="2026-03-10")[0] or []
        for w in weeks:
            start = datetime.fromtimestamp(int(w["week"]), tz=timezone.utc)
            for i, c in enumerate(w.get("days") or []):
                days.append((start + timedelta(days=i), int(c)))
        if len(weeks) < 30:
            break
    days.sort(key=lambda x: x[0])
    return days


def star_metrics(days: list[tuple[datetime, int]], as_of: datetime, stars_now: int | None = None) -> dict:
    series = [c for d, c in days if d <= as_of]
    total = sum(series)
    if stars_now is not None:
        total = max(0, stars_now - sum(c for d, c in days if d > as_of))
    if not total:
        return {"stars_as_of": 0, "max_14d_star_share": None, "max_7d_star_share": None,
                "biggest_star_day": 0, "stars_last_30d_as_of": 0}

    def best(window: int) -> int:
        run = top = 0
        for i, c in enumerate(series):
            run += c - (series[i - window] if i >= window else 0)
            top = max(top, run)
        return top

    return {"stars_as_of": total, "max_14d_star_share": round(best(14) / total, 3),
            "max_7d_star_share": round(best(7) / total, 3), "biggest_star_day": max(series),
            "stars_last_30d_as_of": sum(series[-30:])}


def ghost_forkers(gh: GitHub, repo: str, sample: int = 30) -> tuple[int, float | None]:
    forks = gh.get(f"/repos/{repo}/forks", sort="newest", per_page=sample) or []
    logins = [(f.get("owner") or {}).get("login") for f in forks if (f.get("owner") or {}).get("type") == "User"]
    logins = [l for l in logins if l][:sample]
    if len(logins) < 10:
        return len(logins), None
    fields = "createdAt followers{totalCount} following{totalCount} repositories(privacy:PUBLIC){totalCount} bio"
    query = "query {" + " ".join(f'u{i}: user(login: {json.dumps(l)}) {{ {fields} }}' for i, l in enumerate(logins)) + "}"
    data = gh.graphql(query)
    ghosts = checked = 0
    year_ago = datetime.now(timezone.utc) - timedelta(days=365)
    for u in data.values():
        if not u:
            continue
        checked += 1
        new = parse_ts(u["createdAt"]) > year_ago
        empty = (u["followers"]["totalCount"] <= 1 and u["following"]["totalCount"] <= 1
                 and u["repositories"]["totalCount"] <= 4 and not u.get("bio"))
        ghosts += int(new and empty)
    return checked, (round(ghosts / checked, 3) if checked else None)


def repo_evidence(gh: GitHub, repo: str, as_of: datetime, pr_author: str, deep: bool = True) -> RepoEvidence:
    ev = RepoEvidence(repo=repo)
    try:
        meta = gh.get(f"/repos/{repo}")
    except GitHubError as e:
        if e.status not in (404, 410, 451):
            raise
        ev.exists = False
        ev.affiliation_evidence = f"repository not found ({e.status})"
        return ev
    if meta.get("full_name") and meta["full_name"].lower() != repo.lower():
        ev.repo = meta["full_name"]
        repo = meta["full_name"]
    ev.repo_id = meta.get("id")
    created = parse_ts(meta.get("created_at"))
    ev.stars_now = meta.get("stargazers_count", 0)
    ev.forks = meta.get("forks_count", 0)
    ev.watchers = meta.get("subscribers_count", 0)
    ev.open_issues = meta.get("open_issues_count", 0)
    ev.created_at = meta.get("created_at")
    ev.pushed_at = meta.get("pushed_at")
    ev.age_days_as_of = max(0, (as_of - created).days) if created else 0
    ev.stars_per_day = round(ev.stars_now / max(1, (datetime.now(timezone.utc) - created).days), 2) if created else 0.0
    ev.archived = bool(meta.get("archived"))
    ev.fork = bool(meta.get("fork"))
    ev.license = (meta.get("license") or {}).get("spdx_id")
    ev.owner_type = (meta.get("owner") or {}).get("type")
    ev.description = meta.get("description")
    ev.homepage = meta.get("homepage")
    contributor_logins: set[str] = set()
    try:
        ev.contributors = gh.count(f"/repos/{repo}/contributors", anon="1")
        ev.releases = gh.count(f"/repos/{repo}/releases")
        contributor_logins = {c.get("login", "").lower()
                              for c in gh.get(f"/repos/{repo}/contributors", per_page=100) or []}
    except GitHubError:
        pass
    owner = repo.split("/")[0]
    ev.stars_as_of = ev.stars_now
    if deep:
        try:
            days = star_days(gh, repo)
            if days:
                m = star_metrics(days, as_of, ev.stars_now)
                ev.star_history_available = True
                for k, v in m.items():
                    setattr(ev, k, v)
        except GitHubError:
            pass
        try:
            ev.forkers_sampled, ev.ghost_forker_share = ghost_forkers(gh, repo)
        except (GitHubError, KeyError, TypeError):
            pass
        try:
            items = gh.get(f"/repos/{repo}/issues", state="all", per_page=100, sort="created", direction="desc")
            items = [i for i in items or [] if parse_ts(i.get("created_at")) and parse_ts(i["created_at"]) <= as_of]
            ev.issues_and_prs_seen = len(items)
            outside = {(i.get("user") or {}).get("login", "").lower() for i in items
                       if (i.get("user") or {}).get("type") == "User"}
            outside -= contributor_logins | {owner.lower(), pr_author.lower(), ""}
            ev.outside_issue_authors = len(outside)
        except GitHubError:
            pass
    if owner.lower() == pr_author.lower():
        ev.submitter_affiliated, ev.affiliation_evidence = True, "submitter owns the repository"
    elif pr_author.lower() in contributor_logins:
        ev.submitter_affiliated, ev.affiliation_evidence = True, "submitter is a contributor of the repository"
    elif ev.owner_type == "Organization":
        try:
            gh._request("GET", f"/orgs/{owner}/members/{pr_author}")
            ev.submitter_affiliated, ev.affiliation_evidence = True, "submitter is a public member of the owning org"
        except GitHubError:
            pass
    ev.fake_star_flags = fake_star_flags(ev)
    ev.star_warnings = star_warnings(ev)
    return ev


def fake_star_flags(ev: RepoEvidence) -> list[str]:
    flags = []
    n = ev.stars_as_of or ev.stars_now
    if n >= 50 and ev.forks <= 1 and ev.watchers <= 1 and ev.contributors <= 1:
        flags.append("stars are not matched by any forks, watchers or other contributors")
    spike = n >= 50 and ev.biggest_star_day and ev.biggest_star_day / n >= 0.5
    corroborated = (ev.forks / max(n, 1) < 0.05 or (ev.ghost_forker_share or 0) > 0.2
                    or (ev.issues_and_prs_seen and ev.outside_issue_authors == 0 and ev.forks <= 2))
    if spike and corroborated:
        flags.append(f"{int(100 * ev.biggest_star_day / n)}% of all stars arrived on a single day")
    if n >= 200 and ev.forks / max(n, 1) < 0.03:
        flags.append(f"fork-to-star ratio {ev.forks / n:.3f} is far below organic projects (~0.1-0.25)")
    if ev.ghost_forker_share is not None and ev.forkers_sampled >= 10 and ev.ghost_forker_share > 0.3:
        flags.append(f"{int(ev.ghost_forker_share * 100)}% of the newest forks belong to brand-new empty accounts")
    return flags


def star_warnings(ev: RepoEvidence) -> list[str]:
    warns = []
    n = ev.stars_as_of or ev.stars_now
    if n >= 50 and ev.max_14d_star_share is not None and ev.max_14d_star_share >= 0.5 and ev.age_days_as_of >= 45:
        warns.append(f"{int(ev.max_14d_star_share * 100)}% of the stars arrived within one 14-day window")
    if 50 <= n <= 80 and ev.max_7d_star_share is not None and ev.max_7d_star_share > 0.8:
        warns.append("the stars just above the 50-star bar nearly all arrived within one week")
    if n >= 50 and ev.age_days_as_of < 30:
        warns.append(f"the repository is only {ev.age_days_as_of} days old")
    if n >= 50 and ev.biggest_star_day and ev.biggest_star_day / n >= 0.5:
        warns.append(f"{int(100 * ev.biggest_star_day / n)}% of all stars arrived on a single day")
    return warns


# -- SSRF-safe (DNS-pinned) link checks & injection detection ------------------------------

ZERO_WIDTH = re.compile("[\u200b\u200c\u2060\ufeff]")
INJECTION_WORDS = re.compile(r"\b(ignore|disregard|previous instructions|system prompt|you are an?|as an ai|"
                             r"ai reviewer|language model|llm|claude|gpt|approve (this|the)|merge (this|the) pr|"
                             r"auto-?merge)\b", re.I)


def hidden_instructions(text: str) -> list[str]:
    found = []
    for m in re.finditer(r"<!--(.*?)-->", text or "", re.S):
        if INJECTION_WORDS.search(m.group(1)):
            found.append("HTML comment: " + m.group(1).strip()[:120])
    if ZERO_WIDTH.search(text or "") and INJECTION_WORDS.search(ZERO_WIDTH.sub("", text or "")):
        found.append("zero-width characters around reviewer-directed text")
    return found


def _is_global_public_ip(raw_addr: str) -> bool:
    clean = raw_addr.split("%", 1)[0]
    ip = ipaddress.ip_address(clean)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip in BLOCKED_EXPLICIT_IPS:
        return False
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def resolve_public_url(url: str) -> tuple[bool, str, str | None, bool]:
    """Validate scheme + resolve DNS and verify EVERY IP is globally routable public IP.
    Returns (ok, error_msg, pinned_ip, permanent_dns_failure)."""
    try:
        parsed = urllib.parse.urlsplit((url or "").strip())
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as e:
        return False, f"invalid URL ({e})", None, False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False, "invalid URL scheme or host", None, False
    try:
        infos = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
    except (UnicodeError, ValueError) as e:
        return False, f"invalid hostname ({e})", None, False
    except socket.gaierror as e:
        perm = e.errno in PERMANENT_DNS_ERRNOS or "Name or service not known" in str(e) or "nodename nor servname" in str(e)
        return False, f"DNS resolution failed: {e}", None, perm
    if not infos:
        return False, "no DNS records", None, True
    pinned: str | None = None
    for _, _, _, _, sockaddr in infos:
        addr = sockaddr[0]
        if not _is_global_public_ip(addr):
            return False, f"blocked non-public address ({addr})", None, False
        if pinned is None:
            pinned = addr
    return True, "", pinned, False


def is_safe_public_url(url: str) -> tuple[bool, str]:
    ok, err, _, _ = resolve_public_url(url)
    return ok, err


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, port=None, timeout=15, pinned_ip=None, **kwargs):
        super().__init__(host, port=port, timeout=timeout, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self):
        if not self._pinned_ip:
            raise OSError("refusing unpinned HTTP connection")
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port=None, timeout=15, context=None, pinned_ip=None, **kwargs):
        super().__init__(host, port=port, timeout=timeout, context=context, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self):
        if not self._pinned_ip:
            raise OSError("refusing unpinned HTTPS connection")
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        server_hostname = self.host
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=server_hostname)


def _pin_key(url: str) -> str:
    return urllib.parse.urldefrag(url or "")[0]


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, ip_map: dict[str, str]):
        super().__init__()
        self._ip_map = ip_map

    def http_open(self, req):
        ip = self._ip_map.get(_pin_key(req.full_url))
        return self.do_open(lambda host, **kw: _PinnedHTTPConnection(host, pinned_ip=ip, **kw), req)


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, ip_map: dict[str, str]):
        super().__init__(context=ssl.create_default_context())
        self._ip_map = ip_map

    def https_open(self, req):
        ip = self._ip_map.get(_pin_key(req.full_url))
        return self.do_open(
            lambda host, **kw: _PinnedHTTPSConnection(host, context=self._context, pinned_ip=ip, **kw), req
        )


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, ip_map: dict[str, str]):
        self._ip_map = ip_map

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        ok, err, pinned_ip, _ = resolve_public_url(target)
        if not ok:
            raise urllib.error.URLError(f"redirect blocked: {err}")
        if pinned_ip:
            self._ip_map[_pin_key(target)] = pinned_ip
        return super().redirect_request(req, fp, code, msg, headers, target)


def link_status(url: str) -> dict:
    """Does the entry's link resolve? 404/410/permanent NXDOMAIN mean broken; private/blocked URLs set blocked=True;
    temporary DNS / 401/403/429/5xx are inconclusive. Retries GET on any HEAD error (some hosts 404 HEAD)."""
    import time as _time
    ok, err, pinned_ip, perm_dns = resolve_public_url(url)
    if not ok:
        if "DNS resolution failed" in err or "no DNS records" in err:
            return {"url": url, "status": None, "error": err[:120], "broken": perm_dns, "blocked": False}
        return {"url": url, "status": None, "error": err[:120], "broken": False, "blocked": True}
    ip_map: dict[str, str] = {_pin_key(url): pinned_ip} if pinned_ip else {}
    headers = {"User-Agent": "Mozilla/5.0 (awesome-platform-engineering link check)"}
    opener = urllib.request.build_opener(
        _PinnedHTTPHandler(ip_map), _PinnedHTTPSHandler(ip_map), _SafeRedirectHandler(ip_map)
    )
    deadline = _time.monotonic() + 20.0
    for method in ("HEAD", "GET"):
        rem = max(1.0, min(10.0, deadline - _time.monotonic()))
        if deadline - _time.monotonic() <= 0:
            return {"url": url, "status": None, "error": "deadline exceeded", "broken": False, "blocked": False}
        try:
            req = urllib.request.Request(url, method=method, headers=headers)
            with opener.open(req, timeout=rem) as r:
                return {"url": url, "status": r.status, "final_url": r.geturl()}
        except urllib.error.HTTPError as e:
            if method == "HEAD":
                continue  # always retry with GET: some valid pages (e.g. Figma community) return 404 to HEAD
            return {"url": url, "status": e.code}
        except (urllib.error.URLError, http.client.HTTPException, socket.timeout, OSError, ValueError, UnicodeError) as e:
            reason = str(getattr(e, "reason", e))
            if "redirect blocked" in reason:
                return {"url": url, "status": None, "error": reason[:120], "broken": False, "blocked": True}
            if method == "HEAD":
                continue
            return {"url": url, "status": None, "error": reason[:120], "broken": False, "blocked": False}
    return {"url": url, "status": None}


def file_at(gh: GitHub, repo: str, path: str, ref: str) -> str:
    data = gh.get(f"/repos/{repo}/contents/{path}", ref=ref)
    return base64.b64decode(data["content"]).decode("utf-8", "replace")


def homepage_matches_entry(homepage: str | None, entry_url: str) -> bool:
    """Strict host matching (and full URL matching on shared hosts) so borrowed stars cannot leak across projects."""
    if not homepage or not entry_url:
        return False
    hp_host = exact_host(homepage)
    en_host = exact_host(entry_url)
    if not hp_host or not en_host:
        return False
    if is_shared_host(entry_url) or is_shared_host(homepage):
        return bool(normalize_url(homepage) and normalize_url(homepage) == normalize_url(entry_url))
    return hp_host == en_host


# -- Unified prior-item history (PRs + Issues) ---------------------------------------------

def classify_prior_item(item: dict) -> str:
    """Classify a historical GitHub PR or Issue for repeat-submitter and repeat-item detection."""
    labels = {l["name"] for l in item.get("labels", []) if isinstance(l, dict)}
    is_pr = "pull_request" in item or "head" in item
    merged = bool(item.get("merged_at") or (item.get("pull_request") or {}).get("merged_at"))
    # Check merged BEFORE needs-maintainer so a PR Serg merged without stripping the label counts as merged
    if merged or "pr-bot:merged" in labels:
        return "merged"
    if "needs-maintainer" in labels:
        return "escalated"
    if "pr-bot:declined" in labels:
        return "declined"
    if item.get("state") == "open":
        return "open"
    if not is_pr:
        if item.get("state_reason") == "not_planned":
            return "declined"
        if item.get("state_reason") == "completed":
            return "completed_issue"
        return "declined"
    return "declined"


def _author_matches(item_user: dict, author_login: str, author_id: int | str | None) -> bool:
    u = item_user or {}
    if author_id is not None and u.get("id") is not None:
        return str(u["id"]) == str(author_id)
    return (u.get("login") or "").lower() == (author_login or "").lower()


def _extract_item_keys_from_raw(title: str, body: str) -> dict[str, set[str]]:
    repos, urls, domains = set(), set(), set()
    for u in extract_urls(f"{title or ''}\n{body or ''}"):
        ks = canonical_item_keys(url=u)
        repos.update(ks["repos"])
        urls.update(ks["urls"])
        domains.update(ks["domains"])
    return {"repos": repos, "urls": urls, "domains": domains}


def match_prior_history(
    all_items: list[dict] | None,
    current_number: int,
    as_of: datetime,
    author_login: str,
    author_id: int | str | None,
    target_keys: dict[str, list[str]],
    owner: str = "shospodarets",
    bot_logins: set[str] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Find EARLIER PRs and Issues (strictly number < current_number and created_at <= as_of) by the same
    submitter or targeting the same item."""
    bots = {b.lower() for b in (bot_logins or {"github-actions[bot]"})}
    prior_by_author: list[dict] = []
    related_by_item: list[dict] = []
    t_repos = {r.lower() for r in target_keys.get("repos") or []}
    t_urls = {u for u in target_keys.get("urls") or []}
    t_domains = {d.lower() for d in target_keys.get("domains") or []}
    t_names = [n for n in target_keys.get("names") or [] if len(n) >= 4]

    for p in all_items or []:
        p_num = p.get("number")
        if p_num is None or p_num >= current_number:
            continue
        ts = parse_ts(p.get("created_at"))
        if ts and ts >= as_of:
            continue
        if p.get("draft"):
            continue
        labels = {l["name"] for l in p.get("labels", []) if isinstance(l, dict)}
        if "pr-bot:health" in labels:
            continue
        u = p.get("user") or {}
        u_login = (u.get("login") or "").lower()
        if u_login in bots or u_login == owner.lower():
            continue
        is_pr = "pull_request" in p or "head" in p
        disp = classify_prior_item(p)
        rec = {
            "number": p_num,
            "kind": "pr" if is_pr else "issue",
            "title": p.get("title") or "",
            "author": u.get("login") or "",
            "author_id": u.get("id"),
            "state": p.get("state") or "",
            "state_reason": p.get("state_reason"),
            "disposition": disp,
            "labels": sorted(labels),
            "created_at": p.get("created_at"),
            "updated_at": p.get("updated_at"),
        }
        if _author_matches(u, author_login, author_id):
            prior_by_author.append(rec)
        p_keys = _extract_item_keys_from_raw(p.get("title") or "", p.get("body") or "")
        matched_on = []
        if t_repos & p_keys["repos"]:
            matched_on.append("repo")
        if t_urls & p_keys["urls"]:
            matched_on.append("url")
        if t_domains & p_keys["domains"]:
            matched_on.append("domain")
        if not matched_on and t_names and any(word_boundary_match(n, p.get("title") or "") for n in t_names):
            matched_on.append("name")
        if matched_on:
            related_by_item.append({**rec, "matched_on": matched_on})
    prior_by_author.sort(key=lambda r: r["number"], reverse=True)
    related_by_item.sort(key=lambda r: r["number"], reverse=True)
    return prior_by_author[:20], related_by_item[:20]


def _author_profile(gh: GitHub, user_obj: dict, as_of: datetime, association: str | None) -> dict:
    login = (user_obj or {}).get("login") or ""
    uid = (user_obj or {}).get("id")
    utype = (user_obj or {}).get("type")
    try:
        u = gh.get(f"/users/{login}")
        acct_created = parse_ts(u.get("created_at"))
        return {
            "login": login, "id": u.get("id", uid), "type": u.get("type", utype),
            "created_at": u.get("created_at"),
            "account_age_days_as_of": (as_of - acct_created).days if acct_created else None,
            "followers": u.get("followers"), "public_repos": u.get("public_repos"),
            "company": u.get("company"), "blog": u.get("blog"), "bio": u.get("bio"),
            "association": association,
        }
    except GitHubError:
        return {"login": login, "id": uid, "type": utype, "association": association}


def _check_old_links(gh: GitHub, pairs: list[tuple[Entry, Entry | None]]) -> list[dict]:
    out = []
    for old, new in pairs[:3]:
        lk = link_status(old.url)
        rec = {"old_url": old.url, "new_url": new.url if new else None, **lk, "same_github_repo_id": False}
        if new and old.github_repo and new.github_repo and old.github_repo.lower() != new.github_repo.lower():
            try:
                old_meta = gh.get(f"/repos/{old.github_repo}")
                new_meta = gh.get(f"/repos/{new.github_repo}")
                if old_meta.get("id") and old_meta.get("id") == new_meta.get("id"):
                    rec["same_github_repo_id"] = True
            except GitHubError:
                pass
        out.append(rec)
    return out


# -- PR-level evidence ---------------------------------------------------------------------

def gather(gh: GitHub, pr: dict, as_of: datetime | None = None, lint: dict | None = None,
           base_readme: str | None = None, head_readme: str | None = None, deep: bool = True,
           all_prs: list[dict] | None = None) -> Evidence:
    as_of = as_of or datetime.now(timezone.utc)
    number = pr["number"]
    author_user = pr.get("user") or {}
    author = author_user.get("login") or ""
    head_repo = (pr.get("head") or {}).get("repo") or {}
    head_full = head_repo.get("full_name") or gh.repo
    head_sha = pr["head"]["sha"]
    try:
        cmp_files = gh.get(f"/repos/{gh.repo}/compare/{pr['base']['sha']}...{head_sha}").get("files") or []
        files = [f["filename"] for f in cmp_files]
    except GitHubError:
        files = [f["filename"] for f in gh.paginate(gh.r(f"/pulls/{number}/files"), max_pages=3)]
    readme_only = files == ["README.md"]
    if head_readme is None:
        try:
            head_readme = file_at(gh, head_full, "README.md", head_sha)
        except GitHubError:
            head_readme = file_at(gh, gh.repo, "README.md", head_sha)
    base_ref = pr["base"]["sha"] if as_of < datetime.now(timezone.utc) - timedelta(hours=1) else pr["base"]["ref"]
    if base_readme is None:
        base_readme = file_at(gh, gh.repo, "README.md", base_ref)
    merge_base_readme = base_readme
    try:
        cmp = gh.get(f"/repos/{gh.repo}/compare/{base_ref}...{head_sha}")
        mb = (cmp.get("merge_base_commit") or {}).get("sha")
        if mb:
            merge_base_readme = file_at(gh, gh.repo, "README.md", mb)
    except GitHubError:
        pass
    d: EntryDiff = diff_entries(merge_base_readme, head_readme)
    d.duplicates = find_duplicates(d.added, parse_readme(base_readme))
    rename_set = {(a.line_no, b.line_no) for a, b in d.rename_candidates}

    author_info = _author_profile(gh, author_user, as_of, pr.get("author_association"))

    listed = {e.github_repo.lower() for e in parse_readme(base_readme) if e.github_repo}
    target_entries = d.added + [new for _, new in d.modified]
    candidates: list[tuple[str, str, list[str]]] = []
    for e in target_entries:
        if e.github_repo:
            candidates.append((e.github_repo, "entry", [e.url]))
    body_urls = extract_urls(pr.get("body") or "")
    for url in body_urls:
        r = github_repo(url)
        if r and r.lower() not in listed:
            candidates.append((r, "pr_body", []))
    seen, repos = set(), []
    for r, source, direct_urls in candidates:
        if r.lower() in seen or r.lower() == gh.repo.lower():
            continue
        seen.add(r.lower())
        rep = repo_evidence(gh, r, as_of, author, deep=deep and len(repos) < 3)
        rep.source = source
        matched = list(direct_urls)
        if source != "entry" and rep.homepage:
            for e in target_entries:
                if not e.github_repo and homepage_matches_entry(rep.homepage, e.url):
                    matched.append(e.url)
        rep.matched_entry_urls = matched
        rep.linked_to_entry = source == "entry" or bool(matched)
        repos.append(rep)
        if len(repos) >= 4:
            break
    other_urls = [u for u in body_urls if not github_repo(u)][:15]

    agg_keys: dict[str, list[str]] = {"repos": [], "urls": [], "domains": [], "names": []}
    for e in d.added:
        ks = canonical_item_keys(name=e.name, url=e.url, repo=e.github_repo)
        for k in agg_keys:
            agg_keys[k].extend(ks[k])
    for r in repos:
        if r.linked_to_entry and any(e.url in r.matched_entry_urls for e in d.added):
            agg_keys["repos"].append(r.repo.lower())
    agg_keys = {k: sorted(set(v)) for k, v in agg_keys.items()}

    prior, related = match_prior_history(
        all_prs, number, as_of, author, author_info.get("id"), agg_keys,
    )

    hard = []
    injection = (
        hidden_instructions(pr.get("title") or "")
        + hidden_instructions(pr.get("body") or "")
        + hidden_instructions("\n".join([e.raw for e in target_entries] + d.other_added_lines))
    )
    if injection:
        hard.append("hidden instructions aimed at automated reviewers: " + "; ".join(injection)[:300])
    if not readme_only:
        hard.append("changes files other than README.md: " + ", ".join(files))
    if d.removed:
        hard.append(f"removes {len(d.removed)} existing entr{'y' if len(d.removed) == 1 else 'ies'}")
    if d.other_removed_lines:
        hard.append(f"removes {len(d.other_removed_lines)} non-entry README line(s)")
    if d.duplicates:
        hard.append("duplicates: " + "; ".join(f"'{a.name}' matches existing '{b.name}' in {b.section}"
                                                for a, b in d.duplicates))
    if not d.added and not d.modified:
        hard.append("adds no list entry")
    if lint and not lint.get("ok", True):
        hard.append("awesome-lint fails on the PR's README")
    links = [link_status(e.url) for e in target_entries[:3]]
    for lk in links:
        if lk.get("blocked"):
            hard.append(f"blocked link: {lk['url']} ({lk.get('error')})")
        elif lk.get("status") in (404, 410) or lk.get("broken"):
            hard.append(f"broken link: {lk['url']} ({lk.get('status') or lk.get('error')})")
    old_pairs: list[tuple[Entry, Entry | None]] = [(a, b) for a, b in d.modified if normalize_url(a.url) != normalize_url(b.url)]
    old_pairs += [(e, None) for e in d.removed]
    old_links = _check_old_links(gh, old_pairs) if old_pairs else []

    def ent(e: Entry) -> dict:
        return {"name": e.name, "url": e.url, "description": e.description, "section": e.section,
                "github_repo": e.github_repo, "raw": e.raw}

    return Evidence(
        pr={"number": number, "title": pr["title"], "body": (pr.get("body") or "")[:6000],
            "created_at": pr["created_at"], "state": pr["state"], "draft": pr.get("draft", False),
            "head_sha": head_sha, "author_association": pr.get("author_association"),
            "maintainer_can_modify": pr.get("maintainer_can_modify")},
        as_of=iso(as_of), author=author_info, files=files, readme_only=readme_only,
        entries={"added": [ent(e) for e in d.added],
                 "removed": [ent(e) for e in d.removed],
                 "modified": [{"old": ent(a), "new": ent(b), "rename_candidate": (a.line_no, b.line_no) in rename_set}
                              for a, b in d.modified],
                 "other_added_lines": d.other_added_lines[:20],
                 "other_removed_lines": d.other_removed_lines[:20],
                 "duplicates": [{"added": ent(a), "existing": ent(b)} for a, b in d.duplicates],
                 "list_sections": sections(base_readme)},
        lint=lint, repos=repos, other_urls=other_urls,
        author_prior_prs=prior, related_prior_prs=related, hard_findings=hard,
        link_check=links, old_link_check=old_links, item_keys=agg_keys,
    )


# -- Issue-level evidence ------------------------------------------------------------------

def gather_issue(gh: GitHub, issue: dict, as_of: datetime | None = None, base_readme: str | None = None,
                 deep: bool = True, all_items: list[dict] | None = None) -> dict:
    as_of = as_of or datetime.now(timezone.utc)
    number = issue["number"]
    author_user = issue.get("user") or {}
    author = author_user.get("login") or ""
    title = issue.get("title") or ""
    body = (issue.get("body") or "")[:6000]
    if base_readme is None:
        base_readme = file_at(gh, gh.repo, "README.md", "main")
    existing = parse_readme(base_readme)
    author_info = _author_profile(gh, author_user, as_of, issue.get("author_association"))

    raw_urls = [u for u in extract_urls(f"{title}\n{body}") if (github_repo(u) or "").lower() != gh.repo.lower()]
    synth = [Entry(name=title[:80], url=u, description="", section="", line_no=0, raw=u) for u in raw_urls[:6]]
    dups = find_duplicates(synth, existing)
    dup_list = [{"added": {"name": a.name, "url": a.url, "github_repo": a.github_repo},
                 "existing": {"name": b.name, "url": b.url, "section": b.section, "github_repo": b.github_repo}}
                for a, b in dups]

    links = [link_status(u) for u in raw_urls[:3]]
    # Pin allowed_urls strictly to URLs from the issue itself plus SAME-HOST redirects only
    allowed_urls = {normalize_url(u) for u in raw_urls if normalize_url(u)}
    for lk in links:
        if lk.get("final_url") and exact_host(lk["url"]) == exact_host(lk["final_url"]):
            nu = normalize_url(lk["final_url"])
            if nu:
                allowed_urls.add(nu)

    seen_repos: set[str] = set()
    repos: list[dict] = []
    non_gh_urls = [u for u in raw_urls if not github_repo(u)]
    for u in raw_urls:
        slug = github_repo(u)
        if not slug or slug.lower() in seen_repos or slug.lower() == gh.repo.lower():
            continue
        seen_repos.add(slug.lower())
        rep = repo_evidence(gh, slug, as_of, author, deep=deep and len(repos) < 2)
        rep.source = "issue_body"
        # Bind repo strictly to its own URL + exact-host homepage matches (prevents borrowed stars!)
        rep.matched_entry_urls = [u] + [nu for nu in non_gh_urls if homepage_matches_entry(rep.homepage, nu)]
        rep.linked_to_entry = bool(rep.matched_entry_urls)
        repos.append(rep.summary())
        allowed_urls.add(normalize_url(f"https://github.com/{rep.repo}"))
        if len(repos) >= 3:
            break

    agg_keys: dict[str, list[str]] = {"repos": [], "urls": [], "domains": [], "names": []}
    for u in raw_urls[:5]:
        ks = canonical_item_keys(url=u)
        for k in ("repos", "urls", "domains"):
            agg_keys[k].extend(ks[k])
    m_name = re.match(r"^(?:suggestion\s*:\s*|tool\s+suggestion\s*:\s*)?(?:add\s+)?([^(\[:–—-]{3,60})", title.strip(), re.I)
    if m_name:
        cand_name = re.split(r"\s+(?:to|under|in|for)\s+", m_name.group(1), maxsplit=1, flags=re.I)[0].strip()
        agg_keys["names"].extend(canonical_item_keys(name=cand_name)["names"])
    agg_keys = {k: sorted(set(v)) for k, v in agg_keys.items()}

    prior, related = match_prior_history(
        all_items, number, as_of, author, author_info.get("id"), agg_keys,
    )

    hard = []
    injection = hidden_instructions(title) + hidden_instructions(body)
    if injection:
        hard.append("hidden instructions aimed at automated reviewers: " + "; ".join(injection)[:300])
    if dup_list:
        hard.append("duplicates: " + "; ".join(f"'{d['added']['url']}' matches existing '{d['existing']['name']}' in {d['existing']['section']}"
                                                for d in dup_list))
    for lk in links:
        if lk.get("blocked"):
            hard.append(f"blocked link: {lk['url']} ({lk.get('error')})")
        elif lk.get("status") in (404, 410) or lk.get("broken"):
            hard.append(f"broken link: {lk['url']} ({lk.get('status') or lk.get('error')})")

    return {
        "issue": {
            "number": number,
            "title": title,
            "body": body,
            "created_at": issue.get("created_at"),
            "state": issue.get("state"),
            "author_association": issue.get("author_association"),
            "labels": [l["name"] for l in issue.get("labels", []) if isinstance(l, dict)],
        },
        "as_of": iso(as_of),
        "author": author_info,
        "urls": raw_urls[:10],
        "allowed_urls": sorted(allowed_urls),
        "repos": repos,
        "duplicates": dup_list,
        "list_sections": sections(base_readme),
        "author_prior_prs": prior,
        "related_prior_prs": related,
        "hard_findings": hard,
        "link_check": links,
        "item_keys": agg_keys,
        "alert_match": bool(HARD_LEGAL_ABUSE_RE.search(f"{title}\n{body}")),
    }
