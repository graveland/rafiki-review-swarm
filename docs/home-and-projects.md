# The home and the data dir

A home is your own git repository. It holds the projects you review, the lenses
you add on top of the shipped ones, and a small shim the daemon runs. It is
configuration and content: nothing a stage runs writes into it.

A data dir is an absolute path outside every checkout. It holds every run, every
compiled lens build and the optional sandbox daemon. The executor must be able to
write it as well as the process that starts a stage.

## Home layout

```
<home>/
  pyproject.toml
  scripts/review.py
  projects/<name>/
    project.json
    pr.json
    severity.md
    evidence.md
    tools.md                # optional: tools the machine offers seats
    gold/<ref>.jsonl
    audit.json              # optional: whole-repo audit configuration
  lenses/                   # optional: your personal lens layer
    <lens>.md
```

### `projects/<name>/project.json`

```json
{
  "name": "example",
  "target": "~/code/example",
  "include": ["src/**", "README.md"],
  "must_cover": ["src/**"],
  "context_files": ["README.md"]
}
```

The code reads these keys:

- `name`: the project identity and the name of its run directory. Required.
- `target`: the checkout to review. It is expanded and resolved. Required.
  When the target carries `.review/project.json`, that directory is the project's
  config instead of `projects/<name>/` (for a target you do not want to write into,
  keep the config in the home).
- `include`: globs matched against the target's tracked files. Only matching
  files enter a run. Required.
- `must_cover`: globs matched against the included files. At least one included
  file must match one of these globs; otherwise the run is refused. Required.
- `context_files`: extra files each map, find and verify seat reads. Optional.
- `freeze`: `false` makes a whole-repo audit run (`run new`) review the target
  checkout itself instead of a frozen copy of it. Optional; default `true`.
  `run new` refuses a dirty checkout, or one whose HEAD is not the requested
  `--ref`, and every stage refuses to start once the checkout has moved, so
  leave it alone for the length of the run (work in a worktree meanwhile). It
  suits a machine whose other tooling, such as a local code index, already
  describes the checkout. PR runs always freeze their head and base trees.

### `projects/<name>/pr.json`

This file names the seats for the PR pipeline. `gather`, `finder`, `panel` and
`verifiers` are required; a missing one is refused before a seat is spawned.

```json
{
  "confirm_over_tokens": 150000,
  "finder": "review-pr:finder",
  "gather": "review-pr:gather",
  "panel": ["review-pr:panel-1", "review-pr:panel-2"],
  "verifiers": {
    "review-pr:panel-1": "review-pr:verify-1",
    "review-pr:panel-2": "review-pr:verify-2"
  }
}
```

- `gather`: the seat that builds the review packet.
- `finder`: the seat used for finder cells.
- `panel`: the always-on panel seats, in order.
- `verifiers`: one verifier seat per panel seat.
- `confirm_over_tokens`: when the packet's token count is over this number,
  gather stops at `awaiting-confirm`. Optional; no threshold means no stop.
- `lens_dir`: the project's lens layer. Optional; see `docs/lenses.md`.
- `finders`: `"triggered"` (the default) gives a finder cell to each triggered
  lens; `"all"` gives one to every lens.
- `split_groups`: `true` splits finder work by the gather seat's file groups.
  Default `false`.
- `verify_claims`: `true` sends "checked: nothing" answers to verifiers.
  Default `false`.
- `lite`: the optional configuration for the single-stage `pr` and `design`
  path. Set `gather` and `panel` (a nonempty list). The gather preset must be
  fundi. A fundi panel seat forks once per focus; a claude-kind seat gets one
  independent whole-change cell. Lite PRs use claim verification by default and
  ignore `consolidate`. Design runs and PRs with `verify: false` require
  `consolidate`, which forks the gatherer when it is fundi and the pack fits,
  and reads independently otherwise. Default claim mode also needs the merge
  and verifier presets installed on the daemon and direct model routes, as
  described below. Check these before launching existing lite PR configurations.
