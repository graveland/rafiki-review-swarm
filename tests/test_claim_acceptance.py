"""The offline gate uses fixed-reference metadata and synthetic artifacts only."""

import importlib.util
import json
import math
import shutil
from pathlib import Path

import pytest

from review_swarm import analysis
from tests.test_compare_pr import gold_entry, write_jsonl

SPEC = importlib.util.spec_from_file_location(
    "check_claim_acceptance", Path(__file__).resolve().parents[1] / "tools" / "check_claim_acceptance.py")
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)


def write_json(path, doc):
    path.write_text(json.dumps(doc))


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def calibration(tmp_path, fake_rafiki, monkeypatch):
    from tests.test_claim_stage import cand, group, respond, setup_case, shared, vote

    _, fresh, run, project = setup_case(tmp_path, fake_rafiki)
    run.update(head=acceptance.HEAD, base=acceptance.BASE)
    write_json(fresh / "run.json", run)
    baseline = tmp_path / "old"
    review = fresh / "review/01"
    (baseline / "review/01").mkdir(parents=True)
    old_v = baseline / "verify/02"
    old_v.mkdir(parents=True)
    write_json(baseline / "run.json", dict(run, run_id="old"))
    write_json(baseline / "state.json", {"status": "done", "lite": {"verify": "02", "review": "01"},
                                         "verify": {"attempt": "02", "review": "01"}})
    write_json(old_v / "state.json", {"stage": "lite", "review": "01", "source": "review/01/candidates.jsonl"})
    records = [{"id": f"F{i:03d}", "title": f"Historical finding {i}", "file": "file.go", "line": i,
                "verdict": "confirmed", "severity": "S1" if i <= 23 else "S2" if i <= 93 else "S3"} for i in range(1, 122)]
    write_jsonl(old_v / "verdicts.jsonl", [{"members": [row]} for row in records])
    write_jsonl(baseline / "review/01/candidates.jsonl", records + records[:1])
    for i in range(22):
        path = baseline / "review/01" / str(i)
        path.mkdir()
        write_json(path / "child.json", {"child_id": f"old-{i}", "cost_usd": 1})
    (review / "gather").mkdir()
    write_json(review / "state.json", {"stage": "lite", "children": {"fresh-gather": {"job": "gather"}}})

    cases, ordinal_map, rationale = {}, {}, {}
    gpath = tmp_path / "gold.jsonl"
    alignment = tmp_path / "alignment.json"
    gold, blocks, count = [], [], 0
    for case, (expected, ordinals) in acceptance.REFERENCE.items():
        stratum = "S2" if case.startswith("S2-") else "S1"
        slug = {"S2-30": "C", "S2-53": "D"}.get(case, case)
        gold.append({"case": case, "bug": slug, "commit": acceptance.HEAD[:8], "base": acceptance.BASE[:8],
                     "pr": 869, "report_rows": list(ordinals), "expected_verdict": expected,
                     "titles": [records[i - 1]["title"] for i in ordinals], "stratum": stratum})
        if slug != case:
            cases[case] = cases[slug]
            continue
        cid = f"C{len(blocks) + 1:02d}"
        cases[case] = [cid]
        finding = cand(f"F-{case}", f"Case {case}", line=len(blocks) + 1)
        blocks.append((expected, "S2" if expected in ("introduced", "incomplete", "pre-existing") else "none", [finding] * 2))
        if stratum == "S1":
            rationale[case] = f"R{count + 1:06d} shows the idle counter advances twice, causing a stall."
            ordinal_map.update({str(n): [cid] for n in ordinals})
        count += 2
    write_jsonl(gpath, gold)
    doc = {"cases": cases, "s1_rows": ordinal_map, "rationale": rationale}
    write_json(alignment, doc)
    vdir = fresh / "verify/01"

    def replies(key, _):
        if key == "merge":
            groups, offset = [], 0
            for i, (_, _, members) in enumerate(blocks, 1):
                gids = [f"R{j:06d}" for j in range(offset + 1, offset + len(members) + 1)]
                groups.append(group(i, *gids))
                offset += len(members)
            return {"claims": groups}
        cid = key.split("-")[1].upper()
        verdict, severity, _ = blocks[int(cid[1:]) - 1]
        return vote(cid, verdict, severity, added_guard="tree/src/foo.go:10 new guard misses this case")

    respond(fake_rafiki, monkeypatch, replies)

    def save():
        if vdir.exists():
            shutil.rmtree(vdir)
        write_jsonl(review / "candidates.jsonl", [m for _, _, members in blocks for m in members])
        actual, summary = shared(fake_rafiki, fresh, run, project)
        assert actual == vdir
        write_json(fresh / "state.json", {"status": "done", "lite": {"verify": "01", "review": "01"},
                                          "verify": summary})
        costs = [json.loads(p.read_text())["cost_usd"] for p in vdir.rglob("child.json")]
        write_json(review / "gather/child.json", {"child_id": "fresh-gather", "cost_usd": 55 - math.fsum(costs)})
        write_json(alignment, doc)

    save()
    return baseline, fresh, gpath, alignment, blocks, doc, save


