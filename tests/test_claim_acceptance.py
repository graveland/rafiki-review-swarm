"""The offline gate uses fixed-reference metadata and synthetic artifacts only."""

import importlib.util
import json
from pathlib import Path

import pytest

from review_swarm import analysis, pr_claims
from tests.test_compare_pr import write_jsonl

SPEC = importlib.util.spec_from_file_location(
    "check_claim_acceptance", Path(__file__).resolve().parents[1] / "tools" / "check_claim_acceptance.py")
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)


def write_json(path, doc):
    path.write_text(json.dumps(doc))


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def ballot(cid, verdict, severity="none", *, slot=1):
    return {"claim": cid, "slot": slot, "verdict": verdict, "severity": severity,
            "trigger": "tree/src/foo.go:10: production branch clears the hold",
            "base": "base-tree/src/foo.go:10: base branch has the same effect",
            "refutation": "tree/src/foo.go:11: the hold survives",
            "added_guard": "tree/src/foo.go:12: the added guard misses this case",
            "checked": ["reviewed the production caller"]}


@pytest.fixture
def calibration(tmp_path):
    baseline, fresh = tmp_path / "old", tmp_path / "fresh"
    run = {"head": acceptance.HEAD, "base": acceptance.BASE, "mode": "pr"}
    for path, attempt in ((baseline, "02"), (fresh, "01")):
        (path / "review/01").mkdir(parents=True)
        (path / "verify" / attempt).mkdir(parents=True)
        write_json(path / "run.json", dict(run, run_id=path.name))
        write_json(path / "state.json", {"status": "done", "lite": {"verify": attempt, "review": "01"},
                                         "verify": {"attempt": attempt, "review": "01"}})
    source = {"stage": "lite", "review": "01", "source": "review/01/candidates.jsonl"}
    old_v, vdir = baseline / "verify/02", fresh / "verify/01"
    write_json(old_v / "state.json", source)
    records = [{"id": f"F{i:03d}", "title": f"Historical finding {i}", "file": "file.go", "line": i,
                "verdict": "confirmed", "severity": "S1" if i <= 23 else "S2" if i <= 93 else "S3"}
               for i in range(1, 122)]
    write_jsonl(old_v / "verdicts.jsonl", [{"members": [row]} for row in records])
    write_jsonl(baseline / "review/01/candidates.jsonl", records + records[:1])
    for i in range(22):
        path = baseline / "review/01" / str(i)
        path.mkdir()
        write_json(path / "child.json", {"child_id": f"old-{i}", "cost_usd": 1})
    gather = fresh / "review/01/gather"
    gather.mkdir()
    write_json(gather.parent / "state.json", {"children": {"gather": {}}})
    write_json(gather / "child.json", {"child_id": "gather", "cost_usd": 55})
    write_json(vdir / "state.json", dict(source, format="claim-v1", config={}, seats={}, children={}))
    write_jsonl(gather.parent / "checklist.jsonl", [])
    write_jsonl(vdir / "claims.jsonl", [])

    cases, ordinal_map, rationale = {}, {}, {}
    gold, blocks = [], []
    for case, (expected, ordinals) in acceptance.REFERENCE.items():
        stratum = "S2" if case.startswith("S2-") else "S1"
        slug = {"S2-30": "C", "S2-53": "D"}.get(case, case)
        gold.append({"case": case, "bug": slug, "commit": acceptance.HEAD[:8], "base": acceptance.BASE[:8],
                     "pr": 869, "report_rows": list(ordinals), "expected_reachability": expected,
                     "expected_verdict": "pre-existing" if expected == "real" else expected,
                     "titles": [records[i - 1]["title"] for i in ordinals], "stratum": stratum,
                     "expected_attribution": "pre-existing", "expected_severities": ["S3"],
                     "test_established": case in acceptance.TEST_ESTABLISHED,
                     "reproduced": [{"test": "TestFixture", "outcome": "Passed"}]
                     if case in acceptance.TEST_ESTABLISHED or case in {"B", "F"} else None})
        if slug != case:
            cases[case] = cases[slug].copy()
            continue
        cid = f"C{len(blocks) + 1:02d}"
        cases[case] = [cid]
        blocks.append(("introduced", "S2", 2) if expected == "real" else ("not-real", "none", 2))
        if stratum == "S1":
            rationale[case] = f"R{2 * len(blocks) - 1:06d} shows the idle counter advances twice, causing a stall."
            ordinal_map.update({str(n): [cid] for n in ordinals})
    gpath, alignment = tmp_path / "gold.jsonl", tmp_path / "alignment.json"
    write_jsonl(gpath, gold)
    doc = {"cases": cases, "s1_rows": ordinal_map, "rationale": rationale}

    def save():
        raw, claims, verdicts = [], [], []
        for i, (verdict, severity, members) in enumerate(blocks, 1):
            cid = f"C{i:02d}"
            ids = []
            for _ in range(members):
                rid = f"R{len(raw) + 1:06d}"
                ids.append(rid)
                raw.append({"row_id": rid, "candidate": {"id": f"F-{rid}", "claim": "idle counter stall"}})
            claim = {"id": cid, "title": "Idle counter", "mechanism": "Double advance", "consequence": "Stall",
                     "file": "file.go", "line": i, "members": ids, "representative": ids[0], "fallback": False}
            claims.append(claim)
            votes = [ballot(cid, verdict, severity)]
            if verdict in ("introduced", "incomplete") and severity == "S1":
                votes.append(ballot(cid, verdict, severity, slot=2))
            verdicts.append(dict(claim, format="claim-v1", verdict=verdict, severity=severity, votes=votes,
                                 raised_severity="S2", sources=[], raised_by=[], same_family=False,
                                 family_fallback=False))
        write_json(vdir / "merge.json", {"format": "claim-v1", "claims": claims, "rows": raw, "notes": []})
        write_jsonl(vdir / "verdicts.jsonl", verdicts)
        write_jsonl(gather.parent / "candidates.jsonl", [r["candidate"] for r in raw])
        write_json(alignment, doc)

    save()
    return baseline, fresh, gpath, alignment, blocks, doc, save


