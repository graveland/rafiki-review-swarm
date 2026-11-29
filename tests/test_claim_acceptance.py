"""The offline gate uses fixed-reference metadata and synthetic artifacts only."""

import importlib.util
import json
from pathlib import Path

import pytest

from review_swarm import analysis
from tests.test_compare_pr import gold_entry, write_claim_attempt, write_jsonl

SPEC = importlib.util.spec_from_file_location(
    "check_claim_acceptance", Path(__file__).resolve().parents[1] / "tools" / "check_claim_acceptance.py")
acceptance = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(acceptance)


def write_json(path, doc):
    path.write_text(json.dumps(doc))


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def calibration(tmp_path):
    baseline, fresh = tmp_path / "old", tmp_path / "new"
    cohort = {"verify": "02", "review": "01"}
    for root in (baseline, fresh):
        (root / "review/01").mkdir(parents=True)
        (root / "verify/02").mkdir(parents=True)
        write_json(root / "run.json", {"run_id": root.name, "mode": "pr", "head": acceptance.HEAD,
                                       "base": acceptance.BASE})
        write_json(root / "state.json", {"status": "done", "lite": cohort,
                                         "verify": {"attempt": "02", "review": "01"}})
    old_v = baseline / "verify/02"
    write_json(old_v / "state.json", {"stage": "lite", "review": "01", "source": "review/01/candidates.jsonl"})
    records = [{"id": f"F{i:03d}", "title": f"Historical finding {i}", "file": "file.go", "line": i,
                "verdict": "confirmed", "severity": "S1" if i <= 23 else "S2" if i <= 93 else "S3"} for i in range(1, 122)]
    write_jsonl(old_v / "verdicts.jsonl", [{"members": [row]} for row in records])
    write_jsonl(baseline / "review/01/candidates.jsonl", records + records[:1])
    for i in range(22):
        path = baseline / "review/01" / str(i)
        path.mkdir()
        write_json(path / "child.json", {"child_id": f"old-{i}", "cost_usd": 1})
    path = fresh / "verify/02/child"
    path.mkdir()
    write_json(path / "child.json", {"child_id": "new-0", "cost_usd": 55})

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
        finding = {"id": f"F-{case}", "title": f"Case {case}", "claim": "The idle counter advances twice, causing a stall.",
                   "file": "counter.go", "line": len(blocks) + 1}
        blocks.append((expected, "S2" if expected in ("introduced", "pre-existing") else "none", [finding] * 2))
        if stratum == "S1":
            rationale[case] = f"R{count + 1:06d} shows the idle counter advances twice, causing a stall."
            ordinal_map.update({str(n): [cid] for n in ordinals})
        count += 2
    write_jsonl(gpath, gold)
    doc = {"cases": cases, "s1_rows": ordinal_map, "rationale": rationale}
    write_json(alignment, doc)
    vdir = fresh / "verify/02"
    (fresh / "review/01/checklist.jsonl").touch()

    def save():
        raw = write_claim_attempt(vdir, blocks)
        # One of the raw rows is a synthesized checklist refutation.
        write_jsonl(fresh / "review/01/candidates.jsonl", raw[:-1])
        write_jsonl(vdir / "claims.jsonl", [{"verdict": "refuted", "votes": [{"holds": False}],
                                           "findings": raw[-1:]}])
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
        write_json(fresh / "verify/02/child/child.json", {"cost_usd": 55.01})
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
        write_json(fresh / "verify/02/child/child.json", {"cost_usd": None})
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
        path = fresh / "verify/02/claims.jsonl"
        rows = read_jsonl(path)
        rows[0]["verdict"] = "holds"
        write_jsonl(path, rows)
    elif damage == "historical":
        path = baseline / "verify/02/verdicts.jsonl"
        rows = read_jsonl(path)
        rows[0]["members"][0]["title"] = "not the reference title"
        write_jsonl(path, rows)
    elif damage == "missing_ordinal":
        doc["s1_rows"]["2"] = []
    else:
        doc["cases"]["A"] = doc["s1_rows"]["1"] = []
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
        blocks.append(blocks[1])
        extra_ids.append(f"C{len(blocks):02d}")
        doc["rationale"]["B"] += f" R{len(blocks) * 2 - 1:06d} shows the same double advance."
        doc["s1_rows"][str((2, 3, 5, 6)[i])] = extra_ids[-1:]
    doc["cases"]["B"] = [*doc["cases"]["B"], *extra_ids]
    save()
    assert run_cli(calibration) == 1
    text = capsys.readouterr().out
    assert "compression 2.0; 23/23 historical S1 ordinals in 11 distinct claims" in text
    assert "1. FAIL" in text and text.count(". PASS:") == 4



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
