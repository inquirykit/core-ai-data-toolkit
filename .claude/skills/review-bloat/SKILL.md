---
name: review-bloat
description: Review the code for bloat and quality (dead code, duplication, needless complexity, type errors, React faults, scale traps) from a tool-ranked report, read by reviewer subagents, merged into one short list. Proposes; changes nothing.
argument-hint: "[path prefix, or 'diff' for the branch's changes]"
disable-model-invocation: true
---

Find what can be deleted, merged or made simpler without losing behaviour. Tools rank the candidates; reviewers read
only those; this session reads only the report and the reviewers' findings. Aim to keep this session under ~40k
tokens: never open a source file here.

## 1. Measure

```sh
export PATH="$HOME/.nvm/versions/node/v24.21.0/bin:$HOME/.local/bin:$PATH"   # npx and uvx, if not on PATH
python3 scripts/bloat_report.py --top 30 > "$SCRATCH/bloat.md"
```

`$SCRATCH` is this session's scratchpad. The report is about 2k tokens: read it whole. A section that says
_Skipped_ names the missing tool; go on without it.

Scope by `$ARGUMENTS`: a path prefix keeps only rows under it; `diff` keeps rows in the files
`git diff --name-only $(git merge-base main HEAD)` lists; nothing keeps all.

## 2. What the owner already decided

Spawn one Explore agent: from the memory folder's review notes (the files named `*review*`, `simplification-pass*`,
`keep-additions-simple*`), list every suggestion the owner rejected, left alone or kept on purpose, one line each,
under 600 words, to `$SCRATCH/decided.md`. Reviewers read that file; a finding it covers is dropped. Past reviews
re-proposed rejected ideas, and that is the bloat a review adds itself.

## 3. Group

Put the candidates in at most 6 groups by area (a package, or a section of the pages), each a hotspot file with its
complex functions, unused names and duplicates. Drop an area with nothing but low-confidence vulture hits.

## 4. Review

One Agent per group, `model: "fable"`, all in one message. Each brief carries its candidates from the report
(paths, lines, names) and these rules:

- Read by `grep -n` and line ranges (`sed -n a,bp`); never a whole file over 300 lines. Read a candidate, its
  callers and its tests, nothing else.
- An "unused" candidate is confirmed by `grep -rnw <name> src tests frontend/src frontend/e2e main.py scripts`
  before it is reported. vulture and knip miss uses by name: routes, `@register`, `BaseModel` hooks, framework
  overrides (`HTMLParser.handle_*`, httpx `auth_flow`), lazy imports.
- A type error or a React hit is a fault only once read: report the real ones (a None that can reach the call, a
  hook reading a value it does not list), and for a package one or two errors from clean, the fix that lets it join
  the Makefile's `TYPED`.
- Ask of each: can it be deleted, merged with its twin, or written with fewer branches, with every test still
  passing? Size alone is not a finding: AGENTS.md's structure and `$SCRATCH/decided.md` stand.
- Scale: report only what is seen in the code read: a statement per row where one set-based statement would do, a
  list not paged, blocking work on the event loop, per-request work that could be done once.
- Report findings only, under 400 words, each: `file:line`, the change in one sentence, lines saved, risk
  (low/medium/high), and the test that proves it. No sections for what was fine.

## 5. Merge

Drop duplicates and anything `decided.md` covers. Rank by lines saved over risk. Give the owner at most 15 findings
as a table (where, change, saved, risk), then one line on what the tools showed as healthy (for example: duplication
0.1%).

Change no code. Ask whether to add the findings the owner picks as backlog tasks (`backlog task create`), and save
the rejected ones to the review notes in memory, so the next run skips them.