def run_cli(calibration):
    return acceptance.main([arg for name, path in zip(("baseline", "run", "gold", "alignment"), calibration)
                            for arg in (f"--{name}", str(path))])


def set_label(blocks, cid, verdict, severity="none"):
    i = int(cid[1:]) - 1
    blocks[i] = (verdict, severity, blocks[i][2])


def damage_votes(fresh, cid, change):
    path = fresh / "verify/01/verdicts.jsonl"
    rows = read_jsonl(path)
    change(next(r for r in rows if r["id"] == cid))
    write_jsonl(path, rows)


def test_pass_at_compression_and_cost_boundaries(calibration, capsys):
    assert run_cli(calibration) == 0
    text = capsys.readouterr().out
    assert text.count(". PASS:") == 4
    assert "32 raw rows / 16 distinct claims; compression 2.0" in text
    assert "cost ratio: 2.5" in text and "discovery recall 16/16" in text
    assert "production preconditions not re-verified" in text


@pytest.mark.parametrize("criterion", [1, 2, 3, 4])
def test_gates_fail_independently(calibration, capsys, criterion):
    _, fresh, _, _, blocks, doc, save = calibration
    if criterion == 1:
        blocks[-1] = (*blocks[-1][:2], 1)
    elif criterion == 2:
        set_label(blocks, doc["cases"]["S2-46"][0], "unproven")
    elif criterion == 3:
        set_label(blocks, doc["cases"]["S2-91"][0], "incomplete", "S1")
    if criterion == 4:
        write_json(fresh / "review/01/gather/child.json", {"child_id": "gather", "cost_usd": 55.01})
    else:
        save()
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert f"{criterion}. FAIL:" in text and text.count(". PASS:") == 3


@pytest.mark.parametrize("verdict", ["introduced", "incomplete", "pre-existing"])
def test_historical_positives_project_to_real_independent_of_attribution(calibration, capsys, verdict):
    _, _, _, _, blocks, doc, save = calibration
    set_label(blocks, doc["cases"]["C"][0], verdict, "S3")
    save()
    assert run_cli(calibration) == (1 if verdict == "pre-existing" else 0)
    text = capsys.readouterr().out
    assert f"[{verdict}] | matched | PASS" in text
    if verdict == "pre-existing":
        assert "3. UNMEASURED:" in text and "capped below S1" in text


def test_missing_cases_affect_discovery_only_and_static_mismatch_is_report_only(calibration, capsys):
    _, _, _, _, blocks, doc, save = calibration
    doc["cases"]["A"] = doc["s1_rows"]["1"] = []
    for case in ("B", "F", "G"):
        set_label(blocks, doc["cases"][case][0], "unproven")
    save()
    assert run_cli(calibration) == 0
    text = capsys.readouterr().out
    assert "22/23 historical S1 ordinals" in text and "discovery recall 15/16" in text
    assert "missing | MISSING" in text and "2. PASS" in text
    assert text.count("report only (executed tests: TestFixture)") == 2


def test_ambiguous_merge_does_not_decide_case(calibration, capsys):
    _, _, _, alignment, _, doc, _ = calibration
    doc["cases"]["S2-48"] = doc["cases"]["S2-46"]
    write_json(alignment, doc)
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert "ambiguous | UNMEASURED" in text and "2. UNMEASURED:" in text and "3. PASS:" in text