def run_cli(calibration):
    return acceptance.main([arg for name, path in zip(("baseline", "run", "gold", "alignment"), calibration)
                            for arg in (f"--{name}", str(path))])


def set_label(blocks, cid, verdict, severity="none"):
    i = int(cid[1:]) - 1
    blocks[i] = (verdict, severity, blocks[i][2])


def test_all_five_criteria_pass_at_inclusive_boundaries(calibration, capsys):
    assert run_cli(calibration) == 0
    text = capsys.readouterr().out
    assert text.count(". PASS:") == 5
    assert "32 raw rows / 16 distinct claims" in text
    assert "23/23 historical S1 ordinals in 7 distinct claims" in text
    assert "S2 exact: 11/11" in text and "Fresh/baseline cost ratio: 2.5" in text
    assert "R000001 shows the idle counter" in text
    assert "Merge-fallback claims: 0; notes: []; family_fallback claims: 0" in text


@pytest.mark.parametrize("criterion", [1, 2, 3, 4, 5])
def test_each_threshold_fails_independently(calibration, capsys, criterion):
    _, fresh, _, _, blocks, doc, save = calibration
    cases = doc["cases"]
    if criterion == 1:
        verdict, sev, members = blocks[-1]
        blocks[-1] = (verdict, sev, members[:1])
    elif criterion == 2:
        set_label(blocks, cases["B"][0], "unproven")
    elif criterion == 3:
        set_label(blocks, cases["S2-91"][0], "introduced", "S1")
    elif criterion == 4:
        for case in ("S2-24", "S2-50", "S2-74", "S2-91"):
            set_label(blocks, cases[case][0], "unproven")
    else:
        path = fresh / "review/01/gather/child.json"
        child = json.loads(path.read_text())
        write_json(path, dict(child, cost_usd=child["cost_usd"] + 0.01))
    if criterion != 5:
        save()
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert f"{criterion}. FAIL:" in text and text.count(". PASS:") == 4


@pytest.mark.parametrize("damage,expected", [
    ("case", "case keys"), ("gold", "18 named gold cases"), ("cost", "5. UNMEASURED"),
    ("refs", "wrong head/base"), ("crosswalk", "inconsistent ordinal"), ("unknown", "known claim IDs"),
    ("support", "missing substantive cited member evidence"), ("coverage", "raw coverage differs"),
    ("verdict", "checklist verdict or refutation findings"), ("historical", "reference ordinal"), ("missing_ordinal", "1. FAIL"), ("negative_missing", "2. FAIL"),
])
def test_missing_or_invalid_evidence_never_passes(calibration, capsys, damage, expected):
    baseline, fresh, gold, alignment, _, doc, _ = calibration
    if damage == "case":
        del doc["cases"]["A"]
    elif damage == "gold":
        write_jsonl(gold, read_jsonl(gold)[:-1])
    elif damage == "cost":
        write_json(fresh / "review/01/gather/child.json", {"child_id": "fresh-gather", "cost_usd": None})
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
        path = fresh / "review/01/candidates.jsonl"
        write_jsonl(path, read_jsonl(path)[1:])
    elif damage == "verdict":
        path = fresh / "verify/01/claims.jsonl"
        write_jsonl(path, [{"verdict": "holds", "votes": [{"holds": False}], "findings": [{}]}])
    elif damage == "historical":
        path = baseline / "verify/02/verdicts.jsonl"
        rows = read_jsonl(path)
        rows[0]["members"][0]["title"] = "not the reference title"
        write_jsonl(path, rows)
    elif damage == "missing_ordinal":
        doc["s1_rows"]["2"] = []
    else:
        doc["cases"]["A"] = doc["s1_rows"]["1"] = []
        del doc["rationale"]["A"]
    write_json(alignment, doc)
    assert run_cli(calibration) == 1
    assert expected in capsys.readouterr().out


