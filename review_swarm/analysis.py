# review-swarm: grading, comparison, promotion and status over a run's attempts
import datetime
import hashlib
import itertools
import json
import math
from pathlib import Path
import re
import tempfile

from . import pr_claims, pr_state
from .common import Fail
from .runs import run_cwd
from .stages import validate_map
from .tree_paths import resolve_regular_file

# Counterfactual pricing (USD per token). BATCH is OpenRouter's :batch variant of
# the one model the pilot uses; FW_* is a Fireworks B300 dedicated deployment
# (tasks/fireworks.md): $15/h, aggregate decode tok/s at batch=32 by context.
BATCH_PRICE = {"in": 0.06e-6, "out": 0.20e-6}
FW_HOURLY = 15.0
FW_B300_AGG_TPS = [(1_000, 1260), (8_000, 1247), (32_000, 1041), (64_000, 890), (128_000, 517), (131_000, 527)]


def fw_agg_tps(ctx):
    pts = FW_B300_AGG_TPS
    if ctx <= pts[0][0]:
        return pts[0][1]
    for (x0, y0), (x1, y1) in itertools.pairwise(pts):
        if ctx <= x1:
            return y0 + (y1 - y0) * (ctx - x0) / (x1 - x0)
    return pts[-1][1]


def verify_dirs(rdir, spec):
    out = []
    for nn in spec.split(","):
        vdir = rdir / "verify" / nn.strip()
        st = json.loads((vdir / "state.json").read_text())
        fdir = rdir / st["source"].split("/candidates.jsonl")[0]
        fst = json.loads((fdir / "state.json").read_text())
        out.append({"verify": vdir, "find": fdir, "find_state": fst,
                    "variant": fst.get("variant") or fdir.name,
                    "rows": [json.loads(l) for l in (vdir / "verified.jsonl").open()]})
    return out


def issue_key(f):
    return f"{f.get('file')}:{int(f.get('line') or 0) // 30}"


def gold_match(cluster, gold, window=30):
    """The gold entry a cluster's findings point at: same file, a finding line
    within `window` lines of a known location. Ambiguous (two different bugs
    match) returns None so a human decides."""
    hits = {}
    for f in cluster["findings"]:
        file, line = cluster["issue"].rsplit(":", 1)[0], int(f.get("line") or 0)
        for e in gold:
            for loc in e["locations"]:
                lf, _, ll = loc.rpartition(":")
                if lf == file and abs(int(ll or 0) - line) <= window:
                    hits[e["bug"]] = e
    if len(hits) <= 1:
        return next(iter(hits.values()), None)
    # Several known bugs sit near these lines: break the tie on vocabulary
    # (finding titles vs each candidate's titles + description), and accept
    # only a clear winner.
    def words(t):
        return {w for w in re.findall(r"[a-z_][a-z0-9_]{2,}", t.lower())
                if w not in {"the", "and", "with", "without", "that", "for", "when", "from", "silently"}}

    fw = words(" ".join(f["title"] for f in cluster["findings"]))
    scored = sorted(((len(fw & words(" ".join(e["titles"]) + " " + e["description"] + " " + e["bug"])), e)
                     for e in hits.values()), key=lambda x: -x[0])
    (best, e1), (second, _) = scored[0], scored[1]
    return e1 if best >= 3 and best >= 2 * max(second, 1) else None


def grade(home, args, *, reachability=True):
    """One grading sheet across attempts, keyed by claim or legacy audit bucket."""
    rdir, run = home.load_run(args.run)
    selected = list(dict.fromkeys(nn.strip() for nn in args.verify.split(",")))
    if any(not nn.isdecimal() for nn in selected):
        raise Fail(f"{rdir / 'verify'}: expected numeric attempt names")
    require_complete_lite(rdir)
    states = {nn: verify_attempt_state(rdir / "verify" / nn) for nn in selected}
    for state in states.values():
        require_complete_lite(rdir, state)
    if any(st.get("format") in pr_claims.FORMATS for st in states.values()):
        if not all(st.get("format") in pr_claims.FORMATS for st in states.values()):
            raise Fail("grade canonical claim and legacy attempts separately")
        return grade_claims(home, rdir, run, selected,
                            reachability=reachability or any(st["format"] == pr_claims.FORMAT for st in states.values()))
    vds = verify_dirs(rdir, args.verify)
    clusters = {}
    for vd in vds:
        for r in vd["rows"]:
            c = clusters.setdefault(issue_key(r), {"issue": issue_key(r), "grade": "", "note": "", "findings": []})
            c["findings"].append({"variant": vd["variant"], "id": r["id"], "arm": r["arm"], "concern": r["concern"],
                                  "severity": r.get("final_severity") or r.get("severity"),
                                  "verdict": "incomplete" if r["incomplete"] else ("upheld" if r["upheld"] else "refuted"),
                                  "title": r["title"], "line": r.get("line")})
    gfile = rdir / "grades.jsonl"
    old = {}
    if gfile.exists():
        old = {g["issue"]: g for g in map(json.loads, gfile.open())}
    gold = []
    ref = run["target_state"].get("ref")
    gfile_gold = rdir / "project" / "gold" / f"{ref}.jsonl" if ref else None
    if gfile_gold is not None and gfile_gold.exists():
        gold = [json.loads(l) for l in gfile_gold.open()]
    auto = 0
    for k, c in clusters.items():
        if k in old:
            for fld in ("grade", "note", "bug", "also", "graded_by", "disposition"):
                if old[k].get(fld):
                    c[fld] = old[k][fld]
            continue
        match = gold_match(c, gold)
        if match:
            c["grade"] = match["grade"]
            c["bug"] = match["bug"]
            c["note"] = f"gold {ref}: {match['description']}"
            c["graded_by"] = f"gold:{ref}"
            auto += 1
    if gold:
        print(f"gold {ref}: {auto} cluster(s) matched a known bug; the rest need grading")
    ordered = sorted(clusters.values(), key=lambda c: c["issue"])
    with gfile.open("w") as fh:
        for c in [*ordered, *(v for k, v in old.items() if k not in clusters)]:
            fh.write(json.dumps(c) + "\n")
    lines = [f"# Grading sheet: run {run['run_id']}, verify {args.verify}", "",
             ("Grade each ISSUE once in grades.jsonl: set \"grade\" to real | nit | wrong | mixed "
              "(mixed = the cluster holds distinct issues; say which in \"note\")."), ""]
    for c in ordered:
        lines.append(f"## {c['issue']}  grade: {c['grade'] or '___'}")
        for f in c["findings"]:
            lines.append(f"- [{f['variant']}] {f['verdict']:10} {f['severity'] or '-':3} {f['arm']}/{f['concern']} "
                         f"L{f['line']}: {f['title']}")
        lines.append("")
    (rdir / "grades.md").write_text("\n".join(lines))
    graded = sum(1 for c in ordered if c["grade"])
    print(f"{len(ordered)} issues ({graded} graded) from {sum(len(v['rows']) for v in vds)} findings")
    print(f"grade in: {gfile}   (readable: {rdir / 'grades.md'})")


_TREE_TEXT = {}


def tree_text(tree):
    """Every text file under the frozen tree concatenated, for quote lookups."""
    key = str(tree)
    if key not in _TREE_TEXT:
        parts = []
        for p in tree.rglob("*"):
            path = resolve_regular_file(tree, p.relative_to(tree))
            if path is not None:
                try:
                    if path.stat().st_size < 2_000_000:
                        parts.append(path.read_text())
                except (UnicodeDecodeError, OSError):
                    pass
        _TREE_TEXT[key] = "\n".join(parts)
    return _TREE_TEXT[key]