def test_explicit_ambiguous_case_is_discovered_but_unmeasured(calibration, capsys):
    _, _, _, alignment, _, doc, _ = calibration
    doc["ambiguous_cases"] = ["G"]
    write_json(alignment, doc)
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    g = next(line for line in text.splitlines() if line.startswith("G |"))
    assert "ambiguous | UNMEASURED" in g
    assert "2. UNMEASURED:" in text and "discovery recall 16/16" in text


def test_split_alias_cannot_hide_wrong_unambiguous_part(calibration, capsys):
    _, _, _, _, blocks, doc, save = calibration
    good = doc["cases"]["C"][0]
    n = len(blocks) + 1
    wrong = f"C{n:02d}"
    blocks.append(("unproven", "none", 2))
    doc["cases"]["S2-30"] = [wrong]
    save()
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    for case in ("C", "S2-30"):
        line = next(line for line in text.splitlines() if line.startswith(f"{case} |"))
        assert f"{good}: real" in line and f"{wrong}: unproven" in line and "split | FAIL" in line
    assert "2. FAIL:" in text


@pytest.mark.parametrize("kind", ["empty", "failed", "invalid", "duplicate", "escalated"])
def test_missing_valid_required_votes_leave_gates_unmeasured(calibration, capsys, kind):
    _, fresh, _, _, blocks, doc, save = calibration
    cid = doc["cases"]["C"][0]
    if kind == "escalated":
        set_label(blocks, cid, "introduced", "S1")
        save()

    def change(row):
        if kind == "empty":
            row["votes"] = []
        elif kind == "failed":
            row["votes"][0].update(error="child failed")
        elif kind == "invalid":
            row["votes"][0]["trigger"] = ""
        elif kind == "duplicate":
            row["votes"].append(row["votes"][0].copy())
        else:
            row["votes"].pop()

    damage_votes(fresh, cid, change)
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert f"{cid}: UNMEASURED (missing required slots: 1)" in text
    assert "2. UNMEASURED:" in text and "3. UNMEASURED:" in text


def test_wrong_case_takes_precedence_over_missing_ballot(calibration, capsys):
    _, fresh, _, _, blocks, doc, save = calibration
    set_label(blocks, doc["cases"]["G"][0], "pre-existing", "none")
    save()
    damage_votes(fresh, doc["cases"]["C"][0], lambda r: r.update(votes=[]))
    assert run_cli(calibration) == 1
    assert "2. FAIL:" in capsys.readouterr().out


def test_historical_conflict_only_in_attribution_projects_to_real():
    cfg = {"per_claim": 2, "escalate": ["S1"], "escalate_to": 3, "compare_base": True}
    cid = "C01"
    row = {"id": cid, "verdict": "contested", "severity": "none",
           "votes": [ballot(cid, "pre-existing", "S3", slot=1), ballot(cid, "introduced", "S2", slot=2)]}
    assert acceptance.recorded_verdict(row, cfg, "votes", format="claim-v1") == (("real", "S3"), 0)
    row["votes"][0] = ballot(cid, "not-real")
    outcome = acceptance.recorded_verdict(row, cfg, "votes", format="claim-v1")
    assert outcome == (("contested", "none"), 0)
    assert acceptance.case_status([cid], {cid: outcome}, set(), "real") == "UNMEASURED"


@pytest.mark.parametrize("damage,match", [
    ("case", "case keys"), ("gold", "18 named gold cases"), ("marker", "test-established marker"),
    ("cost", "4. UNMEASURED"), ("refs", "wrong head/base"), ("crosswalk", "inconsistent ordinal"),
    ("unknown", "known claim IDs"), ("support", "missing substantive cited member evidence"),
    ("coverage", "raw coverage differs"), ("checklist", "checklist verdict or refutation findings"),
    ("historical", "reference ordinal"), ("aggregate", "aggregate disagrees with recorded votes"),
])
def test_invalid_inputs_cannot_pass(calibration, capsys, damage, match):
    baseline, fresh, gold, alignment, _, doc, _ = calibration
    review, vdir = fresh / "review/01", fresh / "verify/01"
    if damage == "case":
        del doc["cases"]["A"]
    elif damage == "gold":
        write_jsonl(gold, read_jsonl(gold)[:-1])
    elif damage == "marker":
        rows = read_jsonl(gold)
        rows[0]["test_established"] = False
        write_jsonl(gold, rows)
    elif damage == "cost":
        (review / "gather/child.json").unlink()
    elif damage == "refs":
        path = fresh / "run.json"
        write_json(path, dict(json.loads(path.read_text()), base="f" * 40))
    elif damage == "crosswalk":
        doc["s1_rows"]["1"] = doc["cases"]["B"]
    elif damage == "unknown":
        doc["cases"]["B"] = ["C999"]
    elif damage == "support":
        doc["rationale"]["A"] = "The rationale has no raw member citation."
    elif damage == "coverage":
        path = review / "candidates.jsonl"
        write_jsonl(path, read_jsonl(path)[1:])
    elif damage == "checklist":
        write_jsonl(vdir / "claims.jsonl", [{"verdict": "holds", "votes": [{"holds": False}], "findings": [{}]}])
    elif damage == "historical":
        path = baseline / "verify/02/verdicts.jsonl"
        rows = read_jsonl(path)
        rows[0]["members"][0]["title"] = "not the reference title"
        write_jsonl(path, rows)
    else:
        damage_votes(fresh, doc["cases"]["A"][0], lambda r: r.update(verdict="unproven"))
    write_json(alignment, doc)
    assert run_cli(calibration) == 1
    assert match in capsys.readouterr().out


