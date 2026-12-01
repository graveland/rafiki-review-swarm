# review-swarm: PR cross-validation - cluster the pooled findings, route each
# issue to fresh verifier seats, and turn checked-nothing claims into findings
"""What a review ends up showing is decided here, so the rules are explicit.

The 30-line bucket groups a row of `verdicts.jsonl` and picks verifier seats; it
never decides what is verified. Every distinct issue in a bucket is verified in
its own right, by fresh children of the panel seats that did not raise it (two
seats of different families when only a finder raised it), refute-by-default, and
a verifier is never told which model raised the claim. One issue's votes can
never stand in for another's.

A bucket is confirmed only if every issue in it is confirmed by all its
verifiers, contested if any issue's votes split (or two issues disagree, which is
the same thing at bucket level: never dropped, always shown), refuted only if
every issue's votes are all-refute, and incomplete if any issue's resolution is
incomplete. All four verdicts get a row; a refuted row stays in the run for
calibration and is not shown.

Every "checked: nothing, because" answer is a claim of the same kind, and a
refuted one always becomes a finding: the verifier's own if it gave one, and
otherwise a synthesized lens-unanswered finding, because a refuted claim that
becomes nothing is a finding dropped between the seats. A "findings" answer is
not a claim: it is checked against the candidates, and one this seat raised no
finding for is an instruction breach, not a free pass past every attack.
"""

from collections import Counter, defaultdict, deque
from contextlib import suppress
from pathlib import Path
import itertools
import json
import os
import re
import stat
import sys
import time

from . import analysis, pr_claims, pr_gather, pr_review
from .common import AtCap, Fail, PROMPTS, fanout, last_json_block, now_iso, render_prompt
from .pr_state import (
    append_friction,
    friction_attempt,
    friction_stage,
    load_state,
    save_state,
)
from .presets import live_seat, seat_kind
from .rafiki_io import answer_with_json, final_answer, prefill_read
from .runs import next_attempt, run_cwd, run_text, with_tools
from .stages import AT_CAP, child_metrics, clock_expired, model_labels, settled

# The only checklist answer that is not a claim, and the canonical spelling of
# the one that is. Anything else is still a claim (an answer that is neither is
# not an answer), but it is a spelling the prompt does not offer, so it is also
# recorded as friction: nothing falls through, and nothing falls through quietly.
# "findings" is not a claim, but it is not trusted either: verify_run checks it
# against the candidates, and an answer nothing backs is an instruction breach.
FINDINGS = "findings"
NOTHING = "nothing"

# The stage's claim on the run, held for as long as a verify is running. It is a
# file rather than the state.json marker (which stays as the visible mirror)
# because creating it is the atomic step (O_EXCL): two invocations that both read
# `verifying` cannot both claim, while they could both read-then-write the same
# marker.
CLAIM = "verify.lock"

# Job directories and spawn names are observable (a reviewer reads the run), so
# they are built in one place: a bucket key is "file:bucket", which is neither a
# safe directory name nor short.
_SLUG = re.compile(r"[^A-Za-z0-9._-]")


def safe_slug(text):
    return _SLUG.sub("_", str(text))[:40]


def job_key(kind, index, tag, seat):
    """The directory one verifier job writes under verify/NN/. `index` is the
    job's position in the deterministic order, so a job dir means the same thing
    on every run."""
    short = str(seat).split(":")[-1]
    if kind == "claim":
        return f"claim-{index:02d}-{short}"
    return f"{index:02d}-{safe_slug(tag)}-{short}"


def child_name(run_id, attempt, key):
    return f"prverify-{run_id}-{attempt}-{key}"[:120]


def cluster(candidates: list[dict]) -> list[dict]:
    """Pool findings into buckets: same file and 30-line bucket
    (`analysis.issue_key`). Members are sorted by id and buckets by key, so the
    grouping is the same on every run. The representative is the member with the
    longest evidence (ties to the lowest id): the bucket's headline is the
    best-argued claim in it, and it does not drift between runs. Every member
    keeps its own id, so the bucket never loses one behind the other."""
    groups: dict[str, list[dict]] = {}
    for f in candidates:
        groups.setdefault(analysis.issue_key(f), []).append(f)
    out = []
    for key in sorted(groups):
        members = sorted(groups[key], key=lambda f: str(f.get("id") or ""))
        out.append({
            "key": key,
            "members": members,
            "raised_by": sorted({str(m["raised_by"]) for m in members if m.get("raised_by")}),
            "source": sorted({str(m["source"]) for m in members if m.get("source")}),
            "representative": max(members, key=lambda f: len(str(f.get("evidence") or ""))),
        })
    return out


def member_units(cl: dict) -> list[dict]:
    """One verification unit per distinct finding id in a bucket, in id order.

    Two seats that raised the same issue keep one unit (a second copy is not a
    second opinion to check) and the unit carries every seat that raised it, so
    none of them can be picked to check it. The claim put to the verifiers is the
    best-argued of that id's copies.
    """
    by_id: dict[str, list[dict]] = {}
    for m in cl["members"]:
        by_id.setdefault(str(m.get("id") or ""), []).append(m)
    return [{"id": mid, "member": max(by_id[mid], key=lambda f: len(str(f.get("evidence") or ""))),
             "raised_by": sorted({str(m["raised_by"]) for m in by_id[mid] if m.get("raised_by")})}
            for mid in sorted(by_id)]


def assign_verifiers(cl: dict, panel: list[str], verifiers: dict[str, str],
                     families: dict[str, str], *, exclude_family: str | None = None,
                     shortfalls: list | None = None) -> list[str]:
    """The verifier seats for one issue, in panel order.

    A seat that raised the issue never verifies it, and neither does the verifier
    twin of a panel seat that raised it: a claim the review-pr:verify-2 seat
    refuted comes back as raised_by review-pr:verify-2, and comparing panel seat
    names alone would hand that same child its own finding to check. Every seat
    named in `raised` stays out of the fallback list too, so no path out of this
    function returns a seat that raised the issue.

    `exclude_family` is the finder's own family: a finder-raised issue must not be
    checked by the model that raised it. Every place the two-families rule has to
    be weakened is appended to `shortfalls` (the caller records it as friction):
    a weaker check that is recorded is not the same as a silently weaker one.
    """

    def note(msg):
        if shortfalls is not None:
            shortfalls.append(msg)

    def two_families(seats):
        """The first two of `seats` whose families differ, in the given order."""
        chosen, fams = [], set()
        for s in seats:
            fam = families.get(s) or s
            if fam in fams:
                continue
            chosen.append(s)
            fams.add(fam)
            if len(chosen) == 2:
                break
        return chosen

    raised = set(cl.get("raised_by") or [])
    excluded = {s for s in panel if s in raised or verifiers.get(s) in raised}
    other = [s for s in panel if s not in excluded]
    if not other:
        seats = []
    elif raised & (set(panel) | set(verifiers.values())):
        seats = other
    else:
        # Raised by finders only: two seats whose families differ, so the
        # cross-check is not two samples of one model. The finder's own family is
        # the last resort, not a bar: excluding it first is what turned a panel of
        # three into a Fail.
        cands = list(other)
        outside = [s for s in cands
                   if not exclude_family or (families.get(s) or s) != exclude_family]
        if exclude_family and not outside and cands:
            note(f"{cl.get('key')}: every seat left runs the finder's own family `{exclude_family}`")
        chosen = two_families(outside)
        if len(chosen) < 2 and len(outside) != len(cands):
            # One outside seat is not a pair, so the finder's family comes back in:
            # two different families matter more than the exact pair, and the
            # weakening is recorded.
            chosen = two_families(cands)
            if len(chosen) == 2:
                note(f"{cl.get('key')}: only {len(outside)} seat(s) outside the finder's family "
                     f"`{exclude_family}`; the pair includes one of those seats")
        if len(chosen) < 2:
            if len(cands) < 2:
                raise Fail(f"issue {cl.get('key')!r}: finder-raised with {len(cands)} panel seat(s) "
                           f"able to check it; two fresh children are required")
            note(f"{cl.get('key')}: the seats left are all of one family "
                 f"({sorted({families.get(s) or s for s in cands})}); two seats of that family check it")
            chosen = cands[:2]
        seats = chosen
    out, seen = [], set()
    for s in seats:
        v = verifiers.get(s)
        if v and v not in seen and v not in raised:
            seen.add(v)
            out.append(v)
    if not out:
        # No panel seat is left, so the verifier twins stand in: every verifier
        # seat whose panel seat did not raise the issue, and when there is none,
        # every verifier seat that did not itself raise it (the twins are fresh
        # children of the panel, and a unanimous panel is still checked by fresh
        # children rather than taken on trust).
        out = [v for v in sorted(set(verifiers.values())) if v not in raised]
    if not out and not any(verifiers.values()):
        # Only a config with no verifier at all is a failure here: it cannot check
        # anything, and nothing the stage does can fix it. An issue whose every
        # verifier raised it returns empty instead, and the caller records it as
        # incomplete: a dead stage loses every other verdict.
        raise Fail(f"issue {cl.get('key')!r}: pr.json maps no panel seat to a verifier seat "
                   f"(verifiers {verifiers})")
    return out


def verdict(votes: list[dict]) -> str:
    """Refute-by-default, over the votes one issue actually got. A vote that is
    absent or carries no boolean `refuted` makes the issue incomplete: an
    unverified issue is not a dismissed one. Every vote a boolean and all uphold
    -> confirmed; all refute -> refuted; anything in between -> contested.
    """
    if not votes:
        return "incomplete"
    refuted = []
    for v in votes:
        r = v.get("refuted") if isinstance(v, dict) else None
        if not isinstance(r, bool):
            return "incomplete"
        refuted.append(r)
    if all(r is False for r in refuted):
        return "confirmed"
    if all(r is True for r in refuted):
        return "refuted"
    return "contested"