def hallucination_checks(tree, f):
    """Mechanical reference checks: the cited file exists, the line is inside
    it, and every backtick-quoted code fragment in the claim/evidence exists
    SOMEWHERE in the tree (evidence routinely quotes callers in other files,
    so only a fragment found nowhere counts as invented). Whitespace is
    collapsed on both sides; fragments shorter than 8 chars are ignored."""
    path = resolve_regular_file(tree, str(f.get("file", "")))
    if path is None:
        return {"file_missing": True}
    n = path.read_text(errors="replace").count("\n") + 1
    out = {"line_out_of_range": not (1 <= int(f.get("line") or 0) <= n)}
    quotes = code_quotes(str(f.get("evidence", "")) + " " + str(f.get("claim", "")))
    if quotes:
        hay = "".join(tree_text(tree).split())
        out["quotes"] = len(quotes)
        out["quotes_found"] = sum(1 for q in quotes
                                  if all("".join(piece.split()) in hay for piece in quote_pieces(q)))
    return out


def code_quotes(text):
    """Backtick spans that look like code: at least one code character and few
    spaces (an odd backtick elsewhere shifts regex pairing onto prose; this
    drops those spans)."""
    out = []
    for q in re.findall(r"`([^`\n]+)`", text):
        if len(q) >= 8 and re.search(r"[(){}\[\];=]|::|\.\w|\w_\w", q) and q.count(" ") <= 6:
            out.append(q)
    return out


def quote_pieces(q):
    """Split a quote on elisions (`...`, `…`, `(...)`); pieces under 6 chars
    carry too little to check and are dropped."""
    if re.fullmatch(r"[\w:]+", q) and "::" in q:
        q = q.rsplit("::", 1)[1]   # tree::sanitize_label -> sanitize_label (paths aren't in the source)
    return [p.strip() for p in re.split(r"\(\.\.\.\)|\.\.\.|…", q) if len(p.strip()) >= 6] or [q]


def conv_turn_costs(conv):
    """Per model turn with reported usage: input and output tokens."""
    return [{"in": t["input_tokens"], "out": t.get("output_tokens") or 0}
            for t in conv.get("turns") or []
            if t.get("role") == "assistant" and t.get("input_tokens") is not None]


