"""Parse the awesome-list README, compute entry diffs, extract canonical keys, and build safe entries."""
from __future__ import annotations

import difflib
import hashlib
import re
import urllib.parse
from dataclasses import dataclass, field

ENTRY_RE = re.compile(r"^(?P<indent>\s*)[-*]\s+\[(?P<name>[^\]]+)\]\((?P<url>[^)\s]+)\)(?P<rest>.*)$")
URL_RE = re.compile(r"https?://[^\s)<>\"'\]]+", re.I)
GITHUB_REPO_RE = re.compile(r"^https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", re.I)
PATH_TRAVERSAL_RE = re.compile(r"(?:^|/)(?:\.\.?|%2e%2e|%2e)(?:/|$)|%2f|\\", re.I)
NOT_REPO_OWNERS = {"orgs", "sponsors", "features", "marketplace", "topics", "collections", "about", "settings",
                   "apps", "enterprise", "pricing", "login", "site", "trending", "user-attachments"}
ZERO_WIDTH_RE = re.compile("[\u200b\u200c\u2060\ufeff]")
CONTENT_PATH_RE = re.compile(r"/(blog|post|posts|article|articles|watch|p|docs|wiki|news|releases|issues|pull|pulls)(/|$)", re.I)
EMBEDDED_LINK_RE = re.compile(r"(?:https?://|www\.)", re.I)

SHARED_HOSTS = {
    "github.io", "github.com", "gitlab.io", "gitlab.com", "bitbucket.org", "codeberg.org", "sourceforge.net",
    "gitea.com", "js.org", "artifacthub.io", "huggingface.co", "crates.io", "rubygems.org", "packagist.org", "nuget.org",
    "readthedocs.io", "netlify.app", "vercel.app", "pages.dev", "workers.dev", "gitbook.io",
    "medium.com", "substack.com", "notion.site", "herokuapp.com", "web.app", "blogspot.com", "wordpress.com",
    "dev.to", "hashnode.dev", "youtube.com", "youtu.be", "vimeo.com", "loom.com", "linkedin.com",
    "x.com", "twitter.com", "reddit.com", "news.ycombinator.com", "g2.com", "capterra.com", "trustradius.com",
    "producthunt.com", "npmjs.com", "pypi.org", "hub.docker.com", "aws.amazon.com", "cloud.google.com",
    "learn.microsoft.com", "thenewstack.io", "infoq.com", "listennotes.com", "cncf.io", "figma.com",
    "google.com", "docs.google.com", "drive.google.com",
}
MULTI_REPO_HOSTS = {"github.com", "gitlab.com", "bitbucket.org", "codeberg.org"}
SUBDOMAIN_TENANT_BASES = {
    "github.io", "gitlab.io", "js.org", "readthedocs.io", "netlify.app", "vercel.app", "pages.dev",
    "workers.dev", "gitbook.io", "notion.site", "herokuapp.com", "web.app", "blogspot.com",
    "wordpress.com", "substack.com", "hashnode.dev",
}

STOPWORDS = {
    "platform", "cloud", "kube", "kubernetes", "docker", "terraform", "helm", "devops", "security", "portal",
    "docs", "test", "testing", "cost", "auth", "tool", "tools", "tooling", "free", "open", "source",
    "agent", "agents", "stack", "mesh", "proxy", "wiki", "blog", "guide", "video", "list", "monitoring",
    "observability", "status", "checker", "scanner", "manager", "server", "service", "services", "system",
    "systems", "engine", "infrastructure", "automation", "pipeline", "pipelines", "metrics", "analytics",
    "dashboard", "assistant", "client", "plugin", "framework", "library", "awesome", "update", "rename",
    "suggestion", "issue", "entry", "readme", "github", "links", "link", "fix", "add", "data", "code",
    "build", "deploy", "deployment", "cluster", "container", "containers", "network", "gateway", "api",
    "developer", "engineering", "internal", "management", "control", "plane", "runtime", "workflow", "workflows",
}


@dataclass
class Entry:
    name: str
    url: str
    description: str
    section: str
    line_no: int
    raw: str
    indent: int = 0

    @property
    def github_repo(self) -> str | None:
        return github_repo(self.url)


@dataclass
class EntryDiff:
    added: list[Entry] = field(default_factory=list)
    removed: list[Entry] = field(default_factory=list)
    modified: list[tuple[Entry, Entry]] = field(default_factory=list)           # (old, new)
    rename_candidates: list[tuple[Entry, Entry]] = field(default_factory=list)  # subset of modified
    other_added_lines: list[str] = field(default_factory=list)                  # non-entry lines added
    other_removed_lines: list[str] = field(default_factory=list)
    duplicates: list[tuple[Entry, Entry]] = field(default_factory=list)         # (added, existing)


