"""Fail-closed awesome-lint runner with multiset diagnostic comparison and cumulative content binding.

Replaces fragile bash `|| true` / `sort -u` lint pipelines so:
1. Linter startup or internal crashes ALWAYS fail closed (non-zero exit requires BOTH the `Linting`
   summary line AND at least one non-summary diagnostic line).
2. Adding a second occurrence of an existing diagnostic STILL fails (multiset Counter, not set diff).
3. Issue lint results bind exact base README Git blob SHA and candidate SHA-256 cumulatively across batches.
4. Per-PR lint errors are isolated so one broken PR cannot halt the sweep for other PRs.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections import Counter
from pathlib import Path

from .readme import git_blob_sha, insert_entry_into_readme

DIAG_LINE_RE = re.compile(r"[✖⚠]")
SUMMARY_LINE_RE = re.compile(r"^\s*✖?\s*Linting\b", re.I)
LOC_RE = re.compile(r"\b\d+:\d+\b")
TRANSIENT_DIAG_RE = re.compile(r"rate limit|problem trying to connect|should be on github", re.I)


def parse_lint_diagnostics(output: str) -> Counter[str]:
    """Extract normalized diagnostic lines with multiplicity (Counter, not deduplicated set)."""
    counts: Counter[str] = Counter()
    for raw_line in (output or "").splitlines():
        if not DIAG_LINE_RE.search(raw_line):
            continue
        if SUMMARY_LINE_RE.search(raw_line):
            continue
        norm = re.sub(r"\s+", " ", LOC_RE.sub("", raw_line)).strip()
        if not norm or TRANSIENT_DIAG_RE.search(norm):
            continue
        counts[norm] += 1
    return counts


def run_awesome_lint(cwd: Path | str = ".") -> tuple[int, str, Counter[str]]:
    """Run `npx --no-install awesome-lint` and fail closed on startup or internal crash."""
    proc = subprocess.run(
        ["npx", "--no-install", "awesome-lint"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=180,
    )
    out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    lines = out.splitlines()
    has_summary = any(SUMMARY_LINE_RE.search(line) for line in lines)
    has_real_diag = any(DIAG_LINE_RE.search(line) and not SUMMARY_LINE_RE.search(line) for line in lines)
    if proc.returncode != 0 and not (has_summary and has_real_diag):
        raise RuntimeError(f"awesome-lint crashed (exit {proc.returncode}) without normal lint output: {out[:400]}")
    return proc.returncode, out, parse_lint_diagnostics(out)


def diff_diagnostics(base_counts: Counter[str], cand_counts: Counter[str]) -> list[str]:
    """Return newly introduced diagnostics (including increased counts of existing diagnostics)."""
    extra = cand_counts - base_counts
    out: list[str] = []
    for msg, n in sorted(extra.items()):
        out.extend([msg] * n)
    return out


def lint_issue_additions(additions_file: str, out_dir: str, repo_dir: str = ".") -> list[dict]:
    """Secret-free job: lint candidate README additions cumulatively, binding base blob SHA + candidate hash."""
    root = Path(repo_dir)
    readme_p = root / "README.md"
    p = Path(additions_file)
    if not p.exists():
        return []
    additions = json.loads(p.read_text(encoding="utf-8"))
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    orig_readme = readme_p.read_text(encoding="utf-8")
    cur_readme = orig_readme
    _, _, cur_counts = run_awesome_lint(root)

    results: list[dict] = []
    try:
        for item in additions:
            n = item["number"]
            section = item["section"]
            line = item["line"]
            cur_blob = git_blob_sha(cur_readme)
            cand = insert_entry_into_readme(cur_readme, section, line)
            if cand is None:
                rec = {
                    "number": n, "ok": False, "summary": "Could not safely insert entry into README.md",
                    "base_blob_sha": cur_blob, "candidate_sha256": "",
                    "section": section, "entry_line": line,
                }
            else:
                readme_p.write_text(cand, encoding="utf-8")
                _, raw_out, cand_counts = run_awesome_lint(root)
                new_diags = diff_diagnostics(cur_counts, cand_counts)
                cand_hash = hashlib.sha256(cand.encode("utf-8")).hexdigest()
                ok = len(new_diags) == 0
                rec = {
                    "number": n,
                    "ok": ok,
                    "summary": "; ".join(new_diags)[:600],
                    "output": raw_out[:4000],
                    "base_blob_sha": cur_blob,
                    "candidate_sha256": cand_hash,
                    "section": section,
                    "entry_line": line,
                }
                if ok:
                    # Chain passing additions cumulatively so multiple approved issues in one batch can all commit
                    cur_readme = cand
                    cur_counts = cand_counts
            (out / f"lint-issue-{n}.json").write_text(json.dumps(rec, indent=1), encoding="utf-8")
            results.append(rec)
    finally:
        readme_p.write_text(orig_readme, encoding="utf-8")
    return results


def lint_pr_readmes(prs: list[int], out_dir: str, repo_dir: str = ".") -> list[dict]:
    """Secret-free job: lint each PR's README with fail-closed multiset diagnostics (isolated per PR)."""
    from .gh import GitHub, GitHubError
    from .signals import file_at

    root = Path(repo_dir)
    readme_p = root / "README.md"
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    gh = GitHub(dry_run=True)
    if not prs:
        open_prs = gh.paginate(gh.r("/pulls"), max_pages=5, state="open")
        prs = [p["number"] for p in open_prs]

    base_readme = readme_p.read_text(encoding="utf-8")
    _, _, base_counts = run_awesome_lint(root)
    results: list[dict] = []
    try:
        for n in prs:
            try:
                pr = gh.get(gh.r(f"/pulls/{n}"))
            except GitHubError as e:
                if e.status == 404:
                    continue
                raise
            sha = (pr.get("head") or {}).get("sha")
            head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name") or gh.repo
            if not sha:
                continue
            try:
                try:
                    pr_readme = file_at(gh, head_repo, "README.md", sha)
                except GitHubError:
                    pr_readme = file_at(gh, gh.repo, "README.md", sha)
                readme_p.write_text(pr_readme, encoding="utf-8")
                _, raw_out, cand_counts = run_awesome_lint(root)
                new_diags = diff_diagnostics(base_counts, cand_counts)
                rec = {
                    "pr": n, "sha": sha, "ok": len(new_diags) == 0,
                    "summary": "; ".join(new_diags)[:600], "output": raw_out[:4000],
                    "source": "pr-review-bot lint",
                }
            except Exception as e:
                # Isolate one malformed PR (e.g. README.md replaced by a directory/symlink) so other PRs still lint
                rec = {
                    "pr": n, "sha": sha, "ok": False,
                    "summary": f"Could not lint PR README ({type(e).__name__}: {str(e)[:200]})",
                    "output": "", "source": "pr-review-bot lint",
                }
            finally:
                readme_p.write_text(base_readme, encoding="utf-8")
            (out / f"lint-{n}.json").write_text(json.dumps(rec, indent=1), encoding="utf-8")
            results.append(rec)
    finally:
        readme_p.write_text(base_readme, encoding="utf-8")
    return results