def cluster_verdict(member_verdicts: list[str]) -> str:
    """A bucket's verdict from its issues'. Incomplete first: one issue whose
    resolution never arrived leaves the bucket unproven, whatever its neighbours
    said. Then all-confirmed and all-refuted; everything else (one issue split, or
    two issues disagreeing) is contested and shown with both sides."""
    if any(v == "incomplete" for v in member_verdicts):
        return "incomplete"
    if member_verdicts and all(v == "confirmed" for v in member_verdicts):
        return "confirmed"
    if member_verdicts and all(v == "refuted" for v in member_verdicts):
        return "refuted"
    return "contested"


def vote_tally(votes: list[dict]) -> dict:
    """{refuted value: how many votes}, unparseable votes left out."""
    counts: dict[bool, int] = {True: 0, False: 0}
    for v in votes:
        r = v.get("refuted")
        if isinstance(r, bool):
            counts[r] += 1
    return counts


def minority_side(votes: list[dict]) -> set:
    """The `refuted` value(s) held by strictly fewer votes. An even split has no
    minority side (neither side lost), so nothing is reported for it."""
    counts = {r: n for r, n in vote_tally(votes).items() if n}
    if len(counts) < 2 or min(counts.values()) == max(counts.values()):
        return set()
    low = min(counts.values())
    return {r for r, n in counts.items() if n == low}


def seat_family(kind: str, model: str | None) -> str:
    """The provider family of a seat, from its own model id: the segment after
    "openrouter/" (`openai`, `z-ai`, `~deepseek`), and `anthropic` for a
    claude-kind seat. An unknown model gives "": the caller treats that as a
    family of its own rather than as equal to every other unknown."""
    if kind == "claude":
        return "anthropic"
    m = str(model or "")
    m = m.removeprefix("openrouter/")
    return m.split("/")[0]


def _model_of(live):
    """The model id on a live preset row. The daemon's PresetRow carries the
    fields directly; the test fake wraps them under "spec", the same two shapes
    presets.seat_kind accepts."""
    spec = (live.get("spec") or live) if isinstance(live, dict) else live
    if isinstance(spec, dict):
        return spec.get("model")
    return getattr(spec, "model", None)


def preset_family(rk, preset: str) -> str:
    """The family of one preset, from its live kind and model. A preset that does
    not exist is a Fail naming it: the finder's family decides which seats may
    check a finder-raised issue, so a guess would change who verifies what."""
    kind = seat_kind(rk, preset)  # Fails when the preset is missing
    return seat_family(kind, _model_of(live_seat(rk, preset)))


def verifier_families(rk, panel: list[str], verifiers: dict[str, str]) -> dict[str, str]:
    """{panel seat: the family of ITS VERIFIER SEAT}. The verifier preset is what
    runs, so the family has to come from it, not from the panel twin it mirrors.

    Reading them here also validates the whole mapping before a single job is paid
    for: a panel seat with no verifier cannot be checked at all, two panel seats
    sharing one verifier seat would narrow a check to one child, and a verifier
    preset that is not on the daemon cannot be spawned.
    """
    if not panel:
        raise Fail("pr.json: no panel seats to verify with")
    missing = [s for s in panel if not verifiers.get(s)]
    if missing:
        raise Fail(f"pr.json: no verifier seat for panel seat(s) {', '.join(missing)}")
    owner, shared = {}, []
    for s in panel:
        if verifiers[s] in owner:
            shared.append(f"{owner[verifiers[s]]} and {s} both use {verifiers[s]}")
        owner[verifiers[s]] = s
    if shared:
        raise Fail(f"pr.json: distinct verifier seats are required, so each panel seat's claim gets its "
                   f"own child; {'; '.join(shared)}")
    return {s: preset_family(rk, verifiers[s]) for s in panel}


def review_attempt(rdir, want=None):
    """The review attempt to verify: the newest NN, which is the one the run's
    `verifying` status was set for. `want` names an older attempt explicitly."""
    reviews = rdir / "review"
    if want:
        d = reviews / str(want)
        if not (d / "candidates.jsonl").exists():
            raise Fail(f"{d}/candidates.jsonl not found")
        return d
    dirs = sorted((p for p in reviews.iterdir() if p.is_dir() and p.name.isdigit()),
                  key=lambda p: int(p.name)) if reviews.is_dir() else []
    if not dirs:
        raise Fail(f"no review attempt under {reviews}; review the run first")
    return dirs[-1]


def _read(path):
    """An input this stage needs, kept raw when it is not json: every one of them
    is written by an earlier stage, so an absent file means the run is not ready
    for this stage, not that something should be skipped."""
    if not path.exists():
        raise Fail(f"{path} not found; the run is not ready to verify")
    return path.read_text()


def read_jsonl(path, what):
    """The JSONL arm of pr_review.read_json: a broken line is a Fail naming the
    file and the line, not a bare json error with no path."""
    out = []
    for n, line in enumerate(_read(path).splitlines(), 1):
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError as e:
            raise Fail(f"{path}: {what} line {n}: {e}") from e
    return out


def normalize(f: dict, notes: list | None = None) -> dict:
    """A pooled finding with an int line and its own id, whatever the model wrote
    in the line or id field: the bucket key and the id both need a value the stage
    controls, and a model-supplied id ("F1", or another finding's id) would tie two
    distinct issues together and leave one of them unverified.

    A line that was absent, null or text is pooled as 0, and every such coercion is
    appended to `notes` (the caller records it as friction): the line sets both the
    bucket and part of the id, so a silent 0 moves the finding and nothing says so.
    """
    out = dict(f)
    out["line"] = pr_review.int_line(f)
    out["id"] = pr_review.finding_id(out)
    if notes is not None:
        raw = f.get("line")
        if not isinstance(raw, int) or isinstance(raw, bool) or raw != out["line"]:
            notes.append(f"{out['id']}: line {raw!r} is not an int on the finding; pooled as "
                         f"{out['line']}, which is its bucket and part of its id")
    return out


def record_line_notes(rdir, notes, seat: str = "") -> None:
    """One friction entry per line `normalize` had to coerce, naming the finding.
    `seat` is the seat whose answer carried the finding, when there is one."""
    for note in notes:
        append_friction(rdir, {"seat": seat, "kind": "line-coerced", "note": note})


def claim_answer(answer) -> tuple[str, bool]:
    """(kind, canonical) for one checklist answer. Only "findings" is not a claim;
    everything else is one, including the prose spelling the panel prompt itself
    offers ("checked: nothing, because ..."), a different capitalisation and a
    null. `canonical` is False for anything but those two spellings, which the
    caller records as friction.
    """
    text = " ".join(str(answer).split()).lower() if answer is not None else ""
    if text == FINDINGS:
        return "findings", True
    return "claim", text == NOTHING


def claim_reason(c: dict) -> str:
    """The reason to put to the verifiers. The schema has a `reason` field, but a
    seat that follows the prompt's prose form writes the whole
    "checked: nothing, because <reason>" into `answer` and leaves `reason` empty,
    so the answer text stands in when there is nothing else."""
    reason = str(c.get("reason") or "").strip()
    if reason:
        return reason
    answer = c.get("answer")
    if isinstance(answer, str) and " ".join(answer.split()).lower() not in (NOTHING, FINDINGS):
        return answer.strip()
    return ""


def backed_lenses(candidates: list[dict]) -> set[tuple[str, str]]:
    """The (seat, lens) pairs the pooled findings back. A checklist answer of
    "findings" is honest only when the seat that gave it raised a finding naming
    that lens: the answer is a claim about that seat's own review, so another
    seat's finding cannot stand for it, and a finding that names no lens stands
    for nothing at all."""
    out = set()
    for f in candidates:
        lens = str(f.get("lens") or "").strip()
        if lens:
            out.add((str(f.get("raised_by") or ""), lens))
    return out


def refutation(lens: str, seat: str, reasoning: str, finding,
               notes: list | None = None, *, preserve_raw=False) -> tuple[dict, str | None]:
    """The finding a refuted claim yields, and the friction note when the verifier
    owed one and did not give it.

    A refuted claim always becomes a finding: the verifier's own when it is a
    finding object, and otherwise the lens-unanswered finding its answer stands
    for. Synthesizing it here (no location, quality, S3) keeps the design's rule
    true: a refuted "checked: nothing" is a finding, never a hole. `notes` collects
    the line coercions `normalize` makes on the verifier's own finding, which the
    caller records: a verifier-supplied finding is the one kind that reaches here
    unnormalized, so it is where an absent line is still visible.
    """
    if isinstance(finding, dict):
        raw = {**finding, "raised_by": seat, "source": f"claim:{lens}", "concern": lens}
        normalized = normalize(raw, notes=notes)
        if preserve_raw:
            if "id" in raw and not isinstance(raw["id"], str):
                raw["reported_id"] = raw.pop("id")
            return {"id": normalized["id"], **raw}, None
        return normalized, None
    text = str(reasoning or "").strip()
    found = normalize({"title": f"{lens}: refuted with no finding (lens unanswered)",
                       "category": "quality", "file": "", "line": 0, "severity": "S3",
                       "claim": text, "evidence": text, "repro": "n/a",
                       "raised_by": seat, "source": f"claim:{lens}", "concern": lens})
    return found, (f"claim:{lens}: holds=false with no finding object ({finding!r}); "
                   f"synthesized the lens-unanswered finding")


def claim_task(lens, lens_prompt, reason):
    return render_prompt("task-pr-verify-claim.md", lens=lens, lens_prompt=lens_prompt or "(none given)",
                         reason=reason or "(none given)")


def verify_task(rdir, f, lenses=None):
    """The verifier's task for one finding. A quality finding is judged against
    the purpose of the lens that raised it (real, and worth the change), not
    against the defect severity rubric: under that rubric every quality finding is
    refuted as "style", so a quality lens could never produce a confirmed finding.
    Both tasks answer in the same {"refuted": ...} shape, so voting is unchanged."""
    fields = {k: str(f.get(k, "") or "(none given)") for k in
              ("title", "file", "line", "severity", "claim", "evidence", "repro")}
    if f.get("category") == "quality":
        lens = (lenses or {}).get(str(f.get("lens") or "")) or {}
        return render_prompt("task-pr-verify-quality.md",
                             lens_prompt=str(lens.get("prompt") or "(none given)"), **fields)
    return render_prompt("task-pr-verify.md", severity_rubric=run_text(rdir, "severity.md"), **fields)