def test_overmerge_does_not_earn_a_correct_label(calibration, capsys):
    _, _, _, alignment, _, doc, _ = calibration
    doc["cases"]["F"] = doc["cases"]["B"]
    for n in ("17", "18"):
        doc["s1_rows"][n] = doc["cases"]["B"]
    doc["rationale"]["F"] = doc["rationale"]["B"]
    write_json(alignment, doc)
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert "S1 case labels: 5/7" in text and "ambiguous" in text
    assert "1. PASS:" in text and "2. FAIL:" in text


def test_split_negative_counts_any_introduced_part_even_when_ambiguous(calibration, capsys):
    _, _, _, alignment, _, doc, _ = calibration
    doc["cases"]["S2-48"] += doc["cases"]["S2-91"]
    write_json(alignment, doc)
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert "4. FAIL" in text and "false positive classifications: ['S2-48']" in text and "ambiguous, split" in text


def test_compression_also_caps_distinct_s1_claims_with_full_ordinal_coverage(calibration, capsys):
    _, _, _, _, blocks, doc, save = calibration
    extra_ids = []
    for i in range(4):
        verdict, severity, members = blocks[1]
        blocks.append((verdict, severity, [dict(m, id=f"Z-extra-{i}", line=len(blocks) + 1) for m in members]))
        extra_ids.append(f"C{len(blocks):02d}")
        doc["rationale"]["B"] += f" R{len(blocks) * 2 - 1:06d} shows the same double advance."
        doc["s1_rows"][str((2, 3, 5, 6)[i])] = extra_ids[-1:]
    doc["cases"]["B"] = [*doc["cases"]["B"], *extra_ids]
    save()
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert "compression 2.0; 23/23 historical S1 ordinals in 11 distinct claims" in text
    assert "1. FAIL" in text and text.count(". PASS:") == 4


def test_compression_excludes_claims_mapped_only_to_s2_alias(calibration, capsys):
    _, _, _, _, blocks, doc, save = calibration
    alias = "S2-53"
    verdict, severity, members = blocks[int(doc["cases"]["D"][0][1:]) - 1]
    doc["cases"][alias] = []
    for i in range(4):
        n = len(blocks) + 1
        blocks.append((verdict, severity, [dict(m, id=f"Z-alias-{i}", line=n) for m in members]))
        doc["cases"][alias].append(f"C{n:02d}")
    save()
    assert run_cli(calibration) == 0
    text = capsys.readouterr().out
    assert "23/23 historical S1 ordinals in 7 distinct claims" in text
    for case in ("D", alias):
        line = next(line for line in text.splitlines() if line.startswith(f"{case} |"))
        assert "split" in line and all(f"{cid}: pre-existing" in line for cid in doc["cases"][alias])


@pytest.mark.parametrize("case, alias, wrong", [("D", "S2-53", "introduced"), ("C", "S2-30", "introduced")])
def test_repeated_slug_checks_every_split_part(calibration, capsys, case, alias, wrong):
    _, _, _, _, blocks, doc, save = calibration
    n = len(blocks) + 1
    blocks.append((wrong, "S2", [dict(m, line=n) for m in blocks[-1][2]]))
    cid = f"C{n:02d}"
    doc["cases"][alias] = [cid]
    doc["rationale"][alias] = f"R{n * 2 - 1:06d} shows the same mechanism leading to the stall."
    save()
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    for name in (case, alias):
        line = next(line for line in text.splitlines() if line.startswith(f"{name} |"))
        assert f"{cid}: introduced" in line and "split" in line
    assert "2. FAIL:" in text
    assert ("4. FAIL:" in text) == (case == "C")


