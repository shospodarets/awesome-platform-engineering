"""Public comment texts (in the maintainer's voice) and the hidden state marker."""
from __future__ import annotations

import json
import re

FOOTER = "\n\n_* sent by AI_"
OWNER = "shospodarets"
SITE = "https://shospodarets.github.io/awesome-platform-engineering/"
STATE_RE = re.compile(r"<!-- pr-bot:state (\{.*?\}) -->", re.S)
RULE = ("the project needs at least 50 real GitHub stars, or at least 5 real public user/client feedbacks "
        "(case studies, independent reviews, write-ups by users), plus some time in public use")
# Gmail keeps notification mail containing this phrase from github-actions unread and starred (GitHub's Cc
# reason is sticky per thread, so the assignment alone is not a reliable signal). Only escalations and failure
# reports contain it.
ESCALATION_MARKER = "pr-bot-escalation"
REOPEN_HINT = ("If something was missed, or once the project meets the bar, please reply here with the evidence "
               "(links) and it will be reviewed once again.")
ISSUE_REOPEN_HINT = ("If something was missed, or once the project meets the bar, please reply here with the "
                     "evidence (links).")


def marker(state: dict) -> str:
    # Escape HTML comment boundaries so arbitrary text inside state values can never truncate the marker.
    payload = json.dumps(state, separators=(",", ":"), sort_keys=True)
    payload = payload.replace("-->", "--\\u003e").replace("<!--", "\\u003c!--")
    return f"\n<!-- pr-bot:state {payload} -->"


def read_state(body: str) -> dict | None:
    found = STATE_RE.findall(body or "")
    if not found:
        return None
    try:
        return json.loads(found[-1])  # the bot appends its marker last
    except json.JSONDecodeError:
        return None


def strip_marker(body: str) -> str:
    return STATE_RE.sub("", body or "").strip()


def _clean(text: str, preserve_section_dash: bool = False) -> str:
    text = (text or "").strip()
    # Defang @mentions only at word/whitespace boundary so URLs like medium.com/@user stay intact
    text = re.sub(r"(^|[\s(\[\"'`])@(?=[A-Za-z0-9-])", "\\1@\u200b", text)
    text = text.replace("<!--", "&lt;!--").replace("-->", "--&gt;")
    if not preserve_section_dash:
        text = text.replace("—", ", ").replace("–", "-")
    text = text.replace("_* sent by AI_", "").strip()
    text = re.sub(r"pr[\W_]*bot[\W_]*escalation", "[removed]", text, flags=re.I)
    return text


def _who(author: str) -> str:
    return f" @{author}" if author else ""


def merged(state: dict, author: str = "", reason: str = "") -> str:
    clean_reason = _clean(reason) or "The submission meets the list criteria."
    lead = f"Merged ✅.{_who(author)} thank you for the contribution! {clean_reason}"
    return (f"{lead} It will appear on [the site]({SITE}) shortly."
            + FOOTER + marker(state))


def approved_needs_rebase(state: dict, author: str = "") -> str:
    return (f"Thank you for the contribution{_who(author)}! The entry is approved, but the PR conflicts with the "
            "current `main`. Please update your branch (rebase or merge `main`) and push: it will be merged "
            "automatically." + FOOTER + marker(state))


def approved_needs_update(state: dict, author: str = "") -> str:
    return (f"Thank you for the contribution{_who(author)}! The entry is approved, but GitHub does not let this bot "
            "merge the branch yet: it is based on an older `main` of this repository, without its latest GitHub "
            "Actions workflow changes. Please update the branch with this repository's latest `main` (the **Update "
            "branch** button on this PR, or merge the upstream `main` into your branch and push): the bot then "
            "reviews the updated branch and merges it if it still meets the bar." + FOOTER + marker(state))


def declined(reason: str, state: dict, author: str = "") -> str:
    clean_reason = _clean(reason)
    return (f"Thank you for the contribution{_who(author)}. {clean_reason}\n\n"
            f"The common rule for this list: {RULE}. {REOPEN_HINT}" + FOOTER + marker(state))


def declined_duplicate(existing_name: str, section: str, state: dict, author: str = "") -> str:
    return (f"Thank you{_who(author)}. This is already in the list as **{_clean(existing_name)}** under "
            f"*{_clean(section, preserve_section_dash=True)}*, so I will close this one as a duplicate. "
            f"If you meant to update the existing entry, please open a PR that changes that line instead. "
            f"{REOPEN_HINT}" + FOOTER + marker(state))