def claim_holder(path):
    """Who holds the claim, for the refusal message. An unreadable marker is
    reported as such rather than raised: the refusal is what matters."""
    try:
        doc = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        return f"marker unreadable: {e}"
    return f"pid {doc.get('pid')} since {doc.get('at')}"


def claim_verify(rdir, run):
    """Take the run for this verify before a single job is paid for. Returns the
    claim file (to release) and the state read under it.

    `status == "verifying"` is set by review and stays set for the whole stage, so
    it is not a claim on the run: a second `verify` reads the same status, passes
    the same guard and spawns a full second attempt over the first one's children
    (and the first attempt's verdicts land under an NN the second never sees). The
    claim is the file created with O_EXCL, so exactly one of two concurrent starts
    can take it. The status is read only after the claim, so the mirror this writes
    is never a state that was read before the claim and could overwrite a
    concurrent change. The same claim is mirrored into state.json, where an
    operator can see it.
    """
    path = rdir / CLAIM
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        raise Fail(f"run {run['run_id']}: a verify is already in progress "
                   f"({claim_holder(path)}). Wait for it; if that process is gone, remove {path}") from None
    except OSError as e:
        raise Fail(f"run {run['run_id']}: cannot take the verify claim at {path}: {e}") from e
    at = now_iso()
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps({"stage": "verify", "pid": os.getpid(), "at": at}, sort_keys=True) + "\n")
    except OSError as e:
        # A claim file with nothing in it is worse than none: it would refuse the
        # next verify while naming no holder.
        release_verify(rdir, path)
        raise Fail(f"claim verify {path}: {e}") from e
    # Under the claim, and only now, read the status: nothing below may write a
    # state that was read before the claim.
    state = load_state(rdir)
    if state.get("status") != "verifying":
        release_verify(rdir, path)
        raise Fail(f"run is {state.get('status')}; review it first (status must be \"verifying\")")
    # A fresh claim supersedes whatever the last attempt left behind, so a rerun
    # never reads a stale error as this attempt's.
    state.pop("verify_error", None)
    state["verify_in_progress"] = {"at": at, "pid": os.getpid()}
    try:
        save_state(rdir, state)
    except BaseException:
        release_verify(rdir, path)
        raise
    return path, state


def release_verify(rdir, path):
    """Give the claim back. Best effort and loud about it: it runs in a finally,
    so a failure here must not replace the error that brought us here, and a lock
    left behind is what refuses the next verify, so it must not go unsaid."""
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        print(f"warning: {path} not removed ({e}); the next verify will refuse until it is", file=sys.stderr)


def leave_verify_failed(rdir, state, exc) -> None:
    """A verify that dies mid-stage leaves the run defined and re-verifiable.

    The mirror marker goes, and the stage's `finally` releases the claim file, so
    the rerun a stranded run needs is not refused; the status
    is set to "verifying", the only status this stage accepts; and the cause is
    written to the run twice (an error record in state.json and friction), so a
    rerun can tell what happened to the attempt before it. A failure that left the
    run done, or left no trace at all, is what this closes.

    A stage that already finished is left alone: only its reporting can raise after
    the final save (a closed stdout, say), and flipping a done run back to
    "verifying" would send the next operator to re-verify verdicts that exist.
    """
    if state.get("status") == "done" and "verify_in_progress" not in state:
        append_friction(rdir, {"seat": "", "kind": "verify-failed",
                               "note": f"verify finished, but reporting it raised "
                                       f"{type(exc).__name__}: {exc}"})
        return
    state.pop("verify_in_progress", None)
    state["status"] = "verifying"
    state["verify_error"] = {"at": now_iso(), "error": str(exc), "type": type(exc).__name__}
    save_state(rdir, state)
    append_friction(rdir, {"seat": "", "kind": "verify-failed",
                           "note": f"verify attempt failed and left the run at \"verifying\": "
                                   f"{type(exc).__name__}: {exc}"})


@friction_stage("verify-pr")
def stage_verify_pr(rk, home, args) -> dict:
    """The guarded entry point: the run is claimed here (the file, not the status)
    and every way out of the stage either finishes it (status `done`, claim and
    mirror cleared) or records why it did not, rather than stranding `verifying`
    with no error and no rerun possible.

    BaseException, not Exception: a Ctrl-C or a kill mid-stage is exactly the way
    a run is left stranded, and the record has to be written for it too. The
    original exception is re-raised unchanged, so the caller still sees the cause.
    The claim is released in a finally, so an unwind that cannot reach the daemon
    (or cannot write its own record) still gives the run back rather than stranding
    it behind a lock.
    """
    rdir, run = home.load_run(args.run)
    claim, state = claim_verify(rdir, run)
    try:
        return verify_run(rk, args, rdir, run, state)
    except BaseException as e:
        try:
            leave_verify_failed(rdir, state, e)
        except Exception as record_error:
            print(f"warning: could not record verification failure: {record_error}", file=sys.stderr)
        raise
    finally:
        release_verify(rdir, claim)


def prepare_checklist(rdir, checklist, candidates, enabled):
    backed = backed_lenses(candidates)
    claimed = []
    for n, c in enumerate(checklist, 1):
        if not isinstance(c, dict):
            append_friction(rdir, {"seat": "", "kind": "instruction-breach",
                                   "note": f"checklist row {n} is not an object ({c!r}); no claim was read "
                                           f"from it"})
            continue
        kind, canonical = claim_answer(c.get("answer"))
        lens = str(c.get("lens") or "").strip()
        raised_by = str(c.get("raised_by") or "")
        if kind == FINDINGS:
            # A "findings" answer is not a claim verifiers can attack: it says this
            # seat raised a finding for this lens, and it is honest only when a
            # candidate backs that (its own finding, naming the lens). With no
            # backing the seat answered a lens it did not review, which is an
            # instruction breach naming the seat and the lens, never a finding
            # synthesized out of nothing.
            if (raised_by, lens) not in backed:
                append_friction(rdir, {"seat": raised_by, "kind": "instruction-breach",
                                       "note": f"lens {lens or '(none named)'}: answered findings with no "
                                               f"finding raised for it; nothing backs the answer"})
            continue
        if kind != "claim":
            continue
        if not canonical:
            append_friction(rdir, {"seat": raised_by, "kind": "instruction-breach",
                                   "note": f"lens {lens}: checklist answer {c.get('answer')!r} is neither "
                                           f"\"{FINDINGS}\" nor \"{NOTHING}\"; treated as a claim"})
        # Unverified, a claim stays in checklist.jsonl as the seat's answer;
        # verifying it is the widening verify_claims turns on.
        if enabled:
            claimed.append({"lens": lens, "reason": claim_reason(c), "raised_by": raised_by})

    return claimed


def checklist_results(rdir, tree, claimed, jobs, *, preserve_raw=False):
    claim_rows, refuted_findings = [], []
    for i, c in enumerate(claimed):
        votes, new = [], []
        for job in jobs[i]:
            v = job.get("vote") or {}
            holds = v.get("holds")
            votes.append({"seat": job["seat"], "holds": holds if isinstance(holds, bool) else None,
                          "reasoning": str(v.get("reasoning") or "")})
            if v and not isinstance(holds, bool):
                # A vote that parsed but carries no boolean is a contract breach,
                # and one friction line is what keeps it from being silent.
                append_friction(rdir, {"seat": job["seat"], "kind": "instruction-breach",
                                       "note": f"claim:{c['lens']}: vote from {job['seat']} has "
                                               f"holds={holds!r}, not true/false; the claim stays incomplete"})
            if holds is False:
                line_notes = []
                found, note = refutation(c["lens"], job["seat"], v.get("reasoning"), v.get("finding"),
                                         notes=line_notes, preserve_raw=preserve_raw)
                if note:
                    append_friction(rdir, {"seat": job["seat"], "kind": "instruction-breach", "note": note})
                record_line_notes(rdir, line_notes, seat=job["seat"])
                if found.get("file"):
                    # A synthesized refutation has no location by design, so only a
                    # located finding is worth a reference check.
                    hc = (claim_location_check(tree, normalize(found)) if preserve_raw
                          else analysis.hallucination_checks(tree, found))
                    if hc.get("unsafe_path") or hc.get("file_missing") or hc.get("line_out_of_range"):
                        append_friction(rdir, {"seat": job["seat"], "kind": "hallucination",
                                               "note": f"claim:{c['lens']} -> {found.get('file')}:"
                                                       f"{found.get('line')} {json.dumps(hc, sort_keys=True)}"})
                new.append(found)
        # Any holds=false is a refutation, whatever shape the answer came in: the
        # claim is refuted, never "incomplete", because a child answered it and
        # could not ground its "nothing".
        outcome = "refuted" if new else ("holds" if votes and all(v["holds"] is True for v in votes)
                                         else "incomplete")
        refuted_findings += new
        claim_rows.append({"key": f"claim:{i:02d}:{c['lens']}", "lens": c["lens"], "raised_by": c["raised_by"],
                           "reason": c["reason"], "verdict": outcome, "votes": votes, "findings": new})

    return claim_rows, refuted_findings


def run_verify_jobs(rk, order, spawn, collect, children, parallel, timeout, check_stop):
    """Run one bounded batch. A cap refusal does not consume a dispatch."""
    queue, pending = deque(order), {}
    check_stop()
    while queue or pending:
        check_stop()
        while queue and len(pending) < parallel:
            check_stop()
            key = queue.popleft()
            cid = spawn(key)
            if cid is AT_CAP:
                if not pending:
                    raise Fail("spawn refused at the subtree's live-children cap with nothing of ours "
                               "running; launch grants max_children, or stop what holds the slots")
                queue.appendleft(key)
                break
            if cid:
                pending[cid] = children[cid]
        collected = False
        for cid, ch in list(pending.items()):
            if (got := settled(rk, cid, ch, timeout)) is not None:
                collect(cid, *got)
                del pending[cid]
                collected = True
        if pending and not collected:
            time.sleep(3)
    check_stop()