def _safe_urlsplit(url: str) -> urllib.parse.SplitResult | None:
    try:
        u = urllib.parse.urlsplit((url or "").strip())
        _ = u.port  # validates port range (0-65535) so callers never hit ValueError
        return u
    except ValueError:
        return None


def git_blob_sha(text: str) -> str:
    """Compute the exact Git blob SHA-1 matching GitHub's Contents API `sha`."""
    raw = text.encode("utf-8")
    return hashlib.sha1(f"blob {len(raw)}\0".encode("ascii") + raw).hexdigest()


def has_path_traversal(url: str) -> bool:
    """Reject dot-segments (`.` / `..` / `%2e` / `%2f` / `\\`) that make browsers resolve to a different repo/path."""
    u = _safe_urlsplit(url)
    if not u:
        return True
    return bool(PATH_TRAVERSAL_RE.search(u.path or ""))


def github_repo(url: str) -> str | None:
    if has_path_traversal(url):
        return None
    m = GITHUB_REPO_RE.match((url or "").strip())
    if not m:
        return None
    owner, repo = m.group(1), m.group(2)
    if owner.lower() in NOT_REPO_OWNERS:
        return None
    repo = re.sub(r"\.git$", "", repo)
    repo = repo.split("#")[0].split("?")[0]
    if not repo or repo in (".", ".."):
        return None
    return f"{owner}/{repo}"


def url_scheme(url: str) -> str:
    u = _safe_urlsplit(url)
    return (u.scheme or "").lower() if u else ""