def compare(rk, home, args):
    rdir, run = home.load_run(args.run)
    tree = run_cwd(run)
    vds = verify_dirs(rdir, args.verify)
    grades, bugs, also = {}, {}, {}
    gfile = rdir / "grades.jsonl"
    if gfile.exists():
        for g in map(json.loads, gfile.open()):
            grades[g["issue"]] = g.get("grade", "")
            bugs[g["issue"]] = g.get("bug") or g["issue"]
            for a in g.get("also") or []:
                for v in a["variants"]:
                    also.setdefault(v, set()).add(a["bug"])
    real_by_variant = {}
    rows = []
    for vd in vds:
        kids = []
        for stage_dir, st in ((vd["find"], vd["find_state"]),
                              (vd["verify"], json.loads((vd["verify"] / "state.json").read_text()))):
            for cid, ch in st["children"].items():
                kids.append((cid, stage_dir / (ch.get("dir") or ch.get("job"))))
        cost = {"live": 0.0, "batch": 0.0, "fw": 0.0}
        turns_n, tools, provs = [], {}, {}
        for cid, cdir in kids:
            cj = cdir / "child.json"
            c = json.loads(cj.read_text()) if cj.exists() else {}
            live_child = c.get("cost_usd") or 0
            if c:
                cost["live"] += live_child
                turns_n.append(c.get("model_turns", 0))
                for k2, v in (c.get("tool_calls") or {}).items():
                    tools[k2] = tools.get(k2, 0) + v
            conv = rk.export(cid)
            tlist = conv_turn_costs(conv)
            live_tokens = sum(t["in"] + t["out"] for t in tlist) or 1
            for i, t in enumerate(tlist):
                share = live_child * (t["in"] + t["out"]) / live_tokens
                cost["batch"] += (t["in"] * BATCH_PRICE["in"] + t["out"] * BATCH_PRICE["out"]) if i == 0 else share
                cost["fw"] += t["out"] / fw_agg_tps(t["in"]) * FW_HOURLY / 3600
            if args.providers:
                for t in conv["turns"]:
                    if t["role"] == "assistant" and t["input_tokens"] is not None:
                        prov = t["served_provider"] or "?"
                        provs[prov] = provs.get(prov, 0) + 1
        findings = vd["rows"]
        up = [r for r in findings if r["upheld"]]
        hc = [hallucination_checks(tree, r) for r in findings]
        issues = {issue_key(r) for r in up}
        g = {k: grades.get(k, "") for k in issues}
        # Real = distinct BUGS (a grade's `bug` slug), not clusters: the
        # file+30-line clustering splits one bug across several clusters.
        real = {bugs[k] for k, v in g.items() if v in ("real", "mixed")} | also.get(vd["variant"], set())
        real_by_variant[vd["variant"]] = real
        refuted_keys = {issue_key(r) for r in findings if not r["upheld"] and not r["incomplete"]} - issues
        verifier_false_upheld = sum(1 for r in up if grades.get(issue_key(r)) == "wrong")
        verifier_false_refuted = sum(1 for k in refuted_keys if grades.get(k) in ("real", "mixed"))
        rows.append({
            "variant": vd["variant"], "find": vd["find"].name, "verify": vd["verify"].name,
            "seat": vd["find_state"].get("seat", "reviewer"), "context": vd["find_state"].get("context", "component"),
            "children": len(kids), "candidates": len(findings), "upheld": len(up),
            "refuted": sum(1 for r in findings if not r["upheld"] and not r["incomplete"]),
            "upheld_issues": len(issues),
            "graded": sum(1 for v in g.values() if v), "real": len(real),
            "nit": sum(1 for v in g.values() if v == "nit"), "wrong": sum(1 for v in g.values() if v == "wrong"),
            "verifier_false_upheld": verifier_false_upheld, "verifier_false_refuted": verifier_false_refuted,
            "file_missing": sum(1 for h in hc if h.get("file_missing")),
            "line_out_of_range": sum(1 for h in hc if h.get("line_out_of_range")),
            "unverifiable_quotes": sum(h.get("quotes", 0) - h.get("quotes_found", 0) for h in hc),
            "median_turns": sorted(turns_n)[len(turns_n) // 2] if turns_n else 0,
            "tool_calls": sum(tools.values()),
            "cost_live": round(cost["live"], 4), "cost_batch_first_call": round(cost["batch"], 4),
            "cost_fw_b300_est": round(cost["fw"], 4),
            "providers": provs,
        })
    for r in rows:
        others = set().union(*(v for k, v in real_by_variant.items() if k != r["variant"])) if len(real_by_variant) > 1 else set()
        r["real_only_here"] = len(real_by_variant[r["variant"]] - others)
        for c in ("live", "batch_first_call", "fw_b300_est"):
            r[f"per_real_{c}"] = round(r[f"cost_{c}"] / r["real"], 4) if r["real"] else None
    out = rdir / f"compare-{args.verify.replace(',', '_')}.json"
    out.write_text(json.dumps(rows, indent=2) + "\n")
    cols = ["variant", "seat", "context", "children", "candidates", "upheld", "refuted", "upheld_issues",
            "real", "nit", "wrong", "real_only_here", "verifier_false_upheld", "verifier_false_refuted", "file_missing", "line_out_of_range", "unverifiable_quotes",
            "median_turns", "tool_calls", "cost_live", "cost_batch_first_call", "cost_fw_b300_est",
            "per_real_live", "per_real_batch_first_call", "per_real_fw_b300_est"]
    for c in cols:
        print(f"{c:26}" + "".join(f"{r[c]!s:>14}" for r in rows))
    if args.providers:
        for r in rows:
            print(f"providers [{r['variant']}]: {r['providers']}")
    print(f"written: {out}")


# --- PR runs: recall and precision against a project's gold set -----------------
#
# A PR run is compared across configurations rather than across variants: what
# changes from run to run is the lens set and the resolved seats, and both are
# pinned in the packet manifest the gather stage wrote. Recall is measured
# against the gold bugs that name the run's own head revision, never against the
# whole gold set: a bug fixed in a later revision, or found in an earlier one, is
# neither credited nor charged to this run.

# Grades that mean "this is a defect". A sheet grade of `mixed` is a bucket that
# holds distinct issues of which at least one is real, which is what `real` means
# here; `nit` and `wrong` are not.
REAL_GRADES = ("real", "mixed")
CLAIM_GRADES = (*REAL_GRADES, "nit", "wrong")
LEGACY_CLAIM_VERDICTS = (*pr_claims.LEGACY_VOTE_VERDICTS, "contested")
CLAIM_VERDICTS = (*LEGACY_CLAIM_VERDICTS, "real")

# The member verdicts that show an issue. A refuted or incomplete issue was not
# shown, so it cannot match a gold bug: counting it would credit the run with a
# bug it did not report.
SHOWN_VERDICTS = ("confirmed", "contested")

# Seat kinds as the run report also splits them (`pr_report.cost_rows`): a seat
# whose preset the run's own manifest does not name has no recorded kind, and
# neither dollars nor tokens are assumed for it. A named preset that says no kind
# is a fundi seat, which is the rule the stages spawn by (presets.seat_kind).
FUNDI, CLAUDE, UNKNOWN_KIND = "fundi", "claude", "unknown"


def _int_line(f):
    """A finding's line as an int, 0 when it reported none or something that is
    not a number. The PR stages coerce lines on the way into the pool, so this is
    a guard against a hand-written row, not the normal path: a comparison must not
    fail on one finding whose line is text."""
    try:
        return int(f.get("line") or 0)
    except (TypeError, ValueError):
        return 0


def _number(v):
    """A reported metric as a number, or None when nothing was reported or what
    arrived is not a number. `True` is not a token count and not a cost, and
    treating it as 1 is exactly the null-read-as-zero mistake this guard exists for."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v


def member_gold(member, gold):
    """The gold entry one verified issue points at, or None.

    The 30-line bucket only groups the row: a bucket can hold several distinct
    issues, so the gold bug may match a member rather than the bucket's headline
    claim. Each member is offered on its own, under `gold_match`'s rule (same
    file, a finding line within 30 lines of a known location, ambiguous matches
    left to a human).
    """
    m = dict(member, line=_int_line(member), title=str(member.get("title") or ""))
    return gold_match({"issue": issue_key(m), "findings": [m]}, gold)


def config_label(manifest, verify_state=None):
    """The configuration a PR run reviewed under, as 12 hex characters: sha256
    over the sorted lens sha256s the packet recorded plus the sorted resolved
    `{seat: version}` from the same manifest. Two runs of the same lenses and the
    same resolved presets share a label whatever else the packet holds (packet
    sizes and models are not part of it); a lens file that changed, or a seat
    re-synced to a new version, changes it. Preset versions sort by name, and the
    payload is dumped with sort_keys, so the same inputs always give the same
    label.
    """
    lens_shas = sorted(str(l.get("sha256") or "") for l in manifest.get("lenses") or []
                       if isinstance(l, dict))
    seats = manifest.get("seats") or {}
    versions = {}
    for name in sorted(seats):
        preset = seats[name] if isinstance(seats[name], dict) else {}
        versions[str(name)] = preset.get("version")
    payload = {"lenses": lens_shas, "seats": versions}
    if verify_state is not None:
        payload["verify"] = {"format": verify_state["format"], "config": verify_state["config"],
                             "seats": {name: seat.get("version")
                                       for name, seat in verify_state["seats"].items()}}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]


def read_json_or_none(path, what):
    """`path` parsed, or None when it is not there. A file that exists but does
    not parse is a Fail naming it: a comparison over a corrupt manifest would
    quietly report the wrong configuration."""
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise Fail(f"{path}: {what}: {e}") from e


def read_object_rows(path):
    """Read JSONL records, retaining duplicate rows and reporting their source on errors."""
    try:
        lines = path.read_text().splitlines()
    except (OSError, UnicodeError) as e:
        raise Fail(f"{path}: {e}") from e
    out = []
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as e:
            raise Fail(f"{path}:{n}: {e}") from e
        if not isinstance(row, dict):
            raise Fail(f"{path}:{n}: expected an object")
        out.append(row)
    return out


def read_gold(pdir):
    return [row for path in sorted((pdir / "gold").glob("*.jsonl"))
            for row in read_object_rows(path)]


def gold_for_head(gold, head):
    """The gold entries that pin the revision under review. Each entry carries the
    commit its bug is present at, as the short sha of that PR revision, while a
    run records the full sha its head resolves to: a match is the entry's commit
    being that head's prefix. An entry with no commit pins nothing and is left
    out rather than counted against every run."""
    h = str(head or "")
    return [e for e in gold
            if str(e.get("commit") or "") and (h == str(e["commit"]) or h.startswith(str(e["commit"])))]


def verify_attempt_state(vdir):
    path = vdir / "state.json"
    state = read_json_or_none(path, "the verify state")
    if not path.exists():
        state = {}
    if not isinstance(state, dict):
        raise Fail(f"{path}: expected an object")
    if "format" not in state:
        if (vdir / "merge.json").exists():
            raise Fail(f"{path}: merge.json requires a verify format marker")
        return state
    if state["format"] not in pr_claims.FORMATS:
        raise Fail(f"{path}: unknown verify format {state['format']!r}")
    review = state.get("review")
    if (not isinstance(review, str) or not review.isdecimal()
            or state.get("source") != f"review/{review}/candidates.jsonl"
            or state.get("stage") not in ("lite", "verify-pr")
            or not isinstance(state.get("config"), dict)
            or not isinstance(state.get("seats"), dict)
            or any(not isinstance(seat, dict) for seat in state["seats"].values())):
        raise Fail(f"{path}: invalid claim verify state")
    return state


def claim_rows(vdir, *, reachability=False):
    try:
        return pr_claims.load_claim_rows(vdir, reachability=reachability)
    except ValueError as e:
        raise Fail(str(e)) from e


def latest_attempt(rdir):
    attempts = sorted((p for p in (rdir / "verify").glob("*")
                       if p.is_dir() and p.name.isdecimal()), key=lambda p: int(p.name), reverse=True)
    for vdir in attempts:
        if (vdir / "verdicts.jsonl").exists() or (vdir / "merge.json").exists():
            return vdir
        # A marked attempt must not become an older attempt's measured recall.
        if (vdir / "state.json").exists() and verify_attempt_state(vdir).get("format"):
            return vdir
    return None


def read_verify_attempt(vdir, state=None, *, reachability=False):
    if state is None:
        state = verify_attempt_state(vdir)
    if state.get("format") in pr_claims.FORMATS:
        rows, raw = claim_rows(vdir, reachability=reachability)
        return state, rows, raw
    path = vdir / "verdicts.jsonl"
    rows = read_object_rows(path)
    for row in rows:
        if not isinstance(row.get("members"), list):
            raise Fail(f"{path}: a verdict row must have a members list")
        if "format" in row or any(not isinstance(member, dict) for member in row["members"]):
            raise Fail(f"{path}: marked verdict or non-object member without a claim verify state")
    return state, rows, {}


def latest_verdicts(rdir):
    """(attempt name, verdict rows) for the selected verify artifact."""
    vdir = latest_attempt(rdir)
    return (vdir.name, read_verify_attempt(vdir)[1]) if vdir is not None else (None, [])


# The triage outcomes a human records against a finding (design section 7). They
# are not calibration grades: a grade says whether the bot was right, a
# disposition says what was decided about the finding.
DISPOSITIONS = ("agree", "disagree", "need-info")


def sheet_records(rdir, *, validate_claim_annotations=False):
    """Every record in the run's grading sheet, in file order. A sheet that
    exists but does not parse, or a line that is not an object, is a Fail naming
    it: the sheet is the human annotation a comparison and a delta both read, and
    skipping a row would change precision or drop a disposition silently.
    Claim workflows validate annotations across the entire sheet, including
    attempts other than the one being graded or compared."""
    gfile = rdir / "grades.jsonl"
    if not gfile.exists():
        return []
    out = []
    for n, line in enumerate(gfile.open(), 1):
        if not line.strip():
            continue
        try:
            g = json.loads(line)
        except json.JSONDecodeError as e:
            raise Fail(f"{gfile}:{n}: {e}") from e
        if not isinstance(g, dict):
            raise Fail(f"{gfile}:{n}: a grading sheet record must be an object, got {type(g).__name__}")
        if validate_claim_annotations:
            key = g.get("issue")
            if g.get("alignment_review", "") not in ("", "missing"):
                raise Fail(f"{gfile}:{n}: {key!r}: alignment_review must be blank or 'missing'")
            if isinstance(key, str) and re.fullmatch(r"verify/\d+/C[0-9]+", key):
                for field, allowed in (("grade", CLAIM_GRADES), ("expected_verdict", CLAIM_VERDICTS)):
                    value = g.get(field)
                    if value not in (None, "", *allowed):
                        raise Fail(f"{gfile}:{n}: {key!r}: {field} must be null, empty, or one of "
                                   f"{', '.join(allowed)}; got {value!r}")
        out.append(g)
    return out


def grades_by_issue(rdir):
    """{bucket key: grade} from the run's grading sheet, {} while a human has not
    graded it. The sheet is keyed the same way a verdict row is (`issue_key`),
    which is what lets a graded bucket count toward precision."""
    return {str(g.get("issue")): str(g.get("grade") or "") for g in sheet_records(rdir)}


def dispositions_by_issue(rdir):
    """{bucket key: disposition} from the run's grading sheet, {} while a human
    has recorded none. A disposition is the triage outcome agree/disagree/need-info
    (see `set_disposition`), which is what a delta carries forward: a calibration
    grade answers a different question (whether the bot was right), so a graded but
    undisposed issue is not reported as decided."""
    out = {}
    for g in sheet_records(rdir):
        d = str(g.get("disposition") or "")
        if d:
            out[str(g.get("issue"))] = d
    return out


def set_disposition(rdir, issue, disposition, note=None):
    """Record a human disposition for one issue in the run's grading sheet, and
    return the record. The sheet is the one sanctioned edit to a finished run
    (design section 6: the model grades stay marked until a human confirms them),
    so this appends to or updates grades.jsonl and never touches the run's packet,
    verdicts or state.

    `issue` is the sheet's key, the same `analysis.issue_key` the run report and
    prior.json key a finding by (file plus a 30-line bucket). An existing record
    keeps its calibration `grade` and every other field; a missing one is created.
    The sheet is rewritten sorted by issue and with sorted keys, so the same
    dispositions always give the same bytes. A sheet that exists but does not parse
    is a Fail naming it: overwriting it would drop grades a human already made."""
    if disposition not in DISPOSITIONS:
        raise Fail(f"disposition {disposition!r} is not one of {', '.join(DISPOSITIONS)}")
    key = str(issue or "")
    if not key:
        raise Fail("disposition: an issue key is required")
    records = {}
    for g in sheet_records(rdir):
        k = str(g.get("issue") or "")
        if not k:
            raise Fail(f"{rdir / 'grades.jsonl'}: a grading sheet record has no issue key: "
                       f"{json.dumps(g, sort_keys=True)[:200]}")
        records[k] = g
    rec = dict(records.get(key) or {"issue": key})
    rec["disposition"] = disposition
    if note is not None:
        rec["note"] = str(note)
    records[key] = rec
    gfile = rdir / "grades.jsonl"
    try:
        with gfile.open("w") as fh:
            for k in sorted(records):
                fh.write(json.dumps(records[k], sort_keys=True) + "\n")
    except OSError as e:
        raise Fail(f"{gfile}: {e}") from e
    return rec


def graded_chain(rdir, verify_attempt):
    """{stage dir: attempt} for the attempts a run's grade comes from: the verify
    attempt whose verdicts are graded and the review attempt it verified. A rerun
    leaves earlier attempts in the run, and their children and friction belong to
    no grade. With no verdicts yet, the newest review attempt stands alone."""
    if verify_attempt:
        st = read_json_or_none(rdir / "verify" / verify_attempt / "state.json", "the verify state") or {}
        review = st.get("review")
        return {"verify": verify_attempt, **({"review": str(review)} if review else {})}
    attempts = sorted(p.name for p in (rdir / "review").glob("*") if p.is_dir())
    return {"review": attempts[-1]} if attempts else {}


def fresh_child_spend(rdir, chain):
    """Measure fresh lite spend against the IDs in the selected attempt states."""
    issues, expected, costs, missing_cost = [], set(), {}, set()
    for stage, attempt in chain.items():
        directory = rdir / stage / attempt
        state_path = directory / "state.json"
        try:
            state = read_json_or_none(state_path, "attempt state")
        except Fail as exc:
            issues.append(str(exc))
            state = None
        children = state.get("children") if isinstance(state, dict) else None
        if not isinstance(children, dict) or any(not kid.strip() for kid in children):
            issues.append(f"{state_path}: missing or invalid expected child IDs")
        else:
            expected.update(children)

        for path in sorted(directory.rglob("child.json")):
            try:
                child = read_json_or_none(path, "child metrics")
            except Fail as exc:
                issues.append(str(exc))
                continue
            kid = child.get("child_id") if isinstance(child, dict) else None
            if not isinstance(kid, str) or not kid.strip():
                issues.append(f"{path}: missing child ID")
                continue
            cost = _number(child.get("cost_usd"))
            try:
                if cost is None or cost < 0 or not math.isfinite(cost):
                    cost = None
            except OverflowError:
                cost = None
            if cost is None:
                missing_cost.add(kid)
            if costs.get(kid) is not None and cost is not None and costs[kid] != cost:
                issues.append(f"{path}: conflicting cost for child {kid}")
            if cost is not None or kid not in costs:
                costs[kid] = cost

    for label, ids in (("missing child.json for", expected - costs.keys()),
                       ("unexpected child.json for", costs.keys() - expected)):
        if ids:
            issues.append(f"{label} {', '.join(sorted(ids))}")
    try:
        total = math.fsum(costs.values()) if costs and not (issues or missing_cost) else None
    except OverflowError:
        issues.append("all-child cost overflows")
        total = None
    return {"all_child_dollars": total, "all_child_count": len(costs),
            "all_child_missing_cost": len(missing_cost), "child_cost_issues": issues}


def run_spend(rdir, manifest, chain, verify_state=None):
    """Spend of the selected review and verify attempts. A child's
    kind comes from the packet manifest's resolved seats, read exactly as the run
    report reads them.

    A preset the manifest does not name has no recorded kind: it is counted in
    `children_unknown_kind` and neither its cost nor its tokens are booked, because
    assuming fundi would price a seat the run never said was a fundi seat. The run
    report renders the same child in its own "kind the run does not record" table,
    so both readers give one answer for one child. A named preset with no kind is a
    fundi seat, which is how the stages spawn it.

    The all-child total counts both kinds and unclassified children, once per
    recorded child ID, and is null if any cost is missing or no child was recorded.

    A child that reported no cost is not a child that cost nothing: it
    is counted in `children_no_cost` and its missing dollars are not in the sum,
    and the total stays None when no fundi child reported one at all. Tokens are
    summed over the fields that reported them for the same reason: a claude seat's
    tokens are what it read and wrote, which is not priced in fundi dollars.
    """
    seats = manifest.get("seats") if isinstance(manifest, dict) else None
    by_name = {**(verify_state or {}).get("seats", {}), **(seats if isinstance(seats, dict) else {})}
    all_costs = {}
    usd, tokens, no_cost, unknown = 0.0, 0, 0, 0
    fundi_reported = claude_reported = 0
    children = []
    for stage, attempt in sorted(chain.items()):
        children += sorted((rdir / stage / attempt).rglob("child.json"))
    for cj in children:
        try:
            child = json.loads(cj.read_text())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            raise Fail(f"{cj}: child metrics: {e}") from e
        if not isinstance(child, dict):
            raise Fail(f"{cj}: child metrics must be an object")
        kid = child.get("child_id")
        key = kid if isinstance(kid, str) and kid else cj
        cost = _number(child.get("cost_usd"))
        if cost is not None and (cost < 0 or not math.isfinite(cost)):
            cost = None
        prev = all_costs.get(key)
        if prev is not None and cost is not None and prev != cost:
            raise Fail(f"{cj}: conflicting cost for child {kid}")
        all_costs[key] = prev if prev is not None else cost
        preset = str(child.get("preset") or "")
        row = by_name.get(preset)
        if not isinstance(row, dict):
            unknown += 1
            continue
        kind = str(row.get("kind") or FUNDI)
        if kind == CLAUDE:
            for key in ("input_tokens", "output_tokens"):
                n = _number(child.get(key))
                if n is not None:
                    tokens += n
                    claude_reported += 1
        else:
            cost = _number(child.get("cost_usd"))
            if cost is None:
                no_cost += 1
            else:
                usd += cost
                fundi_reported += 1
    missing = sum(cost is None for cost in all_costs.values())
    return {
        "all_child_dollars": math.fsum(all_costs.values()) if all_costs and not missing else None,
        "all_child_missing_cost": missing,
        "all_child_count": len(all_costs),
        "fundi_dollars": round(usd, 4) if fundi_reported else None,
        "claude_tokens": tokens if claude_reported else None,
        "children": len(children),
        "children_no_cost": no_cost,
        "children_unknown_kind": unknown,
    }


# friction.jsonl tags each entry with the stage it came from; the stage name
# differs from its attempt directory for verify.
FRICTION_STAGE_DIR = {"review": "review", "lite": "review", "verify-pr": "verify"}


def friction_count(rdir, chain):
    """(entries from gather and the graded chain's attempts, untagged entries).
    No file means none were recorded, which is a measured zero: unlike
    a cost, an unwritten friction log is not an unreported one. An untagged entry
    (an operator note, or one written before entries carried their stage) cannot
    be placed in an attempt, so it is counted apart rather than in the grade."""
    f = rdir / "friction.jsonl"
    if not f.exists():
        return 0, 0
    graded = untagged = 0
    for line in f.open():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as e:
            raise Fail(f"{f}: {e}") from e
        stage = row.get("stage") if isinstance(row, dict) else None
        if not stage:
            untagged += 1
        elif stage == "gather" or (row.get("attempt") is not None
                                   and chain.get(FRICTION_STAGE_DIR.get(stage, "")) == row["attempt"]):
            graded += 1
    return graded, untagged


def expected_verdict(entry):
    if "expected_verdict" in entry:
        return entry["expected_verdict"]
    return "introduced" if entry.get("grade") in REAL_GRADES else None


def expected_reachability(entry):
    return entry.get("expected_reachability", pr_claims.reachability_verdict(expected_verdict(entry)))


def project_gold(home, rdir, run, *, require_slug=False):
    name = (run.get("project") or {}).get("name") if isinstance(run.get("project"), dict) else None
    if not name:
        raise Fail(f"{rdir / 'run.json'}: no project name, so no gold set to compare against")
    pdir = home.project_dir(name, run.get("target"))
    entries = gold_for_head(read_gold(pdir), run.get("head"))
    base = str(run.get("base") or "")
    entries = [e for e in entries if "base" not in e or (e["base"] and base.startswith(str(e["base"])))]
    allowed = CLAIM_VERDICTS
    for e in entries:
        if ("expected_reachability" in e and e["expected_reachability"] not in ("real", "not-real")
                or "test_established" in e and type(e["test_established"]) is not bool
                or e.get("test_established") is True and expected_reachability(e) not in ("real", "not-real")):
            raise Fail(f"{pdir / 'gold'}: case {e.get('case') or e.get('bug')!r}: invalid test-established reachability label")
        if require_slug and (not isinstance(e.get("bug"), str) or not e["bug"].strip()):
            raise Fail(f"{pdir / 'gold'}: case {e.get('case')!r} needs a nonempty bug slug")
        if "expected_verdict" in e and e["expected_verdict"] not in allowed:
            case = e.get("case") or e.get("bug")
            raise Fail(f"{pdir / 'gold'}: case {case!r}: expected_verdict must be one of "
                       f"{', '.join(allowed)}; got {e['expected_verdict']!r}")
    return name, entries


def claim_key(attempt, claim_id):
    return f"verify/{attempt}/{claim_id}"


def gold_case_key(attempt, entry):
    kind, identity = ("case", entry["case"]) if entry.get("case") else ("bug", entry["bug"])
    return f"verify/{attempt}/gold/{kind}/{identity}"


def seeded_claim_record(record):
    return str(record.get("graded_by") or "").startswith("gold:")


def propose_alignment(verdicts, raw, gold):
    """Exact member identities nominate a slug; proximity alone is a suggestion."""
    by_slug = {}
    for e in gold:
        if e.get("bug"):
            by_slug.setdefault(e["bug"], []).append(e)
    out = {}
    for claim in verdicts:
        exact, nearby = {}, {}
        for rid in claim["members"]:
            member = raw[rid]
            title = " ".join(str(member.get("title") or "").casefold().split())
            direct = set()
            for slug, entries in by_slug.items():
                for e in entries:
                    fingerprints = [e.get("fingerprint"), *(e.get("fingerprints") or []), *(e.get("ids") or [])]
                    if (member["id"] and member["id"] in fingerprints) or (title and any(
                            title == " ".join(t.casefold().split()) for t in (e.get("titles") or []))):
                        direct.add(slug)
                        break
            for slug in direct:
                exact.setdefault(slug, []).append(rid)
            # An exact match on this member takes precedence over its neighbors.
            if not direct:
                candidates = {slug for slug, entries in by_slug.items() if any(
                    member_gold(member, [e]) is not None for e in entries)}
                if len(candidates) > 1:
                    best = member_gold(member, [e for slug in candidates for e in by_slug[slug]])
                    if best is not None:
                        candidates = {best["bug"]}
                for slug in candidates:
                    nearby.setdefault(slug, []).append(rid)
        out[claim["id"]] = {"bug": next(iter(exact)) if len(exact) == 1 else None,
                            "exact": exact, "nearby": nearby, "ambiguous": len(exact) > 1}
    return by_slug, out


def resolve_alignment(proposal, record, expected_by_slug, positives, legacy_negatives, human_rejection,
                      positive_verdicts=pr_claims.PR_VERDICTS):
    """Resolve strong evidence only. A human bug must name current-revision gold."""
    exact = proposal["exact"]
    strong = set(exact)
    human = record.get("bug")
    invalid_human = False
    slug = proposal["bug"]
    issue = None
    if human is not None and human != "":
        if not isinstance(human, str) or human not in expected_by_slug:
            invalid_human = True
            issue = "reviewed bug is not in the run's revision-matched gold"
        else:
            # A valid review is evidence even if it cannot resolve alignment.
            strong.add(human)
            if any(set(members) != set(exact.get(human, [])) for members in exact.values()):
                # Same-member alternatives can be disambiguated; unequal sets
                # can signal an overmerge.
                issue = "reviewed bug conflicts with an exact member identity"
            else:
                slug = human
    elif len(exact) > 1:
        issue = "conflicting exact member identities"
    if slug and len(expected_by_slug[slug]) > 1:
        issue = issue or "conflicting expected verdicts for this bug"
    # Use the same evidence for rejection and veto, before rejection can set
    # an issue of its own. A resolved identity supersedes the alternatives;
    # unresolved alignment retains every exact or valid reviewed candidate.
    hits = {slug} if slug and not issue else strong
    rejected = bool(human_rejection and hits and hits <= positives)
    if rejected:
        reason = f"alignment rejected by human {human_rejection}"
        issue = f"{issue}; {reason}" if invalid_human else reason
    nonpositive_gold = bool(hits & legacy_negatives) or any(
        expected is not None and expected not in positive_verdicts
        for candidate in hits for expected in expected_by_slug[candidate])
    return {**proposal, "bug": None if issue else slug,
            "reviewed_bug": human, "ambiguous": bool(issue) and not rejected,
            "rejected": rejected, "alignment_issue": issue}, nonpositive_gold


def claim_comparison(attempt, verdicts, raw, gold, records, *, reachability=False, format=None):
    positive_verdicts = ("real",) if reachability else pr_claims.PR_VERDICTS
    label = expected_reachability if reachability else expected_verdict
    vocabulary = (*pr_claims.VOTE_VERDICTS, "contested") if reachability else LEGACY_CLAIM_VERDICTS
    by_slug, proposals = propose_alignment(verdicts, raw, gold)
    expected_by_slug = {slug: {label(e) for e in entries} for slug, entries in by_slug.items()}
    positives = {slug for slug, expected in expected_by_slug.items()
                 if len(expected) == 1 and expected.issubset(positive_verdicts)}
    legacy_negatives = {slug for slug, entries in by_slug.items() if any(
        "expected_verdict" not in e and "expected_reachability" not in e and e.get("grade") in ("wrong", "nit") for e in entries)}
    counts = dict.fromkeys(vocabulary, 0)
    matched, detected = set(), set()
    numerator = 0
    evidence = dict.fromkeys(positive_verdicts, 0)
    for claim in verdicts:
        cid, actual = claim["id"], claim["verdict"]
        counts[actual] += 1
        record = records.get(claim_key(attempt, cid), {})
        # Seeded values have no reliable snapshot to distinguish a human edit
        # from changed gold. The reviewer must explicitly confirm the fields.
        if seeded_claim_record(record):
            record = {}
        human_grade = record.get("grade")
        expected = record.get("expected_verdict")
        if reachability:
            expected = pr_claims.reachability_verdict(expected)
        human_rejection = None
        if human_grade in ("nit", "wrong"):
            human_rejection = "grade"
        elif expected not in (None, "", *positive_verdicts):
            human_rejection = "expected verdict"
        proposal, nonpositive_gold = resolve_alignment(
            proposals[cid], record, expected_by_slug, positives, legacy_negatives, human_rejection, positive_verdicts)
        proposals[cid] = proposal
        slug = proposal["bug"]
        if slug:
            matched.add(slug)
        if actual not in positive_verdicts:
            continue
        has_grade_or_match = bool(slug or human_rejection or human_grade in REAL_GRADES)
        evidence[actual] += has_grade_or_match
        if human_rejection or nonpositive_gold:
            continue
        # Precision grades the claim. Only a resolved positive identity can
        # earn detection credit.
        if slug in positives or (slug is None and human_grade in REAL_GRADES):
            numerator += 1
            if slug:
                detected.add(slug)

    classification = []
    for e in gold:
        slug = e.get("bug")
        hits = [c for c in verdicts if slug and proposals[c["id"]]["bug"] == slug]
        strong = {cid for cid, p in proposals.items()
                  if slug and (slug in p["exact"] or slug == p["reviewed_bug"])}
        suggestions = [cid for cid, p in proposals.items() if cid in strong or slug in p["nearby"]]
        key = gold_case_key(attempt, e)
        reviewed_missing = records.get(key, {}).get("alignment_review") == "missing"
        ambiguous = any(proposals[cid]["ambiguous"] for cid in strong) or (reviewed_missing and bool(hits))
        observed = sorted({c["verdict"] for c in hits})
        missing_ballots = [c["id"] for c in hits if not c["votes"] or any(
            not isinstance(v, dict) or v.get("verdict") is None for v in c["votes"])] if reachability else []
        classification.append({"case": e.get("case") or slug, "bug": slug, "stratum": e.get("stratum"),
                               "expected": label(e), "observed": observed,
                               **({"test_established": e.get("test_established") is True,
                                   "discovered": bool(hits) and not ambiguous,
                                   "claims_with_missing_ballots": missing_ballots,
                                   "observed_attribution": {c["id"]: c.get("attribution", "unknown") for c in hits}}
                                  if reachability else {}),
                               "claim_ids": [c["id"] for c in hits], "suggestions": suggestions,
                               "observed_by_claim": {c["id"]: c["verdict"] for c in hits},
                               "reviewed_missing": reviewed_missing,
                               "status": "ambiguous" if ambiguous else "split" if len(hits) > 1 else
                               "matched" if hits else "missing" if reviewed_missing or not verdicts else "unaligned"})
    m = sum(counts[v] for v in positive_verdicts)
    expected_cases = [c for c in classification if c["expected"] is not None]
    measured_cases = [c for c in expected_cases if c["status"] not in ("unaligned", "ambiguous")]
    correct = sum(c["observed"] == [c["expected"]] for c in measured_cases)
    measured_positives = {c["bug"] for c in measured_cases} & positives
    # A complete empty artifact proves absence. On nonempty attempts, only an
    # explicit review can establish a miss when a case has no strong alignment.
    result = {"format": format or (pr_claims.FORMAT if reachability else pr_claims.LEGACY_FORMAT), "verdict_counts": counts, "raw_rows": len(raw),
            "distinct_claims": len(verdicts), "gold_entries": len(gold), "gold_real": len(positives),
            "gold_matched": sorted(matched), "gold_detected": sorted(detected),
            "recall": round(len(detected) / len(positives), 4) if positives and measured_positives == positives
            else None,
            "gold_positives_measured": len(measured_positives),
            "precision": round(numerator / m, 4) if any(evidence.values()) else None,
            "precision_numerator": numerator, "precision_denominator": m,
            **{f"{v}_with_grade_or_exact_gold": evidence[v] for v in positive_verdicts},
            **{f"{v}_without_grade_or_exact_gold": counts[v] - evidence[v] for v in positive_verdicts},
            "classification": classification, "classification_correct": correct if measured_cases else None,
            "classification_cases_measured": len(measured_cases),
            "classification_basis": "exact verdict labels on exact member or human-reviewed alignments; "
                                    "reviewed or empty-attempt misses are incorrect",
            "classification_accuracy": round(correct / len(expected_cases), 4)
            if expected_cases and len(measured_cases) == len(expected_cases) else None,
            "alignment_suggestions": proposals}


    if reachability:
        tested = [c for c in classification if c["test_established"]]
        raised = [c for c in tested if c["discovered"]]
        unresolved = [c for c in tested if c["status"] in ("unaligned", "ambiguous")]
        measured = [c for c in raised if not c["claims_with_missing_ballots"]]
        for c in tested:
            acceptable = {c["expected"]} | ({"unproven"} if c["expected"] == "not-real" else set())
            c["classification_pass"] = (set(c["observed"]) <= acceptable
                                        if c["discovered"] and not c["claims_with_missing_ballots"] else None)
        passed = sum(c["classification_pass"] is True for c in measured)
        result.update(
            verdict_semantics="reachability", test_established_cases=len(tested),
            discovered_test_established_cases=len(raised), unresolved_test_established_cases=len(unresolved),
            discovery_recall=round(len(raised) / len(tested), 4) if tested and not unresolved else None,
            classification_cases_measured=len(measured), classification_correct=passed if measured else None,
            classification_accuracy=round(passed / len(measured), 4) if measured else None,
            classification_basis="test-established cases with resolved discovery and complete ballots only; "
                                 "unproven is acceptable for not-real",
            real_attribution_counts={a: sum(c["verdict"] == "real" and c.get("attribution") == a
                                            for c in verdicts) for a in pr_claims.ATTRIBUTIONS})
    return result


def grade_claims(home, rdir, run, attempts, *, reachability=True):
    _, gold = project_gold(home, rdir, run, require_slug=True)
    records = {g["issue"]: g for g in sheet_records(rdir, validate_claim_annotations=True)}
    lines = [f"# Grading sheet: run {run['run_id']}, verify {','.join(attempts)}", "",
             'Grade each claim once: set "grade" to real | nit | wrong | mixed in grades.jsonl.',
             'Dispositions are for triage only; "disagree" does not set a grade or change metrics.',
             *(('Grade head reachability; attribution is advisory. Test-established labels govern classification, '
                'and undiscovered cases affect discovery reporting only.',) if reachability else
               ('Introduced and incomplete count toward historical attribution precision and recall.',)),
             '"Real" or "mixed" can count for precision without an alignment, but an exact or reviewed '
             'negative gold hit blocks that credit even in an overmerge. Nearby suggestions do not count as hits.',
             "Gold fields and alignment suggestions are proposals, not editable human judgments.",
             'For a reviewed alignment, check the member mechanism and consequence and set "bug" to the canonical slug.',
             'For a record still marked "gold:" in "graded_by", replace that marker with your name to confirm the '
             'human fields; clear any unconfirmed "bug" or "grade" first.',
             'To record a reviewed miss, check all claims and set "alignment_review" to "missing" on that '
             'attempt\'s gold case record. Leave it blank if unreviewed, even after rejecting a claim alignment. '
             'Conflicting strong matches remain ambiguous. Recall is by bug slug, not by case.', ""]
    label = expected_reachability if reachability else expected_verdict
    for attempt in attempts:
        verdicts, raw = claim_rows(rdir / "verify" / attempt, reachability=reachability)
        by_slug, proposed = propose_alignment(verdicts, raw, gold)
        for claim in verdicts:
            cid = claim["id"]
            key = claim_key(attempt, cid)
            hit = proposed[cid]
            entries = by_slug.get(hit["bug"], [])
            expected = {label(e) for e in entries}
            expected = next(iter(expected)) if len(expected) == 1 else None
            previous = records.get(key, {})
            rec = {"issue": key, "grade": "", "note": ""}
            rec.update(previous)
            if seeded_claim_record(rec):
                rec.setdefault("legacy_gold_seed", {
                    k: previous.get(k) for k in ("alignment", "gold_cases", "gold_expected_verdict")})
            rec.update({"actual_verdict": claim["verdict"], "gold_expected_verdict": expected,
                        "gold_bug": hit["bug"], "gold_grade": entries[0].get("grade") if entries else None,
                        "gold_cases": [e.get("case") or e["bug"] for e in entries], "alignment": hit,
                        "title": claim["title"], "members": claim["members"], "fallback": claim["fallback"]})
            if reachability:
                rec.update(actual_attribution=claim.get("attribution", "unknown"))
            records[key] = rec
            seeded = " (unconfirmed gold seed)" if seeded_claim_record(rec) else ""
            target = rec.get("expected_verdict") or expected
            if reachability:
                target = pr_claims.reachability_verdict(target)
            lines += [f"## {key}  grade: {rec['grade'] or '___'}{seeded}",
                      f"- {claim['verdict']} / expected {target or '?'}: {claim['title']}",
                      f"- Mechanism: {claim['mechanism']}",
                      f"- Consequence: {claim['consequence']}",
                      f"- Proposed member matches: {json.dumps(hit, sort_keys=True)}"]
            if reachability:
                lines.append(f"- Attribution (advisory): {rec['actual_attribution']}")
            lines.append("- Members:")
            for rid in claim["members"]:
                member = raw[rid]
                location = f"{member.get('file') or '?'}:{member.get('line', '?')}"
                text = f"  - {rid} at {location}: {member.get('title') or '(no title)'}"
                if member.get("claim"):
                    text += f". Evidence: {member['claim']}"
                lines.append(text)
            lines.append("")
        for entry in gold:
            key = gold_case_key(attempt, entry)
            rec = {"issue": key, "alignment_review": "", **records.get(key, {})}
            rec.update(gold_bug=entry["bug"], gold_expected_verdict=label(entry))
            if reachability:
                rec["test_established"] = entry.get("test_established") is True
            records[key] = rec
            titles = "; ".join(entry.get("titles") or []) or "(none)"
            locations = ", ".join(entry.get("locations") or []) or "(none)"
            lines += [f"## {key}: {rec['alignment_review'] or 'unreviewed'} (gold: {entry['bug']})",
                      f"- Expected verdict: {rec['gold_expected_verdict'] or '(unspecified)'}",
                      f"- Description: {entry.get('description') or '(none)'}",
                      f"- Titles: {titles}", f"- Locations: {locations}", ""]
        lines.append("")
    path = rdir / "grades.jsonl"
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=rdir, prefix=".grades-",
                                         delete=False) as fh:
            tmp = Path(fh.name)
            for key in sorted(records):
                fh.write(json.dumps(records[key]) + "\n")
        tmp.replace(path)
    except OSError as e:
        raise Fail(f"{path}: {e}") from e
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    (rdir / "grades.md").write_text("\n".join(lines))
    print(f"grade in: {rdir / 'grades.jsonl'}   (readable: {rdir / 'grades.md'})")


def require_complete_lite(rdir, vst=None):
    """Refuse incomplete lite runs, even before an attempt exists. Old layouts
    without top-level state keep their original artifact-based behavior."""
    if not (rdir / "state.json").exists():
        return
    state = pr_state.load_state(rdir)
    status = state.get("status")
    incomplete = ("lite-running", "lite-failed")
    if (status in incomplete
            or (status == "aborted" and state.get("aborted_from") in incomplete)
            or ((vst or {}).get("stage") == "lite" and status != "done")):
        raise Fail(f"run {rdir.name}: top-level status is {status!r}, not done; "
                   "lite is incomplete, and any verify artifacts are retained for inspection")


def compare_pr(home, runs, *, reachability=True) -> list[dict]:
    """One row per PR run, sorted by run id: the configuration it ran under, its
    recall and precision against the project's gold set, what it cost and what
    friction it recorded.

    Recall is gold bugs matched over the gold real bugs that pin the run's head
    (see `gold_for_head`); it is null, never 0, when no verdicts were written or
    the head pins no real gold bug: an unmeasured recall and a measured zero are
    different claims. Precision is the confirmed rows that matched gold or that a
    grading sheet called real, over the confirmed rows, and is null when nothing
    was confirmed. Both count a member of a bucket, never only the bucket's
    representative: a bucket can hold several distinct issues.

    Claim runs measure precision and recall for reachable head claims. Human grades can override
    precision and reject alignments. Discovery and classification for test-established cases use resolved
    alignment, and undiscovered cases do not count as classification misses.
    Evidence counts describe partial comparisons when ratios are unavailable.
    An incomplete lite run is refused, not returned as a metrics row.
    """
    rows = []
    for run_id in runs:
        rdir, run = home.load_run(run_id)
        require_complete_lite(rdir)
        vdir = latest_attempt(rdir)
        attempt = vdir.name if vdir is not None else None
        vst = verify_attempt_state(vdir) if vdir is not None else {}
        require_complete_lite(rdir, vst)
        use_reachability = reachability or vst.get("format") == pr_claims.FORMAT
        _, vrows, raw = (read_verify_attempt(vdir, vst, reachability=use_reachability)
                         if vdir is not None else ({}, [], {}))
        manifest = read_json_or_none(rdir / "packet" / "manifest.json", "the packet manifest")
        chain = graded_chain(rdir, attempt)
        friction, friction_untagged = friction_count(rdir, chain)
        is_claim = vst.get("format") in pr_claims.FORMATS
        name, gold = project_gold(home, rdir, run, require_slug=is_claim)
        spend = run_spend(rdir, manifest, chain, vst if is_claim else None)
        shared = {"run": run_id, "project": name, "mode": run.get("mode"),
                  "head": run.get("head"), "base": run.get("base"), "verify": attempt,
                  "review": chain.get("review"), "friction": friction, "friction_untagged": friction_untagged,
                  **spend}
        if is_claim:
            records = {g["issue"]: g for g in sheet_records(rdir, validate_claim_annotations=True)}
            rows.append({**shared, "config": config_label(manifest or {}, vst),
                         **claim_comparison(attempt, vrows, raw, gold, records,
                                            reachability=use_reachability, format=vst["format"])})
            continue
        positive_gold = [e for e in gold if "expected_verdict" not in e
                         or expected_verdict(e) in pr_claims.PR_VERDICTS]
        real = [e for e in positive_gold if str(e.get("grade") or "") in REAL_GRADES]
        real_slugs = {str(e.get("bug")) for e in real}
        grades = grades_by_issue(rdir)
        matched, confirmed, confirmed_real = set(), 0, 0
        for row in vrows:
            hits = [h for h in (member_gold(m, positive_gold) for m in row["members"]
                                if str(m.get("verdict") or "") in SHOWN_VERDICTS)
                    if h is not None]
            matched |= {str(h.get("bug")) for h in hits}
            if str(row.get("verdict") or "") == "confirmed":
                confirmed += 1
                if hits or grades.get(str(row.get("key") or ""), "") in REAL_GRADES:
                    confirmed_real += 1
        rows.append({**shared, "format": "legacy",
                     "config": config_label(manifest) if manifest is not None else None,
                     "gold_entries": len(gold), "gold_real": len(real), "gold_matched": sorted(matched),
                     "recall": round(len(matched & real_slugs) / len(real), 4) if real and vrows else None,
                     "confirmed_rows": confirmed,
                     "precision": round(confirmed_real / confirmed, 4) if confirmed else None})
    rows.sort(key=lambda r: r["run"])
    return rows


def promote(home, args):
    rdir, run = home.load_run(args.run)
    if args.stage != "map":
        raise Fail("only map promotion exists so far")
    src = rdir / "map" / args.attempt
    if src.is_dir() and not (src / "map.json").exists():
        cands = sorted(src.glob("mapper-*/map.json"))
        if len(cands) != 1:
            raise Fail(f"{src} has {len(cands)} mapper maps; name one, e.g. {args.attempt}/mapper-1")
        src = cands[0].parent
    src_map = src / "map.json"
    if not src_map.exists():
        raise Fail(f"{src_map} not found")
    doc = json.loads(src_map.read_text())
    problems = validate_map(doc, run)
    if problems and not args.force:
        raise Fail(f"{len(problems)} validation problems (see {src / 'validation.txt'}); --force to promote anyway")
    final = rdir / "map" / "final.json"
    if final.exists():
        final.rename(final.with_name(f"final.{datetime.datetime.now():%Y%m%d-%H%M%S}.json"))
    doc["_promoted_from"] = str(src.relative_to(rdir))
    final.write_text(json.dumps(doc, indent=2) + "\n")
    print(f"promoted {src.relative_to(rdir)} -> map/final.json; hand-edit freely")


def status(home, args):
    rdir, run = home.load_run(args.run)
    ts = run["target_state"]
    # Runs before the split recorded the sandbox build as rafiki_commit.
    daemon = run.get("daemon") or {"target": "sandbox", "version": run.get("rafiki_commit", "?")[:12]}
    print(f"run {run['run_id']}: {run['project']['name']} @ {ts['commit'][:12]}; "
          f"rafiki {daemon['target']} {daemon.get('version', '?')}")
    for stage in ("map", "find", "verify"):
        sdir = rdir / stage
        if not sdir.exists():
            continue
        for a in sorted(p for p in sdir.iterdir() if p.is_dir() and p.name.isdigit()):
            kids = [json.loads(c.read_text()) for c in a.glob("**/child.json")]
            errs = len(list(a.glob("**/parse-error.txt")))
            cost = sum(k.get("cost_usd") or 0 for k in kids)
            print(f"  {stage}/{a.name}: {len(kids)} children, ${cost:.4f}, {errs} parse failures")
        final = sdir / "final.json"
        if final.exists():
            print(f"  {stage}: promoted from {json.loads(final.read_text()).get('_promoted_from')}")