@pytest.mark.parametrize("case, damage, missing", [
    ("A", "failed", 1), ("B", "bad_shape", 1), ("F", "no_votes", 1),
])
def test_unmeasured_vote_is_not_classification_failure_or_pass(calibration, capsys, case, damage, missing):
    _, fresh, _, _, _, doc, _ = calibration
    cid, = doc["cases"][case]
    vp = fresh / "verify/01/verdicts.jsonl"
    rows = read_jsonl(vp)
    row = next(r for r in rows if r["id"] == cid)
    if damage == "failed":
        row["votes"][0].update(verdict=None, error="child failed")
        row.update(verdict="unproven", severity="none")
    elif damage == "bad_shape":
        row["votes"][0]["trigger"] = ""
    else:
        row["votes"] = []
    write_jsonl(vp, rows)
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert "2. UNMEASURED:" in text and "3. UNMEASURED:" in text
    assert f"{cid}: UNMEASURED (missing required slots: {missing})" in text


def test_aggregate_vote_disagreement_blocks_instead_of_reporting_missing_slots(calibration, capsys):
    _, fresh, _, _, _, doc, _ = calibration
    cid, = doc["cases"]["D"]
    vp = fresh / "verify/01/verdicts.jsonl"
    rows = read_jsonl(vp)
    next(r for r in rows if r["id"] == cid).update(verdict="unproven", severity="none")
    write_jsonl(vp, rows)
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert "BLOCKED:" in text and f"{cid}: aggregate disagrees with recorded votes" in text
    assert "missing required slots" not in text


@pytest.mark.parametrize("wrong_cases, gap, criterion, expected", [
    (("B",), "E", 2, "FAIL"),
    (("S2-24", "S2-50", "S2-74", "S2-91"), "S2-35", 4, "FAIL"),
    (("S2-24", "S2-50", "S2-74"), "S2-35", 4, "UNMEASURED"),
    (("S2-48",), "S2-35", 4, "FAIL"),
])
def test_classification_gap_does_not_hide_decisive_failure(
        calibration, capsys, wrong_cases, gap, criterion, expected):
    _, fresh, _, _, blocks, doc, save = calibration
    for case in wrong_cases:
        if case == "S2-48":
            set_label(blocks, doc["cases"][case][0], "introduced", "S2")
        else:
            set_label(blocks, doc["cases"][case][0], "unproven")
    save()
    vp = fresh / "verify/01/verdicts.jsonl"
    rows = read_jsonl(vp)
    cid, = doc["cases"][gap]
    next(r for r in rows if r["id"] == cid)["votes"] = []
    write_jsonl(vp, rows)
    assert run_cli(calibration) == 1
    assert f"{criterion}. {expected}:" in capsys.readouterr().out


def test_first_s1_requires_escalation_even_without_recorded_slot_two(calibration, capsys):
    _, fresh, _, _, blocks, doc, save = calibration
    cid, = doc["cases"]["B"]
    set_label(blocks, cid, "introduced", "S1")
    save()
    vp = fresh / "verify/01/verdicts.jsonl"
    rows = read_jsonl(vp)
    row = next(r for r in rows if r["id"] == cid)
    row["votes"].pop()
    row.update(verdict="unproven", severity="none")
    write_jsonl(vp, rows)
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert f"{cid}: UNMEASURED (missing required slots: 1)" in text
    assert "2. UNMEASURED:" in text and "3. UNMEASURED:" in text and "5. PASS:" in text
    assert "Observed introduced or incomplete S1 votes" in text and f"{cid}/slot 1" in text


def test_published_votes_do_not_depend_on_raw_or_job_artifacts(calibration):
    _, fresh, _, _, _, _, _ = calibration
    vdir = fresh / "verify/01"
    for pattern in ("vote-*/raw.md", "vote-*/response.json"):
        for path in vdir.glob(pattern):
            path.unlink()
    path = vdir / "state.json"
    state = json.loads(path.read_text())
    state.pop("jobs")
    state.pop("ballots")
    write_json(path, state)
    assert run_cli(calibration) == 0


def test_actual_negative_unproven_vote_counts_but_missing_s2_vote_is_unmeasured(calibration, capsys):
    _, fresh, _, _, blocks, doc, save = calibration
    set_label(blocks, doc["cases"]["A"][0], "unproven")
    save()
    assert run_cli(calibration) == 0
    capsys.readouterr()
    cid, = doc["cases"]["S2-91"]
    path = fresh / "verify/01/verdicts.jsonl"
    rows = read_jsonl(path)
    next(row for row in rows if row["id"] == cid)["votes"] = []
    write_jsonl(path, rows)
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert "2. PASS:" in text and "4. UNMEASURED:" in text