def exact_host(url: str) -> str:
    u = _safe_urlsplit(url)
    if not u:
        return ""
    host = (u.hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def is_shared_host(url: str) -> bool:
    host = exact_host(url)
    if not host:
        return False
    parts = host.split(".")
    if host in SHARED_HOSTS:
        return True
    if len(parts) >= 2 and ".".join(parts[-2:]) in SHARED_HOSTS:
        return True
    if len(parts) >= 3 and ".".join(parts[-3:]) in SHARED_HOSTS:
        return True
    return False


def is_subdomain_tenant(url: str) -> bool:
    """True for per-tenant subdomains like alice.github.io (where each subdomain is an independent site)."""
    host = exact_host(url)
    if not host or host in SHARED_HOSTS:
        return False
    parts = host.split(".")
    return len(parts) > 2 and ".".join(parts[-2:]) in SUBDOMAIN_TENANT_BASES


def is_content_path(url: str) -> bool:
    u = _safe_urlsplit(url)
    if not u:
        return False
    return bool(CONTENT_PATH_RE.search(u.path or ""))


def normalize_url(url: str) -> str:
    u = _safe_urlsplit(url)
    if not u:
        return ""
    host = (u.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return ""
    path = u.path.rstrip("/")
    query = "&".join(p for p in u.query.split("&") if p and not p.lower().startswith(("utm_", "ref=", "source=")))
    norm = f"{host}{path}"
    if query:
        norm += f"?{query}"
    return norm.lower() if host == "github.com" else norm


def registrable_domain(url: str) -> str:
    """The site a URL belongs to. On shared hosting (github.io, medium.com, ...) every tenant is its own site."""
    u = _safe_urlsplit(url)
    if not u:
        return ""
    host = (u.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return ""
    parts = host.split(".")
    if host in SHARED_HOSTS or (len(parts) >= 2 and ".".join(parts[-2:]) in SHARED_HOSTS):
        if host not in SHARED_HOSTS and len(parts) > 2:
            return host  # alice.github.io, team.medium.com
        segs = [s.lower() for s in u.path.strip("/").split("/") if s]
        if host in MULTI_REPO_HOSTS and len(segs) >= 2:
            repo = re.sub(r"\.git$", "", segs[1])
            return f"{host}/{segs[0]}/{repo}"
        return f"{host}/{segs[0]}" if segs else host  # medium.com/@alice, github.com/org
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "ac", "gov") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def evidence_site_key(url: str) -> str:
    """Coarse site key for independent-evidence domain diversity (prevents 5 medium.com posts = 5 sites)."""
    host = exact_host(url)
    if not host:
        return ""
    if is_subdomain_tenant(url):
        return host
    if is_shared_host(url):
        parts = host.split(".")
        if len(parts) >= 3 and ".".join(parts[-3:]) in SHARED_HOSTS:
            return ".".join(parts[-3:])
        if len(parts) >= 2 and ".".join(parts[-2:]) in SHARED_HOSTS:
            return ".".join(parts[-2:])
        return host
    return registrable_domain(url)


def extract_urls(text: str) -> list[str]:
    seen, out = set(), []
    for m in URL_RE.finditer(text or ""):
        u = m.group(0).rstrip(".,;:!?")
        if _safe_urlsplit(u) is None:
            continue  # drop malformed URLs (e.g. https://[your-domain].com or :99999)
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def parse_readme(text: str) -> list[Entry]:
    entries: list[Entry] = []
    section = ""
    for i, line in enumerate(text.splitlines(), start=1):
        if line.startswith("## "):
            section = line[3:].strip()
            continue
        if line.startswith("# "):
            section = ""
            continue
        m = ENTRY_RE.match(line)
        if m and section and section.lower() != "contents":
            rest = m.group("rest").strip()
            desc = re.sub(r"^[-–—:]\s*", "", rest).strip()
            entries.append(Entry(name=m.group("name").strip(), url=m.group("url").strip(), description=desc,
                                 section=section, line_no=i, raw=line, indent=len(m.group("indent"))))
    return entries


def sections(text: str) -> list[str]:
    return [line[3:].strip() for line in text.splitlines()
            if line.startswith("## ") and line[3:].strip().lower() != "contents"]


def _entry_key_name(e: Entry) -> str:
    return re.split(r"\s*[-–—:]\s+|\s*[-–—]\s*(?=[A-Z])", e.name, maxsplit=1)[0].strip().lower()


def entry_key_name_str(name: str) -> str:
    return re.split(r"\s*[-–—:]\s+|\s*[-–—]\s*(?=[A-Z])", (name or "").strip(), maxsplit=1)[0].strip().lower()


def word_boundary_match(name: str, text: str) -> bool:
    key = (name or "").strip().lower()
    if len(key) < 4 or key in STOPWORDS or not text:
        return False
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", text.lower()))


def canonical_item_keys(name: str = "", url: str = "", repo: str | None = None) -> dict[str, list[str]]:
    """Canonical identity keys for repeatable-item matching (never bare shared hosts or stopwords)."""
    repos: list[str] = []
    urls: list[str] = []
    domains: list[str] = []
    names: list[str] = []
    r = (repo or github_repo(url) or "").strip().lower()
    if r:
        repos.append(r)
    if url:
        nu = normalize_url(url)
        if nu:
            urls.append(nu)
        if not r and not is_shared_host(url) and not is_content_path(url):
            dom = registrable_domain(url)
            if dom and "." in dom:
                domains.append(dom)
    kn = entry_key_name_str(name)
    if len(kn) >= 4 and kn not in STOPWORDS:
        names.append(kn)
    return {"repos": repos, "urls": urls, "domains": domains, "names": names}


def diff_entries(base_text: str, head_text: str) -> EntryDiff:
    base_lines = base_text.splitlines()
    head_lines = head_text.splitlines()
    head_entries = {e.line_no: e for e in parse_readme(head_text)}
    base_entries = {e.line_no: e for e in parse_readme(base_text)}
    out = EntryDiff()
    sm = difflib.SequenceMatcher(a=base_lines, b=head_lines, autojunk=False)
    removed: list[Entry] = []
    added: list[Entry] = []
    replace_hunks: list[tuple[list[Entry], list[Entry]]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        h_rem: list[Entry] = []
        h_add: list[Entry] = []
        for i in range(i1, i2):
            if (i + 1) in base_entries:
                h_rem.append(base_entries[i + 1])
                removed.append(base_entries[i + 1])
            elif base_lines[i].strip():
                out.other_removed_lines.append(base_lines[i])
        for j in range(j1, j2):
            if (j + 1) in head_entries:
                h_add.append(head_entries[j + 1])
                added.append(head_entries[j + 1])
            elif head_lines[j].strip():
                out.other_added_lines.append(head_lines[j])
        if tag == "replace" and len(h_rem) == 1 and len(h_add) == 1 and h_rem[0].section == h_add[0].section:
            replace_hunks.append((h_rem, h_add))
    # pair removed/added entries that are edits of the same item (same url or same name)
    for old in list(removed):
        match = next((new for new in added
                      if normalize_url(new.url) == normalize_url(old.url)
                      or _entry_key_name(new) == _entry_key_name(old)), None)
        if match:
            out.modified.append((old, match))
            removed.remove(old)
            added.remove(match)
    # pair 1-for-1 in-place same-section replace hunks as rename candidates (e.g. OpenChoreo -> OpenRiti, PR #99)
    for h_rem, h_add in replace_hunks:
        old, new = h_rem[0], h_add[0]
        if old in removed and new in added:
            out.modified.append((old, new))
            out.rename_candidates.append((old, new))
            removed.remove(old)
            added.remove(new)
    out.removed = removed
    out.added = added
    out.duplicates = find_duplicates(out.added, list(base_entries.values()))
    return out


def find_duplicates(added: list[Entry], existing: list[Entry]) -> list[tuple[Entry, Entry]]:
    dups = []
    for new in added:
        for old in existing:
            same_url = normalize_url(new.url) and normalize_url(new.url) == normalize_url(old.url)
            same_repo = new.github_repo and old.github_repo and new.github_repo.lower() == old.github_repo.lower()
            same_name = (_entry_key_name(new) == _entry_key_name(old) and len(_entry_key_name(new)) > 2
                         and registrable_domain(new.url) and registrable_domain(new.url) == registrable_domain(old.url))
            if same_url or same_repo or same_name:
                dups.append((new, old))
                break
    return dups


def build_readme_entry(name: str, url: str, description: str) -> str | None:
    """Build a strictly sanitized single-line awesome-list bullet from structured fields."""
    u = (url or "").strip()
    parsed = _safe_urlsplit(u)
    if not parsed or parsed.scheme not in ("http", "https") or not parsed.hostname or has_path_traversal(u):
        return None
    if any(ch in u for ch in " \t\r\n[]()<>\"'\\`") or ZERO_WIDTH_RE.search(u):
        return None
    # Reject any embedded URLs inside name or description (closes URL-pinning bypass via description)
    if EMBEDDED_LINK_RE.search(name or "") or EMBEDDED_LINK_RE.search(description or ""):
        return None

    def clean_field(s: str, limit: int) -> str:
        s = ZERO_WIDTH_RE.sub("", s or "")
        s = re.sub(r"<!--.*?-->", "", s, flags=re.S)
        s = re.sub(r"<[^>]+>", "", s)
        s = s.replace("<!--", "").replace("-->", "").replace("<", "").replace(">", "")
        s = re.sub(r"[\r\n\t]+", " ", s)
        s = re.sub(r"(?<!\S)@(?=[A-Za-z0-9-])", "", s)
        s = s.replace("[", "").replace("]", "").replace("(", "").replace(")", "").replace("`", "")
        s = s.replace("—", "-").replace("–", "-")
        s = s.replace("_* sent by AI_", "")
        s = re.sub(r"pr[\W_]*bot[\W_]*escalation", "", s, flags=re.I)
        s = re.sub(r"\s+", " ", s).strip()
        return s[:limit].strip()

    clean_name = clean_field(name, 80).strip(" -:")
    if not clean_name:
        return None
    clean_desc = clean_field(description, 220).lstrip(" -:")
    if clean_desc and clean_desc[-1] not in ".!?":
        clean_desc += "."
    line = f"- [{clean_name}]({u}) - {clean_desc}" if clean_desc else f"- [{clean_name}]({u})"
    if not ENTRY_RE.match(line):
        return None
    return line


def insert_entry_into_readme(base_text: str, section: str, entry_line: str) -> str | None:
    """Insert exactly one validated entry at the end of an existing README section and verify the diff."""
    if section not in sections(base_text) or "\n" in entry_line or "\r" in entry_line:
        return None
    lines = base_text.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if line == f"## {section}":
            start = idx
            break
    if start is None:
        return None
    end = len(lines)
    for idx in range(start + 1, len(lines)):
        if lines[idx].startswith("## ") or lines[idx].startswith("# "):
            end = idx
            break
    insert_at = start + 1
    for idx in range(start + 1, end):
        if ENTRY_RE.match(lines[idx]):
            insert_at = idx + 1
    new_lines = lines[:insert_at] + [entry_line] + lines[insert_at:]
    trailing = "\n" if base_text.endswith("\n") else ""
    candidate = "\n".join(new_lines) + trailing
    d = diff_entries(base_text, candidate)
    if (len(d.added) != 1 or d.removed or d.modified or d.other_added_lines
            or d.other_removed_lines or d.duplicates or d.added[0].section != section):
        return None
    return candidate
