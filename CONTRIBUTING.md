# Contributing

Your contributions are always welcome!

## What gets accepted

This is a curated list, so a submission needs proof that platform engineers already use and value it:

* **Tools:** at least **50 real GitHub stars**, or at least **5 real public user/client feedbacks**
  (case studies, independent reviews, write-ups or talks by users). Link that evidence in the PR or issue
  description.
* **Time in public use:** a project that is brand-new with modest traction is too early (for repos under
  30 days old, expect 100+ organic stars and active forks; otherwise 30+ days and 50+ organic stars, or
  5+ independent public user feedbacks).
* **Articles, videos and other resources:** original, substantial content from a credible source. Marketing
  pages, SEO comparison posts and AI-generated listicles are declined.
* **Edits and renames:** broken-link fixes, verified renames/rebrands, and verifiable factual updates to
  existing entries are welcome.
* **Disclose your affiliation** if you work on the project. Every submission is judged strictly on the
  public adoption and relevance bar above.

## How submissions are reviewed

Pull requests and tool-suggestion issues are reviewed automatically by an AI reviewer that applies the
rules above, then merges/adds the entry, requests formatting changes, or declines it with a short factual
reason.

* If you open a **tool-suggestion issue** that meets the bar, the bot lints and adds it to `README.md`
  automatically (or provides the formatted entry for a PR if lint fails). If it does not meet the bar yet,
  the issue is closed with the reason.
* If you have new evidence (links), reply on the PR or issue. If you want clarification on a decline,
  disagree with a decision, or are reporting a bug, takedown, legal, or security issue, comment and the
  maintainer will review it directly.

## Guidelines

Run a linter before a commit:

```
$ npm install
$ npm test
```

## Examples

* Adding a link:
```
- [Descriptive Name](URL) - Optional short description.
```

* Adding a link with sub-links:
```
- [Link Descriptive Name](URL)
	- [Sub-link1 Descriptive Name](URL)
	- [Sub-link2 Descriptive Name](URL) - Optional short description.
```

* Adding a new section:
  New top-level sections are rare; please open an issue first if no existing section fits.