@pytest.mark.parametrize("path", ["review/01/gather", "verify/01/merge", "verify/01/vote-c01-slot-01-try-01"])
def test_missing_fresh_metric_only_makes_cost_unmeasured(calibration, capsys, path):
    _, fresh, _, _, _, _, _ = calibration
    (fresh / path / "child.json").unlink()
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert "5. UNMEASURED:" in text and text.count(". PASS:") == 4
    assert "missing child.json for" in text and "against the daemon" in text


def test_fake_lite_driver_outputs_feed_compare_and_coverage(tmp_path, fake_rafiki, monkeypatch):
    from tests.test_claim_stage import CLAIM, OPENAI, PANEL, cand, group, respond, setup_case, shared, vote

    candidate = cand("a", "Known positive", raised_by=PANEL[0])
    home, rdir, run, project = setup_case(tmp_path, fake_rafiki, [candidate], [CLAIM], verify_claims=True)
    write_json(rdir / "packet/manifest.json", {"seats": {CLAIM["raised_by"]: OPENAI}})
    pdir = home.projects / "demo"
    (pdir / "gold").mkdir(parents=True)
    write_json(pdir / "project.json", {"name": "demo"})
    write_jsonl(pdir / "gold/test.jsonl", [gold_entry("known", commit=run["head"], titles=("Known positive",))])

    def replies(key, _):
        if key.startswith("checklist"):
            return {"holds": False, "reasoning": "No grounding for the lens"}
        if key == "merge":
            return {"claims": [group(1, "R000001"), group(2, "R000002")]}
        # The synthesized row has no anchor and sorts before the source candidate.
        return (vote(verdict="not-real", severity="none") if key.startswith("vote-c01-")
                else vote("C02"))

    respond(fake_rafiki, monkeypatch, replies)
    vdir, _ = shared(fake_rafiki, rdir, run, project)
    # The shared driver only publishes the attempt; represent lite finalizing it.
    write_json(rdir / "state.json", {"status": "done"})
    [row] = analysis.compare_pr(home, [run["run_id"]])
    assert row["raw_rows"] == row["distinct_claims"] == 2
    assert row["precision"] == row["recall"] == 1 and row["verdict_counts"]["not-real"] == 1
    _, raw = analysis.claim_rows(vdir)
    acceptance.verify_coverage(rdir, vdir, {"review": "01", "verify": vdir.name}, raw)
    [outcome] = read_jsonl(vdir / "claims.jsonl")
    assert outcome["verdict"] == "refuted" and outcome["votes"][0]["holds"] is False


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


@pytest.mark.parametrize("case,verdict", [("B", "introduced"), ("F", "incomplete"),
                                          ("S2-35", "incomplete")])
def test_pr_positive_cases_accept_introduced_or_incomplete(calibration, capsys, case, verdict):
    _, _, _, _, blocks, doc, save = calibration
    set_label(blocks, doc["cases"][case][0], verdict, "S2")
    save()
    assert run_cli(calibration) == 0
    assert capsys.readouterr().out.count(". PASS:") == 5


@pytest.mark.parametrize("case", ["A", "C", "G"])
@pytest.mark.parametrize("verdict", ["introduced", "incomplete", "pre-existing"])
def test_s1_negative_cases_reject_positive_and_preexisting(calibration, capsys, case, verdict):
    _, _, _, _, blocks, doc, save = calibration
    set_label(blocks, doc["cases"][case][0], verdict, "S2")
    save()
    assert run_cli(calibration) == 1
    assert "2. FAIL:" in capsys.readouterr().out


@pytest.mark.parametrize("case", ["S2-30", "S2-48", "S2-82", "S2-85"])
@pytest.mark.parametrize("verdict", ["introduced", "incomplete", "pre-existing"])
def test_s2_negative_cases_reject_positive_and_preexisting(calibration, capsys, case, verdict):
    _, _, _, _, blocks, doc, save = calibration
    set_label(blocks, doc["cases"][case][0], verdict, "S2")
    save()
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert "4. FAIL:" in text and case in text.split("false positive classifications:", 1)[1].split(";", 1)[0]


def test_incomplete_at_s1_blocks_even_outside_calibration_cases(calibration, capsys):
    _, _, _, _, blocks, doc, save = calibration
    set_label(blocks, doc["cases"]["S2-91"][0], "incomplete", "S1")
    save()
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert "3. FAIL:" in text and "introduced or incomplete S1" in text