@pytest.mark.parametrize("layout", ["flat", "wrapped", "wrapped_changed"])
def test_raw_coverage_preserves_user_row_id_in_wrapped_layout(tmp_path, layout):
    review = tmp_path / "review/01"
    vdir = tmp_path / "verify/01"
    review.mkdir(parents=True)
    vdir.mkdir(parents=True)
    candidate = {"id": "F1", "title": "Original finding"}
    rid = "R000001"
    if layout == "flat":
        stored = dict(candidate, row_id=rid)
        raw = {rid: stored}
    else:
        candidate["row_id"] = "user value"
        saved = dict(candidate, row_id="changed value") if layout == "wrapped_changed" else candidate
        stored = {"row_id": rid, "candidate": saved}
        raw = {rid: saved}
    write_jsonl(review / "candidates.jsonl", [candidate])
    write_jsonl(review / "checklist.jsonl", [])
    write_jsonl(vdir / "claims.jsonl", [])
    write_json(vdir / "merge.json", {"rows": [stored]})
    if layout == "wrapped_changed":
        with pytest.raises(acceptance.Fail, match="raw coverage differs"):
            acceptance.verify_coverage(tmp_path, vdir, {"review": "01"}, raw)
    else:
        acceptance.verify_coverage(tmp_path, vdir, {"review": "01"}, raw)


def native_ballot(cid, verdict, severity, attribution="unknown", *, slot=1):
    vote = ballot(cid, verdict, severity, slot=slot)
    vote.update(attribution=attribution, added_guard="", preconditions=[])
    if verdict == "real":
        vote.update(refutation="", preconditions=[{
            "condition": "Reader takes the production branch", "source": "production-code",
            "file": "tree/src/foo.go", "line": 10, "quote": "clearHold()",
            "explanation": "The caller enters the branch when the reader is ready",
        }])
    return vote


def test_native_v2_full_artifact_read_and_grade(calibration, capsys):
    _, fresh, _, _, _, doc, _ = calibration
    vdir = fresh / "verify/01"
    for name in ("state.json", "merge.json"):
        path = vdir / name
        write_json(path, dict(json.loads(path.read_text()), format="claim-v2"))
    path = vdir / "verdicts.jsonl"
    rows = read_jsonl(path)
    for row in rows:
        row.update(format="claim-v2", verdict=pr_claims.reachability_verdict(row["verdict"]), attribution="unknown")
        row["votes"] = [native_ballot(row["id"], row["verdict"], row["severity"])]
    write_jsonl(path, rows)
    assert run_cli(calibration) == 0
    text = capsys.readouterr().out
    assert "Historical reachability projection" not in text
    assert "[unknown] | matched | PASS" in text

    cid = doc["cases"]["C"][0]
    damage_votes(fresh, cid, lambda r: r["votes"][0].update(preconditions=[]))
    assert run_cli(calibration) == 1
    assert "invalid stored vote" in capsys.readouterr().out
    damage_votes(fresh, cid, lambda r: r.update(verdict="unproven", severity="none", votes=[{
        "slot": 1, "verdict": None, "error": "missing production precondition evidence",
    }]))
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert f"{cid}: UNMEASURED (missing required slots: 1)" in text and "2. UNMEASURED:" in text


def test_native_preexisting_s1_escalates_independent_of_attribution():
    cfg = {"per_claim": 1, "escalate": ["S1"], "escalate_to": 2, "compare_base": True}
    cid = "C01"
    vote = native_ballot(cid, "real", "S1", "pre-existing")
    row = {"id": cid, "verdict": "real", "severity": "S1", "votes": [vote]}
    assert acceptance.recorded_verdict(row, cfg, "votes", format="claim-v2") == (None, 1)
    row["votes"].append(native_ballot(cid, "real", "S1", "unknown", slot=2))
    assert acceptance.recorded_verdict(row, cfg, "votes", format="claim-v2") == (("real", "S1"), 0)
