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
    write_json(review / "children.json", {"gather": {"child_id": "fresh-gather", "delivery": "independent"}})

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
        blocks.append((expected, "S2" if expected in ("introduced", "pre-existing") else "none", [finding] * 2))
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
        return vote(cid, verdict, severity)

    respond(fake_rafiki, monkeypatch, replies)

    def save():
        if vdir.exists():
            shutil.rmtree(vdir)
        write_jsonl(review / "candidates.jsonl", [m for _, _, members in blocks for m in members])
        actual, summary = shared(fake_rafiki, fresh, run, project)
        assert actual == vdir
        write_json(fresh / "state.json", {"status": "done", "lite": {"verify": "01", "review": "01"},
                                          "verify": summary})
        write_json(review / "stats.json", {"seats": [{"children": 1}, {"children": summary["children"]}]})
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
    assert "4. FAIL" in text and "false introductions: ['S2-48']" in text and "ambiguous, split" in text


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


def test_missing_alias_cannot_borrow_canonical_union_to_pass(calibration, capsys):
    _, _, _, alignment, _, doc, _ = calibration
    doc["cases"]["S2-53"] = []
    write_json(alignment, doc)
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert "2. FAIL:" in text and "S2 exact: 10/11" in text and "4. FAIL:" in text


@pytest.mark.parametrize("case, damage, reason", [
    ("A", "failed", "required slots without a valid vote"),
    ("B", "bad_shape", "required slots without a valid vote"),
    ("F", "missing_raw", "required slots without a valid vote"),
    ("B", "synthetic", "required slots without a valid vote"),
    ("B", "no_projections", "slot, job or verdict-vote ledger mismatch"),
    ("B", "duplicate_slot", "slot, job or verdict-vote ledger mismatch"),
    ("B", "aggregate", "stored verdict/severity disagrees"),
    ("B", "invalid_config", "invalid or incomplete verify state/config"),
])
def test_unmeasured_vote_is_not_classification_failure_or_pass(calibration, capsys, case, damage, reason):
    _, fresh, _, _, _, doc, _ = calibration
    vdir = fresh / "verify/01"
    path = vdir / "state.json"
    state = json.loads(path.read_text())
    cid, = doc["cases"][case]
    ballot = state["ballots"][cid]
    key, = ballot["slots"][0]["jobs"]
    job = state["jobs"][key]
    vp = vdir / "verdicts.jsonl"
    rows = read_jsonl(vp)
    row = next(r for r in rows if r["id"] == cid)
    if damage == "failed":
        job.update(status="timeout", error="child failed")
    elif damage == "bad_shape":
        job["vote"]["trigger"] = ""
        write_json(vdir / key / "response.json", job["vote"])
        (vdir / key / "raw.md").write_text(f"```json\n{json.dumps(job['vote'])}\n```\n")
    elif damage == "missing_raw":
        (vdir / key / "raw.md").unlink()
    elif damage == "synthetic":
        job.pop("child_id")
    elif damage == "no_projections":
        row["votes"] = []
    elif damage == "duplicate_slot":
        ballot["slots"].append(ballot["slots"][0])
        row["votes"].append(row["votes"][0])
    elif damage == "invalid_config":
        state["config"]["escalate"] = []
    else:
        row.update(verdict="unproven", severity="none")
    write_json(path, state)
    write_jsonl(vp, rows)
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert "2. UNMEASURED:" in text and "3. UNMEASURED:" in text and any(line.startswith(f"{cid}: ") and reason in line for line in text.splitlines())


def test_first_s1_requires_escalation_even_if_every_slot_two_trace_disappears(calibration, capsys):
    _, fresh, _, _, blocks, doc, save = calibration
    cid, = doc["cases"]["B"]
    set_label(blocks, cid, "introduced", "S1")
    save()
    vdir = fresh / "verify/01"
    path = vdir / "state.json"
    state = json.loads(path.read_text())
    slot = state["ballots"][cid]["slots"].pop()
    key, = slot["jobs"]
    state["children"].pop(state["jobs"].pop(key)["child_id"])
    shutil.rmtree(vdir / key)
    write_json(path, state)
    vp = vdir / "verdicts.jsonl"
    rows = read_jsonl(vp)
    row = next(r for r in rows if r["id"] == cid)
    row["votes"].pop()
    row.update(verdict="unproven", severity="none")
    write_jsonl(vp, rows)
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert f"{cid}: 1/2 required slots without a valid vote" in text
    assert "2. UNMEASURED:" in text and "3. UNMEASURED:" in text
    assert "Observed introduced S1 votes" in text and f"{cid}/slot 1" in text


def test_actual_negative_unproven_vote_counts_but_missing_s2_vote_is_unmeasured(calibration, capsys):
    _, fresh, _, _, blocks, doc, save = calibration
    set_label(blocks, doc["cases"]["A"][0], "unproven")
    save()
    assert run_cli(calibration) == 0
    capsys.readouterr()
    cid, = doc["cases"]["S2-91"]
    (fresh / f"verify/01/vote-{cid.lower()}-slot-01-try-01/response.json").unlink()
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