def verify_run(rk, args, rdir, run, state) -> dict:
    prd = pr_review.read_json(rdir / "project" / "pr.json", "pr config")
    if not isinstance(prd, dict):
        raise Fail("pr.json: expected a configuration object")
    cfg, manifest = pr_review.full_verify_snapshot(rdir, state, prd, run.get("mode"))
    if cfg is not None:
        if getattr(args, "model", None):
            raise Fail("--model is not supported for claim verification; configure verifier presets instead")
        _, _, pool = pr_gather.full_claim_panel(prd)
        if getattr(args, "review", None) and not re.fullmatch(r"[0-9]+", str(args.review)):
            raise Fail("--review must name a numbered review attempt")
        radir = review_attempt(rdir, getattr(args, "review", None))
        frozen_root(rdir, run, "tree")
        pr_gather.frozen_claim_base(rdir, run, cfg, manifest)
        names = [MERGER, *pool]
        live = pr_gather.seat_presets(rk, prd, claim_verify=True, selected=names)
        pr_gather.match_frozen_seats(live, manifest["seats"])
        seats = {**manifest["seats"], **with_claim_context_windows(rk, live)}
        vdir, summary = run_claim_attempt(
            rk, rdir, run, radir, tier="full", cfg=cfg, seats=seats, delivery_of={},
            parallel=args.parallel, timeout=getattr(args, "timeout", 1800),
            check_stop=getattr(args, "check_stop", None) or (lambda: None), packet_manifest=manifest)
        state.update(status="done", verify=summary)
        state.pop("verify_in_progress", None)
        save_state(rdir, state)
        print(f"verify-pr {vdir.name}: {summary['claims']} canonical claims; inspect {vdir}/verdicts.jsonl")
        return {"stage": "verify-pr", "run": run["run_id"], **summary}
    panel = [str(s) for s in pr_review.as_list(prd, "panel")]
    if not isinstance(prd.get("verifiers"), dict):
        raise Fail(f"{rdir / 'project' / 'pr.json'}: verifiers must map each panel seat to a verifier seat")
    verifiers = {str(k): str(v) for k, v in prd["verifiers"].items()}
    fan = fanout(prd, str(rdir / "project" / "pr.json"))
    families = verifier_families(rk, panel, verifiers)
    finder = str(prd.get("finder") or "")
    # The finder's own family keeps it out of the seats that may check what it
    # raised, so it is read (and validated) up front with the rest of the config.
    finder_family = preset_family(rk, finder) if finder else ""

    radir = review_attempt(rdir, getattr(args, "review", None))
    candidate_notes = []
    candidates = [normalize(f, candidate_notes)
                  for f in read_jsonl(radir / "candidates.jsonl", "candidates")]
    record_line_notes(rdir, candidate_notes)
    cl_file = radir / "checklist.jsonl"
    # Required: review always writes it, and treating a missing pool file as "the
    # panel claimed nothing" would silently skip every claim job.
    checklist = read_jsonl(cl_file, "checklist")
    lens_docs = pr_review.as_list(pr_review.read_json(rdir / "packet" / "lenses.json", "lens packet"), "lenses")
    lenses = {str(l["name"]): l for l in lens_docs if isinstance(l, dict) and l.get("name")}
    packet = [l.strip() for l in _read(rdir / "packet" / "files.txt").splitlines() if l.strip()]
    if not packet:
        raise Fail(f"{rdir / 'packet' / 'files.txt'}: no packet files")
    tree = run_cwd(run)
    timeout = getattr(args, "timeout", 1800)

    adir = next_attempt(rdir / "verify")
    friction_attempt(adir.name)
    st = {"source": str((radir / "candidates.jsonl").relative_to(rdir)), "review": radir.name,
          "model": getattr(args, "model", None), "families": families, "finder_family": finder_family,
          "claims": [], "clusters": [], "jobs": {}, "children": {}}

    def save():
        (adir / "state.json").write_text(json.dumps(st, indent=2, sort_keys=True) + "\n")

    # The claim jobs first: a refuted claim becomes a finding, and findings are
    # clustered and verified in this same attempt, so the pool being clustered is
    # not known until the claims have answered.
    claimed = prepare_checklist(rdir, checklist, candidates, fan["verify_claims"])

    claim_keys = []
    for i, c in enumerate(claimed):
        keys = []
        for seat in assign_verifiers({"key": f"claim:{c['lens']}",
                                      "raised_by": [c["raised_by"]] if c["raised_by"] else []},
                                     panel, verifiers, families):
            key = job_key("claim", i, c["lens"], seat)
            st["jobs"][key] = {"kind": "claim", "seat": seat, "lens": c["lens"], "reason": c["reason"],
                               "raised_by": c["raised_by"], "done": False}
            keys.append(key)
        claim_keys.append(keys)
        st["claims"].append({"index": i, "lens": c["lens"], "raised_by": c["raised_by"], "jobs": keys})

    def spawn_job(key):
        job = st["jobs"][key]
        jdir = adir / key
        jdir.mkdir(exist_ok=True)
        if job["kind"] == "claim":
            lens = lenses.get(job["lens"]) or {}
            task = with_tools(rdir, claim_task(job["lens"], lens.get("prompt", ""), job["reason"]))
        else:
            task = with_tools(rdir, verify_task(rdir, job["member"], lenses))
        (jdir / "task.md").write_text(task)
        (jdir / "prefill.txt").write_text("\n".join(packet) + "\n")
        try:
            # The packet's paths are run-relative (packet/..., tree/...), so the
            # seats run in the run directory, not in the frozen tree.
            cid, sid, delivery = rk.spawn_seat(
                child_name(run["run_id"], adir.name, key), preset=job["seat"], cwd=rdir,
                packet_files=packet, instruction=task, model=st.get("model"),
                labels={**model_labels(st.get("model")), "review/run": run["run_id"],
                        "review/stage": "verify-pr", "review/attempt": adir.name, "review/job": key,
                        "review/cluster": job.get("cluster") or f"claim:{job.get('lens') or ''}"})
        except AtCap:
            return AT_CAP
        except Fail as e:
            (jdir / "spawn-error.txt").write_text(f"{e}\n")
            job["done"], job["error"] = True, "spawn"
            append_friction(rdir, {"seat": job["seat"], "kind": "spawn-error", "note": f"{key}: {e}"})
            save()
            print(f"  {key}: SPAWN FAILED {e}")
            return None
        st["children"][cid] = {"job": key, "conversation_id": sid, "spawned_at": time.time(),
                               "delivery": delivery, "collected": False}
        save()
        return cid

    def collect(cid, info, conv):
        ch = st["children"][cid]
        job = st["jobs"][ch["job"]]
        jdir = adir / ch["job"]
        m = child_metrics(info, conv, set(packet))
        m["wall_s"] = round(time.time() - ch["spawned_at"], 1)
        m["delivery"] = ch.get("delivery")
        (jdir / "child.json").write_text(json.dumps(m, indent=2, sort_keys=True) + "\n")
        answer = answer_with_json(conv) if conv else None
        (jdir / "raw.md").write_text(answer or "")
        rk.stop(cid)
        ch["collected"], job["done"] = True, True
        try:
            if answer is None:
                raise ValueError(f"no final answer (status {info.get('status')})")
            v = last_json_block(answer)
            if not isinstance(v, dict):
                # ValueError, not TypeError: the handler below catches it as a parse
                # error, which is the intent (a TypeError would escape it).
                raise ValueError("verdict is not an object")  # noqa: TRY004
        except (ValueError, json.JSONDecodeError) as e:
            # A vote that never arrived is not a vote: the issue it belongs to
            # comes out incomplete, which is why it is never silently dropped.
            job["error"] = "parse"
            (jdir / "parse-error.txt").write_text(f"{e}\n")
            append_friction(rdir, {"seat": job["seat"], "kind": "parse-error", "note": f"{ch['job']}: {e}"})
            return
        job["vote"] = v
        (jdir / "verdict.json").write_text(json.dumps(v, indent=2, sort_keys=True) + "\n")
        for note in pr_review.as_list(v, "process_notes"):
            append_friction(rdir, {"seat": job["seat"], "kind": "self", "note": str(note)})

    def run_jobs(order):
        def collect_job(cid, *got):
            collect(cid, *got)
            save()
            j = st["jobs"][st["children"][cid]["job"]]
            print(f"  {st['children'][cid]['job']}: "
                  f"{json.dumps(j.get('vote'), sort_keys=True)[:120] if j.get('vote') else j.get('error')}")

        run_verify_jobs(rk, order, spawn_job, collect_job, st["children"], args.parallel, timeout, lambda: None)

    run_jobs([k for keys in claim_keys for k in keys])

    claim_rows, refuted_findings = checklist_results(
        rdir, tree, claimed, [[st["jobs"][k] for k in keys] for keys in claim_keys])

    clusters = cluster(candidates + refuted_findings)
    units_by_key, jobs_order, index = {}, [], 0
    for cl in clusters:
        units, shortfalls = member_units(cl), []
        for unit in units:
            # Each issue gets its own assignment and its own votes: the bucket
            # only groups the row and picks the seats.
            unit["seats"] = assign_verifiers({"key": cl["key"], "raised_by": unit["raised_by"]},
                                             panel, verifiers, families, exclude_family=finder_family,
                                             shortfalls=shortfalls)
            if len(unit["seats"]) < 2:
                # Fewer than the two fresh children the cross-check wants, and always
                # named: none because every verifier seat raised this issue itself
                # (three seats can refute one lens three ways), or one because that is
                # all the panel and the fallback list left. The issue is emitted
                # either way rather than failing the run: the row is shown, and a dead
                # stage would lose every other verdict.
                if unit["seats"]:
                    why = f"only {unit['seats'][0]} checks it, so one child's vote settles it"
                else:
                    why = ("every verifier seat raised this issue; no fresh child could check it, so it "
                           "stays incomplete")
                append_friction(rdir, {"seat": "", "kind": "verifier-shortfall",
                                       "note": f"{cl['key']} {unit['id']}: {len(unit['seats'])} verifier "
                                               f"seat(s), fewer than two; {why}"})
            unit["jobs"] = []
            for seat in unit["seats"]:
                key = job_key("verify", index, unit["id"], seat)
                index += 1
                st["jobs"][key] = {"kind": "verify", "seat": seat, "cluster": cl["key"], "done": False,
                                   "member": unit["member"]}
                unit["jobs"].append(key)
                jobs_order.append(key)
        units_by_key[cl["key"]] = units
        for msg in shortfalls:
            append_friction(rdir, {"seat": "", "kind": "verifier-shortfall", "note": msg})
        st["clusters"].append({"key": cl["key"], "raised_by": cl["raised_by"],
                               "seats": sorted({s for u in units for s in u["seats"]}),
                               "members": [{"id": u["id"], "raised_by": u["raised_by"], "seats": u["seats"],
                                            "jobs": u["jobs"]} for u in units]})
    run_jobs(jobs_order)

    verdict_rows = []
    for cl in clusters:
        members, all_votes = [], []
        for unit in units_by_key[cl["key"]]:
            votes = []
            for key in unit["jobs"]:
                job = st["jobs"][key]
                v = job.get("vote") or {}
                r = v.get("refuted")
                if v and not isinstance(r, bool):
                    append_friction(rdir, {"seat": job["seat"], "kind": "instruction-breach",
                                           "note": f"{cl['key']} {unit['id']}: vote from {job['seat']} has "
                                                   f"refuted={r!r}, not true/false; the issue stays incomplete"})
                votes.append({"id": unit["id"], "seat": job["seat"],
                              "refuted": r if isinstance(r, bool) else None,
                              "reasoning": str(v.get("reasoning") or ""),
                              "severity_adjustment": v.get("severity_adjustment") or None})
            m = unit["member"]
            members.append({"id": unit["id"], "verdict": verdict(votes), "seats": unit["seats"],
                            "title": str(m.get("title") or ""), "file": str(m.get("file") or ""),
                            "line": m.get("line"), "claim": str(m.get("claim") or ""),
                            "raised_by": unit["raised_by"], "source": str(m.get("source") or "")})
            if members[-1]["verdict"] == "contested":
                losing = minority_side(votes)
                counts = vote_tally(votes)
                against = sum(n for r, n in counts.items() if r not in losing)
                for vote in votes:
                    if vote["refuted"] in losing:
                        append_friction(rdir, {"seat": vote["seat"], "kind": "contested-loss",
                                               "note": f"{cl['key']} {unit['id']}: voted "
                                                       f"refuted={vote['refuted']} against {against} vote(s)"})
            all_votes += votes
        rep = cl["representative"]
        verdict_rows.append({"key": cl["key"], "title": str(rep.get("title") or ""),
                             "file": str(rep.get("file") or ""), "line": rep.get("line"),
                             "claim": str(rep.get("claim") or ""),
                             "verdict": cluster_verdict([m["verdict"] for m in members]),
                             "votes": all_votes, "members": members,
                             "raised_by": cl["raised_by"], "source": cl["source"]})

    with (adir / "verdicts.jsonl").open("w") as fh:
        for row in verdict_rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    with (adir / "claims.jsonl").open("w") as fh:
        for row in claim_rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")

    # Issues are counted by their own verdict, as the report counts them: a
    # bucket is one row but holds several issues, so one refuted neighbour makes
    # a bucket of confirmed issues "contested". The buckets' own verdicts ride
    # along under "buckets" for anyone reading the clustering.
    counts = {k: 0 for k in ("confirmed", "contested", "refuted", "incomplete")}
    buckets = dict(counts)
    for row in verdict_rows:
        buckets[row["verdict"]] += 1
        for m in row["members"]:
            counts[m["verdict"]] += 1
    n_members = sum(len(u) for u in units_by_key.values())
    state["status"] = "done"
    state.pop("verify_in_progress", None)  # the claim is released with the finish
    state["verify"] = {"attempt": adir.name, "review": radir.name, "claims": len(claim_rows),
                       "clusters": len(verdict_rows), "members": n_members, **counts, "buckets": buckets}
    save_state(rdir, state)

    print(f"verify-pr {adir.name}: {len(verdict_rows)} buckets, {n_members} issues from {len(candidates)} "
          f"candidates + {len(refuted_findings)} claim findings; "
          + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())) + " (issues; buckets: "
          + ", ".join(f"{k} {v}" for k, v in sorted(buckets.items())) + ")")
    print(f"inspect: {adir}/verdicts.jsonl")
    return {"stage": "verify-pr", "run": run["run_id"], "attempt": adir.name,
            "clusters": len(verdict_rows), "members": n_members, "claims": len(claim_rows),
            "claim_findings": len(refuted_findings), "children": len(st["children"]), **counts,
            "buckets": buckets}


