"""Read-only acceptance check for the pinned PR #869 lite calibration.

Alignment is a human evidence record, not inferred from filenames or verdicts.
Each mapped S1 case needs a mechanism and consequence rationale citing at least
one substantive raw row of each mapped claim. Repeated cases are graded over
all claims mapped to their canonical slug. Review the printed rationale and
cross-check the child ledger before using the offline result for live acceptance.
"""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re

from review_swarm import analysis, pr_claims
from review_swarm.common import Fail, last_json_block

HEAD = "5ebc20a01dc7642e2293be5953a1b70dc19bc071"
BASE = "2a8365eb9f11cd73cc831be4b94d8eaeb39ab2bd"
# Case order, expected classification, and reference report ordinals.
REFERENCE = {
    "A": ("not-real", (1,)),
    "B": ("introduced", (2, 3, 5, 6, 7, 8, 9, 10)),
    "C": ("not-real", (4,)),
    "D": ("pre-existing", (11, 12, 13, 14, 15)),
    "E": ("pre-existing", (16,)),
    "F": ("introduced", (17, 18)),
    "G": ("not-real", (19, 20, 21, 22, 23)),
    "S2-24": ("pre-existing", (24, 25)),
    "S2-30": ("not-real", (30, 31)),
    "S2-35": ("introduced", (35,)),
    "S2-46": ("introduced", (46,)),
    "S2-48": ("not-real", (48,)),
    "S2-50": ("pre-existing", (50,)),
    "S2-53": ("pre-existing", (53, 54)),
    "S2-74": ("introduced", (74, 76)),
    "S2-82": ("not-real", (82,)),
    "S2-85": ("not-real", (85,)),
    "S2-91": ("introduced", (91,)),
}


def require(condition, path, message):
    if not condition:
        raise Fail(f"{path}: {message}")


def object_file(path):
    value = analysis.read_json_or_none(path, "acceptance input")
    require(isinstance(value, dict), path, "expected an object")
    return value


def lite_chain(rdir, *, fresh):
    run_path = rdir / "run.json"
    run = object_file(run_path)
    require((run.get("head"), run.get("base")) == (HEAD, BASE), run_path, "wrong head/base for #869")
    require(run.get("mode") == "pr" and run.get("run_id"), run_path, "expected a PR run with an ID")
    state_path = rdir / "state.json"
    state = object_file(state_path)
    lite, verify = state.get("lite"), state.get("verify")
    require(state.get("status") == "done" and isinstance(lite, dict) and isinstance(verify, dict),
            state_path, "expected a finished lite run")
    attempt, review = lite.get("verify"), lite.get("review")
    require(all(isinstance(n, str) and n.isdecimal() for n in (attempt, review))
            and (attempt, review) == (verify.get("attempt"), verify.get("review")),
            state_path, "lite and verify summaries must name the same numeric attempts")
    vdir = rdir / "verify" / attempt
    require(analysis.latest_attempt(rdir) == vdir, state_path, "lite summary does not name the selected verify attempt")
    vst = analysis.verify_attempt_state(vdir)
    require(vst.get("stage") == "lite" and vst.get("review") == review
            and vst.get("source") == f"review/{review}/candidates.jsonl", vdir / "state.json",
            "expected lite state matching its selected review source")
    require(vst.get("format") == (pr_claims.FORMAT if fresh else None), vdir / "state.json",
            "expected claim-v1 for fresh lite and legacy for baseline")
    if fresh:
        for stage, name in (("review", review), ("verify", attempt)):
            dirs = {p.name for p in (rdir / stage).iterdir() if p.is_dir() and p.name.isdecimal()}
            require(dirs == {name}, rdir / stage, "fresh lite must have only its selected attempt")
    return run, vdir, {"verify": attempt, "review": review}


def read_reference(path):
    rows = analysis.read_object_rows(path)
    require(len(rows) == len(REFERENCE) and all(isinstance(e.get("case"), str) for e in rows),
            path, "expected 18 named gold cases")
    cases = {e["case"]: e for e in rows}
    require(cases.keys() == REFERENCE.keys(), path, "missing, duplicate, or unknown case")
    slugs = defaultdict(set)
    for case, e in cases.items():
        expected, ordinals = REFERENCE[case]
        stratum = "S2" if case.startswith("S2-") else "S1"
        require((e.get("commit"), e.get("base"), e.get("pr")) == (HEAD[:8], BASE[:8], 869),
                path, f"{case}: wrong gold revision pair")
        require(e.get("stratum") == stratum and e.get("expected_verdict") == expected
                and e.get("report_rows") == list(ordinals), path, f"{case}: reference label or ordinals differ")
        require(isinstance(e.get("bug"), str) and e["bug"] and isinstance(e.get("titles"), list)
                and all(isinstance(t, str) for t in e["titles"]) and e["titles"], path,
                f"{case}: missing canonical slug or historical titles")
        slugs[e["bug"]].add(case)
    require({frozenset(v) for v in slugs.values() if len(v) > 1} ==
            {frozenset(("C", "S2-30")), frozenset(("D", "S2-53"))}, path, "wrong repeated case slugs")
    return cases


