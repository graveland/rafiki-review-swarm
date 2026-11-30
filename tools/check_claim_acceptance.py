"""Read-only acceptance check for the pinned PR #869 lite calibration.

Alignment is a human evidence record, not inferred from filenames or verdicts.
Each mapped historical S1 case needs a mechanism and consequence rationale citing at least
one substantive raw row of each mapped claim. Repeated cases are graded over
all claims mapped to their canonical slug. Review the printed rationale and
cross-check the recorded child IDs and spend before using the offline result for live acceptance.
"""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re

from review_swarm import analysis, pr_claims
from review_swarm.common import Fail

HEAD = "5ebc20a01dc7642e2293be5953a1b70dc19bc071"
BASE = "2a8365eb9f11cd73cc831be4b94d8eaeb39ab2bd"
# Pinned reachability labels and reference report ordinals. Attribution is advisory.
REFERENCE = {
    "A": ("not-real", (1,)),
    "B": ("real", (2, 3, 5, 6, 7, 8, 9, 10)),
    "C": ("real", (4,)),
    "D": ("real", (11, 12, 13, 14, 15)),
    "E": ("real", (16,)),
    "F": ("real", (17, 18)),
    "G": ("not-real", (19, 20, 21, 22, 23)),
    "S2-24": ("real", (24, 25)),
    "S2-30": ("real", (30, 31)),
    "S2-35": ("real", (35,)),
    "S2-46": ("real", (46,)),
    "S2-48": ("not-real", (48,)),
    "S2-50": ("real", (50,)),
    "S2-53": ("real", (53, 54)),
    "S2-74": ("real", (74, 76)),
    "S2-82": ("not-real", (82,)),
    "S2-85": ("not-real", (85,)),
    "S2-91": ("real", (91,)),
}

TEST_ESTABLISHED = frozenset({"A", "C", "G", "S2-30", "S2-46", "S2-74"})
HISTORICAL_REAL = frozenset({"introduced", "incomplete", "pre-existing"})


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
    require(vst.get("format") in (("claim-v1", "claim-v2") if fresh else (None,)),
            vdir / "state.json", "expected a claim-format lite run and a legacy baseline")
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
        require(e.get("stratum") == stratum and e.get("expected_reachability") == expected
                and e.get("report_rows") == list(ordinals), path, f"{case}: reference label or ordinals differ")
        established = case in TEST_ESTABLISHED
        require(e.get("test_established") is established, path, f"{case}: wrong test-established marker")
        if established or case in {"B", "F"}:
            evidence = e.get("reproduced")
            require(isinstance(evidence, list) and evidence and all(
                isinstance(item, dict) and text(item.get("test")) and text(item.get("outcome"))
                for item in evidence), path, f"{case}: missing executed test evidence")
        if case in {"C", "S2-30"}:
            require(e.get("expected_attribution") == "pre-existing" and e.get("expected_severities") == ["S3"],
                    path, f"{case}: expected S3 with advisory pre-existing attribution")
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

    # Only the legacy flat layout stores engine metadata inside the candidate.
    merge = object_file(vdir / "merge.json")
    flat_ids = {row["row_id"] for row in merge["rows"] if "id" in row}
    originals = ({k: v for k, v in row.items() if k != "row_id"} if rid in flat_ids else row
                 for rid, row in raw.items())

    def content(rows):
        return Counter(json.dumps(row, sort_keys=True) for row in rows)
    require(content(originals) == content(candidates + refutations), vdir / "merge.json",
            "raw coverage differs from selected review candidates plus checklist refutations")


def read_alignment(path, cases, verdicts, raw):
    doc = object_file(path)
    require({"cases", "s1_rows", "rationale"} <= doc.keys()
            and not (doc.keys() - {"cases", "s1_rows", "rationale", "ambiguous_cases"}),
            path, "unexpected alignment fields")
    by_case, by_ordinal, notes = (doc[k] for k in ("cases", "s1_rows", "rationale"))
    ambiguous = doc.get("ambiguous_cases", [])
    require(isinstance(ambiguous, list) and all(isinstance(c, str) and c in cases for c in ambiguous)
            and len(set(ambiguous)) == len(ambiguous), path, "ambiguous_cases must list distinct known cases")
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
    for case, e in cases.items():
        ids = by_case[case]
        if e["stratum"] != "S1":
            continue
        crosswalk = {cid for i in e["report_rows"] for cid in by_ordinal[str(i)]}
        require(crosswalk == set(ids), path, f"{case}: inconsistent ordinal and case mappings")
        if not ids:
            continue
        note = notes.get(case, "")
        refs = set(re.findall(r"\bR[0-9]{6,}\b", note))
        members = {rid for cid in ids for rid in verdicts[cid]["members"]}
        require(refs <= members and len(re.findall(r"\b[a-zA-Z]{3,}\b", note)) >= 4,
                path, f"{case}: rationale must describe the mechanism and consequence and cite its raw members")
        for cid in ids:
            supported = any(rid in refs and any(isinstance(raw[rid].get(k), str) and raw[rid][k].strip()
                                               for k in ("claim", "mechanism", "consequence", "evidence"))
                            for rid in verdicts[cid]["members"])
            require(supported, path, f"{case}/{cid}: missing substantive cited member evidence")
    require(all(by_case[case] for case in ambiguous), path, "ambiguous cases must have mapped claims")
    return by_case, by_ordinal, notes, ambiguous