- `packet_exclude`: globs (`fnmatchcase`, so `*` crosses `/`) for changed files
  the packet leaves out whole, such as generated code. The change itself still
  reaches every seat through `packet/diff.patch`, and a range the gather seat
  asks for inside such a file is kept. Each drop is recorded as `packet-drop`
  friction. Default none.

### PR verification policy

For a `pr` run with a `lite` section in `pr.json`, lite uses claim
verification by default, even when no `verify` block is present. The full tier
remains opt-in: add `"verify": {}` at the top level to opt in full as well, or
add it inside `full` to opt in only full. An object inside `lite` or `full`
overrides top-level values key by key for that tier. Set `"verify": false` at
the top level to disable claim verification in both tiers, or inside a tier to
disable only that tier. A tier-level object after top-level `false` re-enables
that tier with its defaults; a tier-level `false` overrides a top-level object.
For PR runs, only `false` or an object is accepted; `null` and `true` are
invalid. An already-created run resolves its frozen `pr.json` when lite starts,
so an older PR without a block now uses the default and needs a frozen base.
To retain legacy behavior, start a new run with the opt-out in its project config.
`delta` always uses legacy verification in the full pipeline: its base is the
previous review's head, not the original PR base. `lite` supports `pr` and
`design` only. Design always uses legacy verification; whole-repository audit
stages and their presets are separate.

| Key | Meaning | Lite default | Full default |
| --- | --- | --- | --- |
| `per_claim` | Positive integer, baseline vote slots per canonical claim | `1` | `2` |
| `escalate` | Distinct severities (`S1`, `S2`, `S3`) that add slots when the first baseline vote is `real` at one of these severities | `["S1"]` | `[]` |
| `escalate_to` | Positive integer, target slot count on escalation | `2` | `2` |
| `compare_base` | Read the frozen base as well as the frozen head | `true` | `true` |
| `cross_family` | Prefer family separation when selecting claim ballots | `true` | `true` |

With `compare_base: true`, the run needs `tree/` and `base_tree/`. The verifier
checks head first. If a deciding head line prevents the consequence, the claim
is `not-real` with that refutation, without consulting base. If head
reachability is uncertain, the claim is `unproven`.

A `real` vote requires a quoted head trigger and a `preconditions` array naming
all prerequisites. Each entry carries `condition`, `source` (`production-code`
or `documented-action`), head-relative `file`, positive one-based `line`, exact
`quote`, and `explanation` of how the condition arises. The driver checks the
citation against frozen head; the verifier must reason about its meaning and
completeness. Test fixtures and hand edits do not establish production states.
Rare paths and documented operator or user actions can be reachable. The
verifier never executes source code, builds or tests.

Only after establishing head reachability does the verifier compare the same
trigger on base. Attribution is `introduced` if base does not reach the
consequence, `pre-existing` if base also reaches it with no new safeguard, or
`incomplete` if an added safeguard was intended to prevent it but misses the
case. Each attribution needs quoted base evidence; `incomplete` also needs
`added_guard` quoting the new safeguard and explaining the missed case.
Inconclusive or disabled comparison yields `unknown` attribution, not an
unproven head verdict. Attribution disagreement does not contest reachability.

`verify_claims: true` also checks "checked: nothing" answers before merge so
refutations are included as raw findings.

Lite uses `review-merge:merge`, `review-lite:verify-claude` and
`review-lite:verify-gpt` in fresh children. Full claim verification shares the
merge seat. Claim preflight requires the merge and GPT verifier seats to be
`fundi`, with an explicit tools subset of `read`, `glob`, `grep`, and `ls`, an
explicit MCP server subset of `codescan`, and `max_children: 0`.
The Claude verifier must be `claude` with an `anthropic/` model. Its read-only
policy is prompt-only, like the full-tier Claude verifiers; it has the tools
of its Claude login, not a per-tool allowlist.
Claim mode requires direct GPT (`gpt/`, `gptapi/`) routes for `fundi` seats
and `anthropic/` routes for `claude` seats, without routing specs. An active
daemon quota parking label keeps a child in its
slot; terminal provider unavailability can trigger a retry on another eligible
seat. A weaker retry is marked as a family fallback.
Same-family means actual source overlap, whether or not there was a retry.
Required slots that cannot be filled may leave the claim `unproven`.
Checks are instructed to read frozen evidence and not execute code. This is not
a filesystem sandbox or a guarantee that the evidence cannot reveal its author.