MERGER = pr_gather.MERGE_SEAT
LITE_VERIFIERS = (pr_gather.LITE_CLAUDE_SEAT, pr_gather.LITE_GPT_SEAT)
_CLAIM_JSON_FENCE = re.compile(r"```json(?=\s*\n)", re.IGNORECASE)
_AVAILABILITY = re.compile(
    r"\b(?:quota|rate[ -]limit(?:ed)?|429|529|overload(?:ed)?|provider (?:failure|error|unavailable)|"
    r"budget (?:cap|exhausted)|(?:model|provider) (?:is )?not available)\b", re.IGNORECASE)
_READ_ONLY = (
    "Use only read and search. Never execute repository code, tests, builds, or reproductions. "
    "Read only the run's frozen evidence in tree/ and, when enabled, base_tree/. "
    "Resolve paths inside those roots; do not follow escaping symlinks or inspect other revisions. "
    "Codescan may locate symbols, but quotations and findings must come from the frozen trees. "
    "Do not request or inspect other review or verification attempts or calibration answers."
)


def optional_object(path):
    if not path.exists():
        return {}
    doc = pr_review.read_json(path, "verification metadata")
    return doc if isinstance(doc, dict) else {}


def claim_context_windows(rk):
    catalog = getattr(rk.c, "list_models", None)
    windows = {}
    for row in (catalog() or []) if callable(catalog) else []:
        get = row.get if isinstance(row, dict) else lambda k, row=row: getattr(row, k, None)
        windows[get("id")] = get("context_window")
    return windows


def with_claim_context_windows(rk, specs):
    windows = claim_context_windows(rk)
    return {name: {**spec, "context_window": spec.get("context_window") or windows.get(spec["model"])}
            for name, spec in specs.items()}


def check_claim_routes(seats, names):
    for name in names:
        spec = seats.get(name) or {}
        model = spec.get("model")
        pr_gather.validate_claim_route(name, spec.get("kind"), model)
        if spec.get("provider") not in (None, "", model.split("/", 1)[0]):
            raise Fail(f"preset {name}: provider does not match direct model {model!r}")


def frozen_root(rdir, run, name):
    path = rdir / name
    pinned = run.get(name)
    if pinned:
        pinned = Path(pinned)
        if not pinned.is_absolute():
            pinned = rdir / pinned
    if not path.is_dir() or path.is_symlink() or (pinned and pinned.resolve() != path.resolve()):
        raise Fail(f"verification requires a frozen {name}/ in the run directory")
    return path


def safe_read_path(root, path):
    if not isinstance(path, str) or not path or any(c in path for c in ":\\\n\r\x00"):
        return None
    rel = Path(path)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        return None
    candidate = root / rel
    try:
        return candidate if candidate.resolve().is_relative_to(root.resolve()) else None
    except (OSError, RuntimeError):
        return None


def check_precondition_quotes(tree, vote):
    """Check literal head excerpts without executing or interpreting source code."""
    for condition in vote["preconditions"]:
        file = condition["file"]
        if condition["source"] == "documented-action" and file in ("packet/intent.md", "packet/threads.md"):
            path = safe_read_path(tree.parent, file)
        else:
            path = safe_read_path(tree, file)
        line = condition["line"] - 1
        quote = condition["quote"].strip().splitlines()
        try:
            if path is None or not path.is_file():
                raise ValueError("not a file inside the frozen head or a permitted packet document")
            with path.open(encoding="utf-8") as fh:
                excerpt = list(itertools.islice(fh, line, line + len(quote)))
            quoted = "\n".join(part.strip() for part in quote)
            actual = "\n".join(part.strip() for part in excerpt)
            if len(excerpt) != len(quote) or quoted not in actual:
                raise ValueError("quoted text does not match head at that line")
        except (OSError, ValueError) as exc:
            raise ValueError(f"precondition {condition['file']}:{line + 1}: {exc}") from exc


def claim_location_check(tree, row):
    path = safe_read_path(tree, row.get("file"))
    if path is None:
        return {"unsafe_path": True}
    if not path.is_file():
        return {"file_missing": True}
    n = path.read_text(errors="replace").count("\n") + 1
    return {"line_out_of_range": not 1 <= row["line"] <= n}


def checklist_read_list(rdir, tier, mode, *, compare_base):
    if tier == "full":
        entries = _read(rdir / "packet" / "files.txt").splitlines()
        if not any(e.strip() for e in entries):
            raise Fail("packet/files.txt: no packet files")
    else:
        entries = ["packet/intent.md"] + (["packet/diff.patch"] if mode in ("pr", "delta") else [])
    out = []
    for entry in filter(None, map(str.strip, entries)):
        spec = prefill_read(entry)
        if any(c in spec["path"] for c in pr_review.FUNDI_GLOB):
            continue
        path = Path(spec["path"])
        if len(path.parts) < 2 or path.parts[0] not in ("packet", "tree", "base_tree"):
            continue
        if path.parts[0] == "base_tree" and not compare_base:
            continue
        if path.parts[0] == "packet" and (len(path.parts) != 2 or path.name not in (
                "intent.md", "diff.patch", "lenses.json", "threads.md", "context.json", "scope.md", "prior.json")):
            continue
        root = rdir / path.parts[0]
        checked = safe_read_path(root, str(Path(*path.parts[1:])))
        if root.is_symlink() or checked is None or checked.is_symlink() or not checked.is_file():
            continue
        if "start" in spec and not 0 < spec["start"] <= spec["end"]:
            continue
        out.append(entry)
    return out


def claim_render(name, **fields):
    """Substitute only placeholders in the template, never in an inserted value."""
    return re.sub(r"\{([a-z_]+)\}", lambda m: fields.get(m[1], m[0]), (PROMPTS / name).read_text())