def text(value):
    return isinstance(value, str) and bool(value.strip())


def recorded_verdict(row, cfg, path, *, format):
    """Measure unique required slots from published votes, never job artifacts."""
    historical = format == "claim-v1"
    by_slot = defaultdict(list)
    for vote in row["votes"]:
        slot = vote.get("slot") if isinstance(vote, dict) else None
        if type(slot) is int and slot >= 1:
            by_slot[slot].append(vote)
    votes = {}
    for slot, entries in by_slot.items():
        if len(entries) != 1 or "error" in entries[0]:
            continue
        try:
            votes[slot] = pr_claims.validate_vote(row["id"], entries[0], compare_base=cfg["compare_base"],
                                                  format=format)
        except ValueError:
            continue
    first = votes.get(1)
    if historical:
        required = cfg["per_claim"]
        if first and first["verdict"] in {"introduced", "incomplete"} and first["severity"] in cfg["escalate"]:
            required = max(required, cfg["escalate_to"])
    else:
        required = pr_claims.required_votes(cfg, first)
    valid = [votes[slot] for slot in range(1, required + 1) if slot in votes]
    missing = required - len(valid)
    if missing:
        return None, missing
    saved = pr_claims.aggregate_votes(valid, required)
    measured = (pr_claims.aggregate_votes([
        dict(v, verdict=pr_claims.reachability_verdict(v["verdict"])) for v in valid
    ], required) if historical else saved)
    require(saved == (row["verdict"], row["severity"]), path,
            f"{row['id']}: aggregate disagrees with recorded votes")
    return measured, 0


def case_status(ids, ballots, ambiguous, expected):
    if not ids:
        return "MISSING"
    accepted = {"not-real", "unproven"} if expected == "not-real" else {"real"}
    uncertain = False
    for cid in ids:
        outcome, _ = ballots[cid]
        if cid in ambiguous or outcome is None or outcome[0] == "contested":
            uncertain = True
        elif outcome[0] not in accepted:
            return "FAIL"
    return "UNMEASURED" if uncertain else "PASS"