Choose either full `gather` or `lite` for a fresh run. They do not share an
atomic claim, so the operator must never start both on the same run. Use a
separate run to compare tiers.

Lite needs at least one usable panel response, even if its findings list is
empty. If none is usable, the run ends `lite-failed`. For cost reconciliation,
`review/NN/state.json` records lite child IDs as keys in `children` when spawn
returns, with `job` and `conversation_id` per child. Claim verification workers
remain in the `children` map of `verify/NN/state.json`.

`pr abort` refuses while `lite.lock` exists. The status `lite-running` alone
is not a blocker: it can remain after the process and lock are gone. To stop
workers on a live lite run, use `review-swarm stop <run-id>` without `--stage`
so it includes the verification workers. If `lite.lock` remains, verify that
its owner process is dead before removing the stale lock, then retry `pr abort`.
Never remove the lock while its owner is live. Abort takes the same exclusive
lock as lite and rechecks the run state before saving `aborted`.

`grade`, `report` and `compare-pr` refuse incomplete lite runs, including runs
aborted from `lite-running` or `lite-failed`, even if no verify attempt exists.
Any verify artifacts stay on disk for inspection, but do not make the run
eligible for grading, reporting or comparison.

New attempts use `claim-v2`. Reports put real claims in verified severity and
attribution groups, show base evidence per vote, then list contested and
unproven claims and fold not-real claims with their refutations. The headline
counts all real S1 and S2 claims, with an attribution split alongside it.
`compare-pr` and `grade` use reachability, with attribution advisory. Gold
cases whose labels were established by tests have separate discovery recall
and classification; undiscovered cases do not reduce classification accuracy.
An aligned case with a missing or invalid ballot counts as discovered but is
unmeasured for classification.
Historical reports retain their native presentation. For regrading a `claim-v1`
attempt, `load_claim_rows(vdir, reachability=True)` maps introduced, incomplete,
and pre-existing to real in memory, without synthesizing head prerequisites or
rewriting historical verification artifacts. Historical votes do not satisfy
new evidence requirements merely because their labels were converted.
Raised severity is retained separately, and every raw occurrence (`R000001`,
etc.) belongs to exactly one claim and appears in the appendix. Align using
member evidence rather than location alone. In `grades.jsonl`, a claim's grade
key is `verify/NN/C01` (attempt and claim ID), not the member row ID or the
legacy file/bucket key. A reviewed alignment names the canonical gold slug in
`bug`. Use the generated `verify/NN/gold/case/<case>` or, for caseless gold,
`verify/NN/gold/bug/<slug>` record to mark `alignment_review: missing` after
checking all claims. Leave it blank if unreviewed. `pr dispose` records triage
against the claim key (or the legacy bucket key); it does not grade calibration.

### `projects/<name>/severity.md` and `evidence.md`

Both are plain markdown with no keys. Their text is inserted into prompts:
`severity.md` into the defect finder and the PR verifier, `evidence.md` into the
defect and drift finders. Write the bar you want enforced, not a generic essay.

### `projects/<name>/tools.md`

Optional plain markdown, inserted into every seat's task (mapper, finders,
panel, gather and verifiers in both pipelines), just before the answer
contract. Use it for what the machine running the review offers beyond a seat's
built-in tools: a code index and the tree name to scope it to, say. A tool a
seat is not told about tends to go unused, particularly a deferred MCP tool it
would have to search for. Keep it to what the seat should do with the tool;
the seat already knows how to call it.

### `projects/<name>/gold/<ref>.jsonl`