def prompt_json(doc):
    return json.dumps(doc, ensure_ascii=True, indent=1).replace("`", r"\u0060")


def raising_seats(row):
    raw = row.get("raised_by")
    names = [raw] if isinstance(raw, str) else (raw if isinstance(raw, list) else [])
    return [name for name in names if isinstance(name, str) and name.strip()]


def review_provenance(radir, manifest):
    """Index actual children first, including per-occurrence matches for a shared seat."""
    recorded = optional_object(radir / "children.json")
    historical = manifest.get("seats") or {}
    by_finding, by_seat = defaultdict(set), defaultdict(set)
    for key in sorted(set(recorded) | {p.parent.name for p in radir.glob("*/child.json")}):
        if key in ("", ".", "..") or Path(key).name != key or (radir / key).is_symlink():
            continue
        meta = optional_object(radir / key / "child.json")
        cell = (manifest.get("cells") or {}).get(key) or {}
        child = recorded.get(key) or {}
        seat = meta.get("preset") or child.get("seat") or cell.get("seat")
        if not isinstance(seat, str) or not seat:
            continue
        old = historical.get(seat) or {}
        kind = meta.get("kind") or {"prefill": "fundi", "read-list": "claude"}.get(child.get("delivery"))
        actual = meta.get("model") or child.get("model")
        requests = tuple(m for m in (meta.get("requested_model"), child.get("requested_model")) if m)
        requested = requests[0] if requests else None
        family = provenance_family(kind or old.get("kind"), actual or requested or old.get("model"))
        requested_family = provenance_family(kind, requested) if requested else None
        if ((len(requests) > 1 and requests[0] != requests[1]) or
                (actual and requested_family not in (None, "unknown", family))
                or (kind == "claude" and family == "openai")):
            family = "unknown"
        by_seat[seat].add(family)
        result = optional_object(radir / key / "result.json")
        for finding in pr_review.as_list(result, "findings"):
            if isinstance(finding, dict):
                by_finding[seat, normalize(finding)["id"]].add(family)

    def families(row, seat):
        matches = by_finding.get((seat, normalize(row)["id"])) or by_seat.get(seat)
        if matches:
            return matches
        old = historical.get(seat) or {}
        return {provenance_family(old.get("kind"), old.get("model"))}

    return families


def provenance_family(kind, model):
    family = pr_claims.model_family(None, model)
    if family != "unknown":
        return family
    return pr_claims.model_family(kind, model) if not model or str(model).startswith("claude-") else "unknown"


def write_attempt_json(path, doc):
    path.write_text(json.dumps(doc, indent=1, sort_keys=True) + "\n")


class ClaimJobs:
    """Persist job intent, attempts and results; own each child as soon as it spawns."""

    def __init__(self, rk, rdir, vdir, run, state, parallel, timeout, check_stop):
        self.rk, self.rdir, self.vdir, self.run, self.state = rk, rdir, vdir, run, state
        self.parallel, self.timeout, self.check_stop = parallel, timeout, check_stop
        self.jobs, self.children = state["jobs"], state["children"]
        self.live, self.inputs = {}, {}

    def save(self):
        save_state(self.vdir, self.state)

    def friction(self, kind, note, seat=""):
        append_friction(self.rdir, {"seat": seat or "", "kind": kind, "note": note})

    def add(self, key, kind, seat, task, packet=(), **fields):
        self.jobs[key] = {"kind": kind, "seat": seat, "status": "queued", **fields}
        self.inputs[key] = (task, packet)
        jdir = self.vdir / key
        jdir.mkdir()
        (jdir / "task.md").write_text(task)
        (jdir / "prefill.txt").write_text("".join(p + "\n" for p in packet))
        (jdir / "raw.md").touch()
        return key

    def fail(self, key, status, error):
        job = self.jobs[key]
        job.update(status=status, error=error)
        (self.vdir / key / "error.txt").write_text(error + "\n")
        self.friction(status, f"{key}: {error}", job["seat"])

    def spawn(self, key):
        job = self.jobs[key]
        task, packet = self.inputs[key]

        try:
            cid, _, delivery = self.rk.spawn_seat(
                child_name(self.run["run_id"], self.vdir.name, key), preset=job["seat"], cwd=self.rdir,
                packet_files=list(packet), instruction=task, labels={"review/run": self.run["run_id"],
                    "review/stage": "verify-pr", "review/attempt": self.vdir.name, "review/job": key},
                lookup_session=False)
        except AtCap:
            return AT_CAP
        except Fail as exc:
            reason = str(getattr(exc.__cause__, "reason", "") or "").replace("_", " ")
            status = "unavailable" if _AVAILABILITY.search(f"{exc} {reason}") else "spawn-error"
            self.fail(key, status, str(exc))
            self.save()
            if status == "spawn-error" and job["kind"] != "merge":
                raise
            return None
        self.live[cid] = key
        self.children[cid] = {"job": key, "conversation_id": None, "spawned_at": time.time(),
                              "delivery": delivery, "collected": False}
        job.update(status="running", child_id=cid)
        self.save()
        return cid

    def stop_child(self, cid):
        try:
            self.rk.stop(cid, report=True)
        except BaseException as exc:
            self.children[cid].update(ownership_uncertain=True, stop_error=str(exc))
            raise
        finally:
            del self.live[cid]

    def collect(self, cid, info, conv):
        key = self.live[cid]
        job, ch, jdir = self.jobs[key], self.children[cid], self.vdir / key
        ch["conversation_id"] = info.get("session_id")
        metrics = child_metrics(info, conv, set(self.inputs[key][1]))
        actual = info.get("model")
        spec = self.state["seats"][job["seat"]]
        kind = info.get("kind") or spec.get("kind")
        family = provenance_family(kind, actual or spec.get("model"))
        job["family"] = "unknown" if kind == "claude" and family == "openai" else family
        if "source_families" in job:
            sources = set(job["source_families"])
            job["same_family"] = job["family"] != "unknown" and job["family"] in sources
            job["unknown_provenance"] = not sources or "unknown" in sources or job["family"] == "unknown"
        metrics.update(kind=info.get("kind") or spec.get("kind"), preset=job["seat"],
                       delivery=ch["delivery"], wall_s=round(time.time() - ch["spawned_at"], 1))
        write_attempt_json(jdir / "child.json", metrics)
        latest = final_answer(conv) or ""
        answer = latest if _CLAIM_JSON_FENCE.search(latest) else (answer_with_json(conv) or "")
        (jdir / "raw.md").write_text(answer)
        status = info.get("status")
        exit_code = info.get("exit_code")
        timed_out = (self.timeout is not None and clock_expired(ch, self.timeout) and
                     status != "exited" and (status != "idle" or not answer))
        diagnostics = " ".join(str(obj.get(k) or "") for obj in (info, conv or {})
                               for k in ("error", "reason", "exit_reason", "failure", "message", "display_msg"))
        fence = _CLAIM_JSON_FENCE.search(answer)
        if status == "exited" and not fence:
            get = getattr(self.rk.c, "get", None)
            if callable(get):
                # The SDK summary may have terminal diagnostics absent from child_info.
                with suppress(Exception):
                    child = get(cid)
                    diagnostics += " " + str(getattr(child, "display_msg", "") or "")
                    if exit_code is None:
                        exit_code = getattr(child, "exit_code", None)
            diagnostics = diagnostics.strip()
        unavailable = status == "exited" and not answer.strip() and _AVAILABILITY.search(diagnostics)
        child_error = status == "exited" and exit_code and not fence and not unavailable
        if child_error:
            error = f"{key}: child exited {exit_code} without an answer: {diagnostics}"
            self.fail(key, "child-error", error)
            if job["kind"] != "merge":
                self.save()
                raise Fail(error)
        self.stop_child(cid)
        ch["collected"] = True
        if child_error:
            self.save()
            return
        if unavailable:
            self.fail(key, "unavailable", diagnostics)
        elif timed_out:
            self.fail(key, "timeout", "child exceeded the verification timeout without settling")
        else:
            try:
                if not answer:
                    raise ValueError(f"no final answer (status {status})")
                result = last_json_block(_CLAIM_JSON_FENCE.sub("```json", answer))
                if not isinstance(result, dict):
                    raise ValueError("answer is not an object")
                write_attempt_json(jdir / "response.json", result)
                if job["kind"] == "vote":
                    pr_claims.validate_vote(job["claim"], result, compare_base=self.state["config"]["compare_base"])
                    check_precondition_quotes(self.rdir / "tree", result)
            except ValueError as exc:
                self.fail(key, "invalid-answer", str(exc))
            else:
                job.update(status="answered", vote=result)
                for note in pr_review.as_list(result, "process_notes"):
                    self.friction("self", str(note), job["seat"])
        self.save()

    def run_batch(self, order):
        self.save()
        run_verify_jobs(self.rk, order, self.spawn, self.collect, self.children,
                        self.parallel, self.timeout, self.check_stop)

    def abort(self, cause):
        self.state.update(status="failed", error=f"{type(cause).__name__}: {cause}")
        for cid in list(self.live):
            with suppress(BaseException):
                self.stop_child(cid)
        for key, job in self.jobs.items():
            if job["status"] in ("queued", "running"):
                job.update(status="aborted", error=str(cause))
            if job["status"] == "aborted":
                with suppress(Exception):
                    (self.vdir / key / "error.txt").write_text(str(cause) + "\n")
        with suppress(Exception):
            self.friction("verify-failed", self.state["error"])
        with suppress(Exception):
            self.save()


def evidence_text(value):
    """Render structured evidence losslessly, leaving strings intact."""
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def anonymous_projection(rdir, tree, base):
    # Allowlist row-level fields to omit structured review provenance. Within
    # evidence, keys like source and model can be substantive, so preserve them.
    # Evidence may still identify its author, even inside a structured value.
    def location(value):
        if not value:
            return ""
        if safe_read_path(tree, value) is None or (base and safe_read_path(base, value) is None):
            append_friction(rdir, {"kind": "unsafe-path", "note": f"omitted prompt location {value!r}"})
            return ""
        return value

    def project(occurrence):
        row = occurrence["candidate"]
        return {"row_id": occurrence["row_id"], "file": location(row.get("file")),
                "line": max(0, pr_review.int_line(row)), **{k: evidence_text(row.get(k)) for k in
                ("title", "category", "claim", "evidence", "repro", "lens", "concern")}}

    return project, location