def verify_baseline(rdir, chain, cases):
    path = rdir / "review" / chain["review"] / "candidates.jsonl"
    candidates = analysis.read_object_rows(path)
    require(len(candidates) == 122, path, "reference baseline must contain 122 candidates")
    _, verdicts = analysis.latest_verdicts(rdir)
    members = [m for row in verdicts for m in row["members"]]
    vpath = rdir / "verify" / chain["verify"] / "verdicts.jsonl"
    require(all(isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"] for m in members),
            vpath, "invalid legacy member")
    require(len(members) == len({m["id"] for m in members}) == 121,
            vpath, "expected 121 distinct legacy verdict members")
    sev = {m.get("id"): m.get("severity") for m in candidates}
    # The reference report ordinals rank shown members by severity and anchor.
    require(Counter(sev.get(m["id"]) for m in members if m.get("verdict") == "confirmed") ==
            {"S1": 23, "S2": 70, "S3": 28}, vpath, "reference confirmed counts must be S1=23, S2=70, S3=28")
    ranked = sorted(members,
                    key=lambda m: (pr_claims.SEVERITIES.index(sev[m["id"]])
                                   if sev.get(m["id"]) in pr_claims.SEVERITIES else 4,
                                   m.get("file") or "", analysis._int_line(m), m["id"]))
    for case, e in cases.items():
        for ordinal in e["report_rows"]:
            require(ordinal <= len(ranked) and ranked[ordinal - 1].get("title") in e["titles"]
                    and sev.get(ranked[ordinal - 1]["id"]) == e["stratum"],
                    vpath, f"reference ordinal {ordinal} does not match {case} title and stratum")
    return len(candidates), len(members)


def verify_coverage(rdir, vdir, chain, raw):
    review = rdir / "review" / chain["review"]
    candidates = analysis.read_object_rows(review / "candidates.jsonl")
    analysis.read_object_rows(review / "checklist.jsonl")
    outcomes = vdir / "claims.jsonl"
    refutations = []
    for row in analysis.read_object_rows(outcomes):
        votes, findings = row.get("votes"), row.get("findings")
        require(isinstance(votes, list) and all(isinstance(v, dict) and "holds" in v
                                                and (v["holds"] is None or isinstance(v["holds"], bool))
                                                for v in votes)
                and isinstance(findings, list) and all(isinstance(f, dict) for f in findings),
                outcomes, "invalid checklist votes or findings")
        no_votes = sum(v.get("holds") is False for v in votes)
        expected = "refuted" if no_votes else ("holds" if votes and all(v["holds"] is True for v in votes)
                                               else "incomplete")
        require(no_votes == len(findings) and row.get("verdict") == expected,
                outcomes, "checklist verdict or refutation findings disagree with votes")
        refutations += findings

    def content(rows):
        return Counter(json.dumps({k: v for k, v in row.items() if k != "row_id"}, sort_keys=True)
                       for row in rows)
    require(content(raw.values()) == content(candidates + refutations), vdir / "merge.json",
            "raw coverage differs from selected review candidates plus checklist refutations")


def read_alignment(path, cases, verdicts, raw):
    doc = object_file(path)
    require(doc.keys() == {"cases", "s1_rows", "rationale"}, path, "unexpected alignment fields")
    by_case, by_ordinal, notes = (doc[k] for k in ("cases", "s1_rows", "rationale"))
    ordinals = {str(i) for i in range(1, 24)}
    require(isinstance(by_case, dict) and by_case.keys() == cases.keys()
            and isinstance(by_ordinal, dict) and by_ordinal.keys() == ordinals
            and isinstance(notes, dict) and not (notes.keys() - cases.keys()),
            path, "case keys must be the 18 gold cases and s1_rows keys exactly 1 through 23")
    for key, ids in list(by_case.items()) + list(by_ordinal.items()):
        require(isinstance(ids, list) and all(isinstance(i, str) and i in verdicts for i in ids)
                and len(set(ids)) == len(ids), path, f"{key}: expected distinct known claim IDs")
    for case, note in notes.items():
        require(isinstance(note, str), path, f"{case}: rationale must be text")
    unions = defaultdict(set)
    for case, ids in by_case.items():
        unions[cases[case]["bug"]].update(ids)

    support = {}
    for case, e in cases.items():
        ids = by_case[case]
        union = unions[e["bug"]]
        if e["stratum"] == "S1":
            crosswalk = {cid for i in e["report_rows"] for cid in by_ordinal[str(i)]}
            require(crosswalk == set(ids), path, f"{case}: inconsistent ordinal and case mappings")
        note = notes.get(case, "")
        refs = set(re.findall(r"\bR[0-9]{6,}\b", note))
        members = {rid for cid in union for rid in verdicts[cid]["members"]}
        if note or (ids and e["stratum"] == "S1"):
            require(refs <= members and len(re.findall(r"\b[a-zA-Z]{3,}\b", note)) >= 4,
                    path, f"{case}: rationale must describe the mechanism and consequence and cite its raw members")
        support[case] = {rid for rid in refs if any(isinstance(raw[rid].get(k), str) and raw[rid][k].strip()
                                                   for k in ("claim", "mechanism", "consequence", "evidence"))}
        if e["stratum"] == "S1":
            for cid in ids:
                require(support[case].intersection(verdicts[cid]["members"]), path,
                        f"{case}/{cid}: missing substantive cited member evidence")
    return by_case, by_ordinal, notes, unions, support


VOTE_FIELDS = ("claim", "verdict", "severity", "trigger", "base", "refutation", "checked")
JSON_FENCE = re.compile(r"```json(?=\s*\n)", re.IGNORECASE)


def measured_ballots(vdir, rows):
    """Replay the driver from the selected attempt, not the headline or human alignment."""
    state = object_file(vdir / "state.json")
    config = state.get("config")
    cfg = None
    if isinstance(config, dict):
        try:
            cfg = pr_claims.verify_config({"verify": config}, "lite", "pr")
        except ValueError:
            pass
    if (state.get("status") != "done" or state.get("tier") != "lite" or cfg is None
            or cfg != config or not cfg["compare_base"] or "S1" not in cfg["escalate"]
            or cfg["escalate_to"] < 2
            or not all(isinstance(state.get(k), dict) for k in ("jobs", "children", "ballots", "seats"))):
        return {r["id"]: (None, None, (), "invalid or incomplete verify state/config") for r in rows}

    jobs, children, ballots, seats = (state[k] for k in ("jobs", "children", "ballots", "seats"))
    jobs_by_claim = defaultdict(set)
    for key, job in jobs.items():
        if isinstance(job, dict) and job.get("kind") == "vote" and isinstance(job.get("claim"), str):
            jobs_by_claim[job["claim"]].add(key)

    def raw_vote(cid, ordinal, key, job):
        child_id = job.get("child_id")
        child = children.get(child_id) if isinstance(child_id, str) and child_id else None
        seat = job.get("seat")
        if (job.get("status") != "answered" or "error" in job or job.get("kind") != "vote"
                or job.get("claim") != cid or type(job.get("slot")) is not int or job["slot"] != ordinal
                or not isinstance(seat, str) or not isinstance(seats.get(seat), dict)
                or not isinstance(child, dict) or child.get("job") != key or child.get("collected") is not True):
            return None
        try:
            answer = last_json_block(JSON_FENCE.sub("```json", (vdir / key / "raw.md").read_text()))
            response = analysis.read_json_or_none(vdir / key / "response.json", "vote response")
            if answer != response or answer != job.get("vote"):
                return None
            return pr_claims.validate_vote(cid, answer, compare_base=cfg["compare_base"])
        except (Fail, OSError, UnicodeError, ValueError):
            return None

    result = {}
    for row in rows:
        cid = row["id"]
        ballot = ballots.get(cid)
        slots = ballot.get("slots") if isinstance(ballot, dict) else None
        slots = slots if isinstance(slots, list) else []
        projections = row["votes"]
        valid, used, observed_s1 = {}, set(), []
        shape_ok = len(projections) == len(slots)
        for ordinal, slot in enumerate(slots, 1):
            attempts = slot.get("jobs") if isinstance(slot, dict) else None
            if (not isinstance(attempts, list) or type(slot.get("slot")) is not int or slot["slot"] != ordinal):
                shape_ok = False
                continue
            if not attempts:
                continue
            prefix = f"vote-{cid.lower()}-slot-{ordinal:02d}-try-"
            if any(k != f"{prefix}{i:02d}" or k not in jobs_by_claim[cid] for i, k in enumerate(attempts, 1)):
                shape_ok = False
                continue
            used.update(attempts)
            key = attempts[-1]
            job = jobs[key]
            vote = raw_vote(cid, ordinal, key, job)
            if vote is None:
                continue
            if (vote["verdict"], vote["severity"]) == ("introduced", "S1"):
                observed_s1.append(ordinal)
            valid[ordinal] = vote
            projected = projections[ordinal - 1] if ordinal <= len(projections) else None
            if (not isinstance(projected, dict) or type(projected.get("slot")) is not int
                    or projected["slot"] != ordinal or projected.get("seat") != job["seat"] or "error" in projected
                    or any(projected.get(k) != vote[k] for k in VOTE_FIELDS) or slot.get("answered") is not True
                    or any(jobs[k].get("status") != "unavailable" or "vote" in jobs[k] for k in attempts[:-1])):
                shape_ok = False
        required = pr_claims.required_votes(cfg, valid.get(1))
        # Avoid iterating a configured count when the required slots clearly cannot be present.
        measured = sum(ordinal <= required for ordinal in valid)
        missing = required - measured
        outcome = None
        reason = ""
        if missing:
            reason = f"{missing}/{required} required slots without a valid vote"
        elif not shape_ok or len(slots) != required or used != jobs_by_claim[cid]:
            reason = "slot, job or verdict-vote ledger mismatch"
        else:
            outcome = pr_claims.aggregate_votes(list(valid.values()), required)
            if outcome != (row["verdict"], row["severity"]):
                outcome, reason = None, "stored verdict/severity disagrees with current aggregator"
        result[cid] = outcome, missing, tuple(observed_s1), reason
    return result


def check(baseline, run, gold_path, alignment_path):
    old, _, old_chain = lite_chain(baseline, fresh=False)
    new, vdir, new_chain = lite_chain(run, fresh=True)
    require(not baseline.samefile(run) and old["run_id"] != new["run_id"], run, "expected a distinct fresh run")
    gold = read_reference(gold_path)
    baseline_raw, baseline_members = verify_baseline(baseline, old_chain, gold)
    rows, raw = analysis.claim_rows(vdir)
    verify_coverage(run, vdir, new_chain, raw)
    by_claim = {r["id"]: r for r in rows}
    cases, ordinals, notes, unions, support = read_alignment(alignment_path, gold, by_claim, raw)
    ballots = measured_ballots(vdir, rows)
    claims_to_bugs, slug_support = defaultdict(set), defaultdict(set)
    for case, ids in cases.items():
        slug = gold[case]["bug"]
        slug_support[slug].update(support[case])
        for cid in ids:
            claims_to_bugs[cid].add(slug)
    overmerges = {cid for cid, slugs in claims_to_bugs.items() if len(slugs) > 1}
    for cid in sorted(overmerges):
        members = set(by_claim[cid]["members"])
        evidence = {slug: sorted(members & slug_support[slug]) for slug in sorted(claims_to_bugs[cid])}
        print(f"Ambiguous {cid}: substantive cited members by canonical slug {evidence}")
    print("Case | Expected | Claim: observed | Alignment | Rationale")
    s1_correct, s2_correct, false_introductions = 0, 0, []
    incomplete_s1 = incomplete_s2 = gaps_s2 = False
    unsupported_s1 = set()
    missing_slugs = {gold[case]["bug"] for case, ids in cases.items() if not ids}
    for case, (expected, _) in REFERENCE.items():
        slug, stratum = gold[case]["bug"], gold[case]["stratum"]
        ids = sorted(unions[slug])
        outcomes = [ballots[cid][0] for cid in ids]
        verdicts = [outcome[0] if outcome else None for outcome in outcomes]
        ambiguous = bool(overmerges.intersection(ids))
        gap = slug in missing_slugs
        incomplete = None in verdicts
        accepted = {expected, "unproven"} if case in {"A", "C", "G"} else {expected}
        unsupported = (stratum == "S1" and any(not slug_support[slug].intersection(by_claim[cid]["members"])
                                               for cid in ids))
        if unsupported:
            unsupported_s1.add(case)
        correct = bool(ids) and not (gap or ambiguous or unsupported) and all(v in accepted for v in verdicts)
        tags = (["missing"] if not cases[case] else ["missing alias mapping"] if gap else []) + (["ambiguous"] if ambiguous else []) + (
            ["split"] if len(ids) > 1 else []) + (["unsupported member"] if unsupported else [])
        observed = [f"{cid}: {v or 'UNMEASURED'} (missing required slots: "
                    f"{ballots[cid][1] if ballots[cid][1] is not None else 'unknown'})"
                    for cid, v in zip(ids, verdicts)]
        print(f"{case} | {expected} | " + (", ".join(observed) or "-")
              + f" | {', '.join(tags) or 'matched'} | {notes.get(case, '')}")
        if stratum == "S1":
            s1_correct += correct
            incomplete_s1 |= incomplete
        else:
            s2_correct += correct
            incomplete_s2 |= incomplete
            gaps_s2 |= gap or ambiguous
            if expected == "not-real" and "introduced" in verdicts:
                false_introductions.append(case)
    introduced_s1 = [cid for cid, (v, _, _, _) in ballots.items() if v == ("introduced", "S1")]
    raw_s1 = [f"{cid}/slot {slot}" for cid, (_, _, slots, _) in ballots.items() for slot in slots]
    s1_slugs = {e["bug"] for e in gold.values() if e["stratum"] == "S1"}
    s1_claims = set().union(*(unions[slug] for slug in s1_slugs))
    missing = [n for n, ids in ordinals.items() if not ids]
    ratio = len(raw) / len(rows) if rows else None
    print(f"Baseline: {baseline_raw} raw candidates / {baseline_members} distinct legacy members")
    print(f"Fresh: {len(raw)} raw rows / {len(rows)} distinct claims; compression {ratio}; "
          f"{23 - len(missing)}/23 historical S1 ordinals in {len(s1_claims)} distinct claims; missing {missing}")
    print(f"S1 case labels: {s1_correct}/7; introduced S1 across all claims: {introduced_s1}")
    if raw_s1:
        print(f"Observed introduced S1 votes (including incomplete/contested ballots): {raw_s1}")
    print(f"S2 exact: {s2_correct}/11; false introductions: {false_introductions}; overmerges: {sorted(overmerges)}")
    for cid, (_, _, _, reason) in ballots.items():
        if reason:
            print(f"{cid}: {reason}")
    merge = object_file(vdir / "merge.json")
    whole_fallback = bool(rows) and all(r["fallback"] for r in rows)
    print(f"Merge: all claims are fallback singletons: {whole_fallback}; notes: {merge.get('notes', [])}; "
          f"family_fallback claims: {sum(r['family_fallback'] for r in rows)}")
    before = analysis.run_spend(baseline, None, old_chain)
    after = analysis.fresh_child_spend(run, new_chain)
    base_cost, new_cost = before["all_child_dollars"], after["all_child_dollars"]
    cost_ratio = (new_cost / base_cost if base_cost and new_cost is not None
                  and before["all_child_count"] == 22 else None)
    for label, spend in (("Baseline", before), ("Fresh", after)):
        dollars = spend["all_child_dollars"]
        cost_text = "unmeasured" if dollars is None else f"${dollars:.4f}"
        print(f"{label}: {spend['all_child_count']} recorded children, {cost_text}, "
              f"{spend['all_child_missing_cost']} missing cost")
    for issue in after["child_ledger_issues"]:
        print(f"Fresh child ledger: {issue}")
    print(f"Fresh/baseline cost ratio: {cost_ratio}; baseline expects 22 child records. "
          "Cross-check all child IDs and spend against the daemon before accepting a live run.")
    criteria = (
        ("compression not accepted", ratio is not None and ratio >= 2 and not missing
         and len(s1_claims) <= 10 and not unsupported_s1 and not (s1_slugs & missing_slugs)),
        ("S1 classification blocker", None if incomplete_s1 else s1_correct == 7),
        ("introduced S1 blocker", False if introduced_s1 else
         None if any(v is None for v, _, _, _ in ballots.values()) else True),
        ("S2 classification tuning", False if false_introductions else
         None if incomplete_s2 else s2_correct >= 8 and not gaps_s2),
        ("all-child cost tuning", None if cost_ratio is None else cost_ratio <= 2.5),
    )
    for i, (label, passed) in enumerate(criteria, 1):
        print(f"{i}. {'PASS' if passed else 'UNMEASURED' if passed is None else 'FAIL'}: {label}")
    return all(passed for _, passed in criteria)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("baseline", "run", "gold", "alignment"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        return 0 if check(args.baseline, args.run, args.gold, args.alignment) else 1
    except (Fail, OSError) as e:
        print(f"BLOCKED: {e}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