def changes_requested(reason: str, changes: list[str], state: dict, author: str = "") -> str:
    items = "\n".join(f"- {_clean(c)}" for c in changes if c.strip())
    lead = _clean(reason) or "A few changes are needed before it can be merged:"
    return (f"Thank you for the contribution{_who(author)}! {lead}\n\n{items}\n\n"
            "The PR is re-checked automatically after you push." + FOOTER + marker(state))


def escalated(public_reason: str, state: dict, author: str = "") -> str:
    reason = _clean(public_reason)
    body = f"Thank you for the contribution{_who(author)}! This one needs the maintainer's own review"
    body += f": {reason}" if reason else "."
    body += f"\n\n@{OWNER} please take a look ({ESCALATION_MARKER})."
    return body + FOOTER + marker(state)


def issue_added(reason: str, commit_sha: str, commit_url: str, state: dict, author: str = "") -> str:
    clean_reason = _clean(reason) or "The suggestion meets the list criteria."
    short = (commit_sha or "")[:7]
    ref = f"[`{short}`]({commit_url})" if short and commit_url else "main"
    lead = f"Added to the list in {ref} ✅.{_who(author)} thank you for the suggestion! {clean_reason}"
    return (f"{lead} It will appear on [the site]({SITE}) shortly."
            + FOOTER + marker(state))


def issue_invited_pr(reason: str, section: str, entry_line: str, state: dict, author: str = "") -> str:
    clean_reason = _clean(reason) or "This project meets the list criteria."
    sec = _clean(section, preserve_section_dash=True)
    safe_line = _clean(entry_line).replace("```", "")
    body = f"Thank you for the suggestion{_who(author)}! {clean_reason}"
    if safe_line and sec:
        body += (f"\n\nPlease open a pull request adding this entry under **{sec}** in `README.md` so it can be "
                 f"linted and merged automatically:\n\n```markdown\n{safe_line}\n```")
    else:
        body += "\n\nPlease open a pull request adding this entry to `README.md` so it can be linted and merged automatically."
    return body + FOOTER + marker(state)


def issue_declined(reason: str, state: dict, author: str = "") -> str:
    clean_reason = _clean(reason)
    return (f"Thank you for the suggestion{_who(author)}. {clean_reason}\n\n"
            f"The common rule for this list: {RULE}. {ISSUE_REOPEN_HINT}" + FOOTER + marker(state))


def issue_declined_duplicate(existing_name: str, section: str, state: dict, author: str = "") -> str:
    return (f"Thank you{_who(author)}. This is already in the list as **{_clean(existing_name)}** under "
            f"*{_clean(section, preserve_section_dash=True)}*, so I will close this issue as a duplicate."
            + FOOTER + marker(state))


def issue_escalated(public_reason: str, state: dict, author: str = "") -> str:
    reason = _clean(public_reason)
    body = f"Thank you{_who(author)}! This issue needs the maintainer's own review"
    body += f": {reason}" if reason else "."
    body += f"\n\n@{OWNER} please take a look ({ESCALATION_MARKER})."
    return body + FOOTER + marker(state)


def flood_declined(existing_num: int, state: dict, author: str = "") -> str:
    return (f"Thank you{_who(author)}. An earlier repeat submission (#{existing_num}) has already been flagged for "
            f"maintainer review, so I am closing this one for now." + FOOTER + marker(state))


def reopen_failed(state: dict, author: str = "") -> str:
    return (f"Thank you{_who(author)}, the entry now meets the bar, but this PR cannot be reopened (its branch "
            "is gone). Please open a new PR with the same change and it will be merged." + FOOTER + marker(state))


def reply(text: str, state: dict) -> str:
    return _clean(text) + FOOTER + marker(state)


def stale_closed(state: dict) -> str:
    return ("Closing this PR because the requested changes were not made within two weeks. If something was "
            "missed, please push the changes and comment here, or open a new PR." + FOOTER + marker(state))


def withdrawn(state: dict, author: str = "", item_kind: str = "PR") -> str:
    return f"Understood, closing this {item_kind}. Thank you{_who(author)}!" + FOOTER + marker(state)