def claim_prompt_tools(rdir, task):
    # Append outside the interpolated data. The generic helper searches for an
    # answer marker that may occur inside untrusted claim text.
    tools = run_text(rdir, "tools.md")
    return task + ("\n\nTOOLS AVAILABLE FOR THIS PROJECT:\n" + tools if tools else "")


def merge_prompt_fits(task, window):
    # For these byte-based tokenizers, use one token per UTF-8 byte as a
    # worst-case bound, not an average ratio. The full #869-shaped prompt fits
    # Terra without relying on compression. Leave 20% for runtime overhead and
    # responses. A missing window cannot establish a known overflow.
    return type(window) is not int or window <= 0 or 5 * len(task.encode("utf-8")) <= 4 * window


def merge_attempt(driver, rows, projected, *, base, lenses):
    canonical, notes = [], []
    if rows:
        task = claim_render("task-pr-claim-merge.md", buckets=prompt_json(pr_claims.file_buckets(projected)))
        task = claim_prompt_tools(driver.rdir, task + "\n\n" + _READ_ONLY)
        spec = driver.state["seats"][MERGER]
        window = spec.get("context_window") or spec.get("window")
        if not merge_prompt_fits(task, window):
            raise Fail(f"merge prompt exceeds the safe input budget for the {window}-token context window")
        # Singleton summaries also become prompt data; work on a separate copy
        # with the evidence text from the anonymous projection.
        merge_rows = [dict(row, candidate={**row["candidate"], **{k: member[k] for k in
                       ("title", "claim", "evidence")}}) for row, member in zip(rows, projected, strict=True)]
        for key in ("merge", "merge-try-02"):
            driver.run_batch([driver.add(key, "merge", MERGER, task)])
            job = driver.jobs[key]
            doc = job.get("vote")
            if isinstance(doc, dict) and isinstance(doc.get("claims"), list):
                canonical, notes = pr_claims.merge_claims(merge_rows, doc, lenses=lenses)
                if any(not claim["fallback"] for claim in canonical):
                    break
                reason = "no valid groups"
            else:
                reason = job.get("error") or "response must contain a claims list"
            driver.friction("merge-failed", f"{key}: {reason}", MERGER)
        else:
            raise Fail(f"merge did not produce a usable object after 2 attempts: {reason}")
    by_id = {r["row_id"]: r for r in rows}
    if Counter(m for c in canonical for m in c["members"]) != Counter(r["row_id"] for r in rows):
        raise Fail("merge failed to partition all evidence occurrences exactly once")
    for claim in canonical:
        rep = by_id[claim["representative"]]["candidate"]
        line = max(0, pr_review.int_line(rep))
        file = rep.get("file") if isinstance(rep.get("file"), str) else ""
        if file and (safe_read_path(driver.rdir / "tree", file) is None or
                     (base and safe_read_path(base, file) is None)):
            file, line = "", 0
        if (claim["file"], claim["line"]) != (file, line):
            driver.friction("merge-location", f"{claim['id']}: using its representative's checked location", MERGER)
            claim.update(file=file, line=line)
    for note in notes:
        driver.friction("merge-fallback", note, MERGER)
    write_attempt_json(driver.vdir / "merge.json",
                       {"format": pr_claims.FORMAT, "rows": rows, "claims": canonical, "notes": notes})
    return canonical


def canonical_task(rdir, claim, members, lenses, base, location):
    evidence = {k: claim[k] for k in ("id", "title", "mechanism", "consequence", "line", "members", "representative")}
    evidence.update(file=location(claim["file"]), member_evidence=members)
    checks = sorted({str(row.get(k) or "") for row in members for k in ("lens", "concern")})
    quality = "\n".join(f"{name}: {lenses[name].get('prompt') or ''}" for name in checks if name in lenses)
    rules = ("Base comparison enabled after head reachability is established. Trace changed callers even if the "
             "claimed file is unchanged. For new, moved or deleted code, find the deciding path in each tree."
             if base else "Base comparison disabled. Do not inspect base_tree/. Use unknown attribution for a real verdict.")
    return claim_prompt_tools(rdir, claim_render("task-pr-claim-verifier.md", claim=prompt_json(evidence),
                                        base_rules=rules, severity_rubric=run_text(rdir, "severity.md"),
                                        quality_rules=quality or "No matched lens rules.") + "\n\n" + _READ_ONLY)


def check_lens_claims(driver, claimed, tree, packet, lenses, pool, panel, mapping, provenance):
    jobs, refuting = [], {}
    tier = driver.state["tier"]
    families = dict(pool)
    for i, c in enumerate(claimed, 1):
        seat = c["raised_by"]
        source_families = provenance(c, seat)
        if tier == "full":
            assigned = assign_verifiers({"key": f"claim:{c['lens']}", "raised_by": [seat] if seat else []},
                                        panel, mapping, {p: families[mapping[p]] for p in panel})
        else:
            others = [(s, f) for s, f in pool if f != "unknown" and f not in source_families]
            choice = pr_claims.choose_verifier(others, {seat: next(iter(source_families))}, set(),
                                                cross_family=True) if "unknown" not in source_families else None
            assigned = [choice[0]] if choice else []
        if not assigned:
            driver.friction("verifier-shortfall", f"checklist {i}: no eligible verifier", seat)
        task = claim_render("task-pr-verify-claim.md", lens=c["lens"],
                            lens_prompt=lenses.get(c["lens"], {}).get("prompt") or "(none given)",
                            reason=c["reason"] or "(none given)")
        task = claim_prompt_tools(driver.rdir, task + "\n\n" + _READ_ONLY)
        jobs.append([driver.add(f"checklist-{i:04d}-slot-{n:02d}-try-01", "checklist", s, task, packet,
                                checklist=i, slot=n, source_families=sorted(source_families))
                     for n, s in enumerate(assigned, 1)])
    driver.run_batch([key for keys in jobs for key in keys])
    outcome, findings = checklist_results(driver.rdir, tree, claimed,
                                          [[driver.jobs[k] for k in keys] for keys in jobs], preserve_raw=True)
    for keys, row in zip(jobs, outcome):
        refuting.update((id(found), driver.jobs[k]["family"]) for found, k in zip(
            row["findings"], [k for k in keys if (driver.jobs[k].get("vote") or {}).get("holds") is False]))
    return outcome, findings, refuting


def family_assignment_weaker(desired, actual, sources, opposite, cross_family):
    return desired != "unknown" and (
        actual == "unknown" or (cross_family and desired not in sources and actual in sources) or
        (opposite not in (None, "unknown") and desired != opposite and actual == opposite))


class ClaimBallot:
    """Reserve baseline slots by ordinal and never borrow another slot's answer."""

    def __init__(self, driver, claim, task, pool, raisers, source_families):
        self.driver, self.claim, self.task = driver, claim, task
        self.pool, self.raisers, self.source_families = pool, raisers, source_families
        self.cfg = driver.state["config"]
        self.slots, self.used = [], set()

    def peer_families(self, ordinal):
        # Queued and in-flight baseline peers reserve their planned family.
        # Use actual provenance once a peer votes, and ignore failed attempts.
        for peer in self.slots[:self.cfg["per_claim"]]:
            if peer["slot"] == ordinal:
                continue
            job = self.last_job(peer) or {}
            if job.get("status") in ("queued", "running"):
                yield job["planned_family"]
            elif job.get("vote"):
                yield job.get("family", "unknown")

    def choose(self, ordinal, prefer=None):
        # Use every actual known source family, even when one preset's
        # different children used different routes.
        diversifiers = {**self.raisers, **{f"\0{f}": f for f in self.source_families}}
        return pr_claims.choose_verifier(
            self.pool, diversifiers, self.used, cross_family=self.cfg["cross_family"],
            opposite_of=self.opposite_for(ordinal), peer_families=self.peer_families(ordinal),
            prefer_family=prefer)

    def opposite_for(self, ordinal):
        if ordinal <= self.cfg["per_claim"]:
            return None
        first = self.last_job(self.slots[0]) or {}
        return first.get("family") if first.get("vote") else None

    def add_slots(self, count):
        keys = []
        while len(self.slots) < count:
            ordinal = len(self.slots) + 1
            opposite = self.opposite_for(ordinal)
            choice = self.choose(ordinal)
            slot = {"slot": ordinal, "jobs": [], "opposite_of": opposite,
                    "desired_family": choice[1] if choice else "unknown"}
            self.slots.append(slot)
            if choice:
                keys.append(self.dispatch(slot, choice))
            else:
                self.driver.friction("verifier-shortfall", f"{self.claim}: no eligible unused seat for slot {ordinal}")
        return keys

    def dispatch(self, slot, choice):
        seat, family = choice
        self.used.add(seat)
        ordinal, retries = slot["slot"], slot["jobs"]
        key = self.driver.add(f"vote-{self.claim.lower()}-slot-{ordinal:02d}-try-{len(retries)+1:02d}",
                              "vote", seat, self.task, claim=self.claim, slot=ordinal,
                              planned_family=family, opposite_of=slot["opposite_of"],
                              source_families=sorted(self.source_families))
        retries.append(key)
        return key

    def last_job(self, slot):
        return self.driver.jobs[slot["jobs"][-1]] if slot["jobs"] else None

    def retries(self):
        keys = []
        for slot in self.slots:
            job = self.last_job(slot)
            if not job or job["status"] != "unavailable":
                continue
            slot["opposite_of"] = self.opposite_for(slot["slot"])
            choice = self.choose(slot["slot"], prefer=slot["desired_family"])
            if choice:
                self.driver.friction("verifier-retry", f"{self.claim} slot {slot['slot']}: "
                                     f"{job['seat']} unavailable; trying {choice[0]}", choice[0])
                keys.append(self.dispatch(slot, choice))
        return keys

    def first_vote(self):
        return (self.last_job(self.slots[0]) or {}).get("vote")

    def verdict(self):
        valid, votes = [], []
        known_sources = self.source_families - {"unknown"}
        provenance_unknown = not known_sources or "unknown" in self.source_families
        for slot in self.slots:
            slot["opposite_of"] = self.opposite_for(slot["slot"])
            job = self.last_job(slot) or {}
            raw = job.get("vote")
            valid.append(raw)
            family = job.get("family") or job.get("planned_family") or "unknown"
            overlap = bool(job.get("child_id") and family in known_sources)
            fallback = len(slot["jobs"]) > 1 and bool(job.get("child_id")) and family_assignment_weaker(
                slot["desired_family"], family, known_sources, slot["opposite_of"], self.cfg["cross_family"])
            slot.update(family_fallback=fallback, same_family=overlap, family=family, answered=bool(raw),
                        unknown_provenance=provenance_unknown or family == "unknown")
            vote = {"claim": self.claim, "slot": slot["slot"], "seat": job.get("seat"), "family": family,
                    "same_family": overlap, "verdict": None}
            if raw:
                vote.update({k: raw[k] for k in ("verdict", "severity", "trigger", "base", "refutation", "checked",
                                                   "preconditions", "attribution")})
                if "added_guard" in raw:
                    vote["added_guard"] = raw["added_guard"]
            else:
                vote["error"] = job.get("error") or "no eligible unused verifier"
            votes.append(vote)
        if self.cfg["per_claim"] >= 2 and len(self.slots) >= 2 and self.cfg["cross_family"]:
            first, second = self.slots[:2]
            slot_families = [first["family"], second["family"]]
            desired = {first["desired_family"], second["desired_family"]}
            if (len(desired) == 2 and "unknown" not in desired and len(set(slot_families)) == 1 and
                    first["answered"] and second["answered"] and any(len(s["jobs"]) > 1 for s in (first, second))):
                second.update(family_fallback=True, verifier_families=slot_families)
        verdict, severity = pr_claims.aggregate_votes(valid, len(self.slots))
        fallback = any(s["family_fallback"] for s in self.slots)
        if fallback:
            self.driver.friction("same-family", f"{self.claim}: availability weakened family separation")
        attribution = pr_claims.aggregate_attribution(valid) if verdict == "real" else "unknown"
        return dict(verdict=verdict, severity=severity, attribution=attribution, votes=votes,
                    same_family=any(v["same_family"] for v in votes), family_fallback=fallback)