def check(baseline, run, gold_path, alignment_path):
    old, _, old_chain = lite_chain(baseline, fresh=False)
    new, vdir, new_chain = lite_chain(run, fresh=True)
    require(not baseline.samefile(run) and old["run_id"] != new["run_id"], run, "expected a distinct fresh run")
    gold = read_reference(gold_path)
    baseline_raw, baseline_members = verify_baseline(baseline, old_chain, gold)
    rows, raw = analysis.claim_rows(vdir)
    verify_coverage(run, vdir, new_chain, raw)
    by_claim = {r["id"]: r for r in rows}
    cases, ordinals, notes, ambiguous_cases = read_alignment(alignment_path, gold, by_claim, raw)
    state = object_file(vdir / "state.json")
    try:
        cfg = pr_claims.verify_config({"verify": state["config"]}, "lite", "pr")
    except ValueError as exc:
        raise Fail(f"{vdir / 'state.json'}: {exc}") from exc
    historical = state["format"] == "claim-v1"
    if historical:
        print("Historical reachability projection from claim-v1 ballots; production preconditions not re-verified.")
    ballots = {r["id"]: recorded_verdict(r, cfg, vdir / "verdicts.jsonl", format=state["format"]) for r in rows}
    unions, claims_to_bugs = defaultdict(set), defaultdict(set)
    for case, ids in cases.items():
        slug = gold[case]["bug"]
        unions[slug].update(ids)
        for cid in ids:
            claims_to_bugs[cid].add(slug)
    overmerges = ({cid for cid, slugs in claims_to_bugs.items() if len(slugs) > 1}
                  | {cid for case in ambiguous_cases for cid in cases[case]})
    print("Case | Expected (advisory attribution) | Claim: observed | Alignment | Criterion 2 | Rationale")
    scored = {}
    for case, (expected, _) in REFERENCE.items():
        slug = gold[case]["bug"]
        ids = sorted(unions[slug])
        tags = (["missing"] if not ids else []) + (["ambiguous"] if overmerges.intersection(ids) else []) + (
            ["split"] if len(ids) > 1 else [])
        status = case_status(ids, ballots, overmerges, expected)
        if case in TEST_ESTABLISHED:
            scored[slug] = status
        observed = []
        for cid in ids:
            outcome, missing_slots = ballots[cid]
            attribution = by_claim[cid].get("attribution")
            if historical and outcome and outcome[0] == "real":
                prior = by_claim[cid]["verdict"]
                attribution = prior if prior in HISTORICAL_REAL else "unknown"
            observed.append(f"{cid}: {outcome[0] if outcome else 'UNMEASURED'} "
                            f"(missing required slots: {missing_slots})"
                            + (f" [{attribution}]" if attribution else ""))
        expected_attribution = gold[case].get("expected_attribution")
        advisory = f" ({expected_attribution})" if expected_attribution else ""
        gate = status if case in TEST_ESTABLISHED else "report only"
        if gate == "report only" and gold[case].get("reproduced"):
            tests = ", ".join(item["test"] for item in gold[case]["reproduced"])
            gate += f" (executed tests: {tests})"
        print(f"{case} | {expected}{advisory} | " + (", ".join(observed) or "-")
              + f" | {', '.join(tags) or 'matched'} | {gate}"
              + f" | {notes.get(case, '')}")
    real_s1 = [cid for cid, (outcome, _) in ballots.items() if outcome == ("real", "S1")]
    historical_severity_limited = historical and any(
        isinstance(v, dict) and v.get("verdict") == "pre-existing" and "error" not in v
        for row in rows for v in row["votes"])
    if historical_severity_limited:
        print("Historical pre-existing votes were capped below S1; reachability severity cannot be reconstructed.")
    s1_claims = {cid for ids in ordinals.values() for cid in ids}
    missing = [n for n, ids in ordinals.items() if not ids]
    ratio = len(raw) / len(rows) if rows else None
    print(f"Baseline: {baseline_raw} raw candidates / {baseline_members} distinct legacy members")
    print(f"Fresh: {len(raw)} raw rows / {len(rows)} distinct claims; compression {ratio}; "
          f"{23 - len(missing)}/23 historical S1 ordinals in {len(s1_claims)} distinct claims; missing {missing}")
    print(f"Real S1 across all claims: {real_s1}; overmerges: {sorted(overmerges)}")
    for cid, (outcome, missing_slots) in ballots.items():
        if cid not in claims_to_bugs:
            verdict = outcome[0] if outcome else "UNMEASURED"
            print(f"Unmapped {cid}: {verdict} (missing required slots: {missing_slots})")
    merge = object_file(vdir / "merge.json")
    print(f"Merge-fallback claims: {sum(r['fallback'] for r in rows)}; notes: {merge['notes']}; "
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
    for issue in after["child_cost_issues"]:
        print(f"Fresh child cost: {issue}")
    print(f"Fresh/baseline cost ratio: {cost_ratio}; baseline expects 22 child records. "
          "Cross-check all child IDs and spend against the daemon before accepting a live run.")
    results = scored.values()
    criteria = (
        ("row-to-claim compression >= 2", ratio is not None and ratio >= 2),
        ("all raised test-established reachability verdicts match",
         False if "FAIL" in results else None if "UNMEASURED" in results else True),
        ("no real S1", False if real_s1 else
         None if historical_severity_limited or any(v is None for v, _ in ballots.values()) else True),
        ("direct child cost <= 2.5x baseline", None if cost_ratio is None else cost_ratio <= 2.5),
    )
    for i, (label, passed) in enumerate(criteria, 1):
        print(f"{i}. {'PASS' if passed else 'UNMEASURED' if passed is None else 'FAIL'}: {label}")
    discovered = sum(bool(ids) for ids in unions.values())
    tested_discovered = sum(status != "MISSING" for status in results)
    print(f"5. REPORTED (not gated): discovery recall {discovered}/{len(unions)} distinct gold claims; "
          f"{tested_discovered}/{len(scored)} test-established; "
          f"missing {[case for case in REFERENCE if not unions[gold[case]['bug']]]}")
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