A gold set is the graded answer key for one frozen revision. It lives in the
home, never in the target: fixing a bug upstream does not invalidate a snapshot
that already recorded it.

One JSON object per line, one bug per object:

- `bug`: the bug's slug. Required. A lens's `catches` names these slugs, and the
  build refuses a slug no gold line carries.
- `grade`: `real`, `mixed`, `nit` or `wrong`. Recall counts `real` and `mixed`
  as real bugs.
- `expected_verdict`: optional historical verdict label. Claim comparisons map
  `introduced`, `incomplete`, and `pre-existing` to head reachability `real`.
- `expected_reachability`: optional `real` or `not-real`, overriding the
  historical label for reachability comparisons. Set `test_established: true`
  only when an executed test established that label on the pinned revision.
- `description`: what the bug is.
- `locations`: a list of `file:line` strings. A finding matches a gold bug when
  it is in the same file and within 30 lines of one of these.
- `titles`: a list of short titles, used to break a tie when two known bugs sit
  near the same lines.
- `found_by`: who or what found the bug.
- `graded_by`: who graded it. Every entry records this; a first-pass model grade
  stays marked until a human reviews it.
- `commit`: the short commit sha where the bug is present. A comparison counts
  only entries whose `commit` is a prefix of the run's head.

Conventions:

- The commit is the identity; a tag is a convenience. Tag `review-baseline-N` in
  repositories you own. For an upstream repository, record the sha and do not
  push a tag there.
- Gold sets only grow. Append newly graded bugs and re-score old runs against
  the current set rather than rewriting the answer key.
- A gold set describes one snapshot, so grade it against that snapshot even
  after the bugs are fixed.

### `projects/<name>/audit.json`

Optional. It configures the whole-repo audit pipeline:

- `lens_dir`: the project's lens layer for audit.
- `exclude_lenses`: lens names to leave out.
- `seats`: a mapping of `mapper`, `finder` and `verifier` to seat names.
- `lens_seats`: a mapping of lens name to the finder seat for that lens.
- `test_globs`: globs that identify tests.
- `honor_map_lenses`: `false` runs every lens everywhere instead of only the
  lenses the map chose. Default `true`.

Without `audit.json`, the project uses its hand-written `concerns.json` and the
shipped `review:*` seats.

### `lenses/`

Your personal lens layer. The shipped lenses are in the engine, this layer is
read next, and the project's `lens_dir` is read last. See `docs/lenses.md` for
the file format and the `replaces` rules.

### `scripts/review.py`

The shim the daemon runs as a script child. It supplies `--home` from its own
location and forwards every argument it receives, which is how `launch` passes
`--data` only:

```python
import sys
from pathlib import Path

from review_swarm.cli import review_main

sys.exit(review_main(["--home", str(Path(__file__).resolve().parents[1]), *sys.argv[1:]]))
```

### `pyproject.toml`

Pins the engine as a dependency and installs the `review-swarm` console script
into the home's environment. `uv sync` creates that environment. Set the pin to
the tag or commit you want to run.

## Data dir layout

```
<data>/
  runs/<project>/<run-id>/
    run.json
    state.json
    project/
    tree/
    base_tree/
    packet/
    review/
    verify/
    grades.jsonl
  builds/<project>/
    concerns.json
    lenses.manifest.json
  .daemon/
```

- `runs/`: one directory per run. `run.json` records the target, the pinned
  commits and the changed files. `state.json` records the status. `project/` is
  the project snapshot the run was started with. `tree/` and `base_tree/` are
  the frozen commits every seat reads. `packet/` is the gather stage's output.
  `review/` and `verify/` hold numbered attempts. `grades.jsonl` is the grading
  sheet.
- `builds/<project>/`: `lenses build` output. `concerns.json` is what the stages
  read; `lenses.manifest.json` records each lens's source and sha256.
- `.daemon/`: sandbox binaries, logs, isolated XDG directories and
  `daemon.json`, written only when the sandbox target is used.

Nothing a stage runs writes into the home. A run reads the home for configuration
and content, then writes every output under the data dir.