def run_ballots(driver, canonical, rows, project, location, base, lenses, pool,
                delivery_of, provenance):
    by_id = {r["row_id"]: r for r in rows}
    ballots, result = [], []
    driver.state["ballots"] = {}
    for c in canonical:
        occurrences = [by_id[row_id] for row_id in c["members"]]
        members = [row["candidate"] for row in occurrences]
        sources = defaultdict(set)
        for row in occurrences:
            names = raising_seats(row["candidate"])
            if not names:
                sources[""].add("unknown")
            for seat in names:
                sources[seat].update(provenance(row, seat))
        raisers = {s: next(iter(fs)) if len(fs) == 1 else "unknown" for s, fs in sources.items() if s}
        families = set().union(*sources.values())
        task = canonical_task(driver.rdir, c, [project(m) for m in occurrences], lenses, base, location)
        ballot = ClaimBallot(driver, c["id"], task, pool, raisers, families)
        ballots.append(ballot)
        driver.state["ballots"][c["id"]] = {"sources": {s: sorted(fs) for s, fs in sources.items()},
                                              "slots": ballot.slots}
        raised = {str(m.get("severity") or "").strip().upper() for m in members}
        severity = next((s for s in pr_claims.SEVERITIES[:3] if s in raised), "none")
        result.append({"format": pr_claims.FORMAT, **{k: v for k, v in c.items() if k != "fallback"},
                       "sources": pr_claims.claim_sources(members, delivery_of), "raised_by": sorted(raisers),
                       "raised_severity": severity})
    driver.run_batch([key for b in ballots for key in b.add_slots(b.cfg["per_claim"])])
    for phase in ("baseline", "escalation"):
        if phase == "escalation":
            driver.run_batch([key for b in ballots for key in b.add_slots(pr_claims.required_votes(b.cfg, b.first_vote()))])
        while retries := [key for b in ballots for key in b.retries()]:
            driver.run_batch(retries)
    for row, ballot in zip(result, ballots):
        row.update(ballot.verdict())
    return result


@friction_stage("verify-pr")
def run_claim_attempt(rk, rdir, run, radir, *, tier, cfg, seats, delivery_of, parallel, timeout, check_stop,
                      packet_manifest=None):
    """Run a fresh claim-v2 attempt under the caller's lock."""
    if tier not in ("full", "lite") or type(parallel) is not int or parallel <= 0:
        raise Fail("claim verification requires a full or lite tier and positive parallelism")
    prd = pr_review.read_json(rdir / "project" / "pr.json", "pr config")
    if not isinstance(prd, dict):
        raise Fail("pr.json: expected a configuration object")
    mode = run.get("mode", "pr")
    tree = frozen_root(rdir, run, "tree")
    if tier == "full" and packet_manifest is None:
        raise Fail("full claim verification requires a validated packet manifest")
    base = pr_gather.frozen_claim_base(rdir, run, cfg, packet_manifest if tier == "full" else None)
    if (not radir.name.isascii() or not radir.name.isdecimal() or radir.is_symlink() or
            radir.parent != rdir / "review" or not radir.resolve().is_relative_to(rdir.resolve())):
        raise Fail("claim verification requires a numbered review attempt in the run directory")
    panel, mapping, names = pr_gather.full_claim_panel(prd) if tier == "full" else ([], {}, LITE_VERIFIERS)
    check_claim_routes(seats, [MERGER, *names])
    pool = [(name, pr_claims.model_family(seats[name]["kind"], seats[name]["model"])) for name in names]
    fan = fanout(prd)
    candidates = read_jsonl(radir / "candidates.jsonl", "candidates")
    checklist = read_jsonl(radir / "checklist.jsonl", "checklist")
    if not all(isinstance(c, dict) and isinstance(c.get("id"), str) for c in candidates):
        raise Fail("candidates.jsonl: each raw candidate must be an object with a string id")
    # Provenance must use the same frozen copy as full preflight. Lite can
    # obtain provenance from its packet or the source specs supplied by its caller.
    if packet_manifest is None:
        path = rdir / "packet" / "manifest.json"
        try:
            if not stat.S_ISDIR(path.parent.lstat().st_mode) or not stat.S_ISREG(path.lstat().st_mode):
                raise Fail("unsafe packet manifest for claim provenance")
        except FileNotFoundError:
            packet_manifest = {}
        except OSError as exc:
            raise Fail(f"cannot inspect packet manifest: {exc}") from exc
        else:
            packet_manifest = pr_review.read_json(path, "packet manifest")
            if not isinstance(packet_manifest, dict):
                raise Fail("packet manifest must be an object")
    historical = dict(packet_manifest)
    lens_docs = pr_review.as_list(pr_review.read_json(rdir / "packet" / "lenses.json", "lens packet"), "lenses")
    lenses = {str(l["name"]): l for l in lens_docs if isinstance(l, dict) and l.get("name")}
    if tier == "lite":
        historical["seats"] = {**{s: seats[s] for s in delivery_of if s in seats}, **(historical.get("seats") or {})}
    provenance = review_provenance(radir, historical)
    check_stop()
    vdir = next_attempt(rdir / "verify")
    friction_attempt(vdir.name)
    st = {"format": pr_claims.FORMAT, "stage": "lite" if tier == "lite" else "verify-pr", "review": radir.name,
          "source": str((radir / "candidates.jsonl").relative_to(rdir)), "tier": tier,
          "config": cfg, "seats": seats, "delivery": delivery_of, "jobs": {}, "children": {}, "status": "running"}
    driver = ClaimJobs(rk, rdir, vdir, run, st, parallel, timeout, check_stop)
    try:
        driver.save()
        line_notes = []
        normalized = [normalize(row, line_notes) for row in candidates]
        record_line_notes(rdir, line_notes)
        # Review already reported its candidate anchors; lite has no such pass.
        if tier == "lite":
            for row in normalized:
                if row.get("file") and any((hc := claim_location_check(tree, row)).values()):
                    driver.friction("hallucination", f"candidate {row['id']}: {hc}")
        claimed = prepare_checklist(rdir, checklist, normalized, fan["verify_claims"])
        packet = checklist_read_list(rdir, tier, mode, compare_base=bool(base)) if claimed else []
        outcomes, findings, refuting = check_lens_claims(driver, claimed, tree, packet, lenses,
                                                         pool, panel, mapping, provenance)
        pr_review.write_jsonl(vdir / "claims.jsonl", outcomes)
        rows = pr_claims.snapshot_rows(candidates, findings)
        refuting_by_occurrence = {r["row_id"]: refuting[id(f)] for r, f in zip(rows[len(candidates):], findings)}

        def source_families(row, seat):
            if row["row_id"] in refuting_by_occurrence:
                return {refuting_by_occurrence[row["row_id"]]}
            return provenance(row["candidate"], seat)

        project, location = anonymous_projection(rdir, tree, base)
        canonical = merge_attempt(driver, rows, [project(r) for r in rows], base=base, lenses=lenses)
        votes = run_ballots(driver, canonical, rows, project, location, base, lenses, pool,
                            delivery_of, source_families)
        check_stop()
        counts = Counter(row["verdict"] for row in votes)
        summary = {"attempt": vdir.name, "review": radir.name, "format": pr_claims.FORMAT,
                   "claims": len(canonical), "checklist_claims": len(outcomes), "raw_rows": len(rows),
                   "claim_findings": len(findings), "children": len(driver.children),
                   **{v: counts[v] for v in (*pr_claims.VOTE_VERDICTS, "contested")}}
        st.update(status="done", summary=summary)
        pending = vdir / "verdicts.jsonl.tmp"
        pr_review.write_jsonl(pending, votes)
        with pending.open("rb") as fh:
            os.fsync(fh.fileno())
        driver.save()
        pending.replace(vdir / "verdicts.jsonl")
    except BaseException as exc:
        driver.abort(exc)
        raise
    return vdir, summary
