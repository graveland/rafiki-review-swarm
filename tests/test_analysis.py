# tests: the reference checks over a finding, and the run's grading sheet, which is
# the one sanctioned edit to a finished run (the human disposition the delta reads)
"""What these tests pin down: a finding under a dot-directory is not a
hallucination (the prefix is stripped, not its characters), and a human
disposition is written into the run's grading sheet beside the calibration grade,
never in place of it, with both readers taking their own field and the sheet kept
byte-stable. No stage, no daemon, no model.
"""
import json

import pytest

from review_swarm import analysis
from review_swarm.common import Fail


def tree(tmp_path):
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "ci.yml").write_text("on: push\njobs:\n  build:\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("a = 1\nb = 2\n")
    return tmp_path


def test_a_dot_directory_file_is_not_a_hallucination(tmp_path):
    """`lstrip("./")` strips leading characters, not the prefix, so `.github/...`
    became `github/...` and every finding under a dot-directory was reported as a
    hallucination against the seat that raised it."""
    t = tree(tmp_path)
    for path in (".github/workflows/ci.yml", "./.github/workflows/ci.yml"):
        assert analysis.hallucination_checks(t, {"file": path, "line": 1}) == {"line_out_of_range": False}


def test_a_missing_file_is_still_a_hallucination(tmp_path):
    assert analysis.hallucination_checks(tree(tmp_path), {"file": "src/gone.py", "line": 1}) == {
        "file_missing": True}


def test_quote_check_reads_safe_links_but_never_opens_outside_fixtures(tmp_path, monkeypatch):
    t = tree(tmp_path / "tree")
    outside = tmp_path / "tree-neighbor"
    outside.mkdir()
    secret = outside / "fixture.py"
    secret.write_text("outside_fixture()\n")
    (t / "src" / "a.py").write_text("inside_fixture()\n")
    (t / "safe.py").symlink_to("src/a.py")
    (t / "outside.py").symlink_to(secret)
    (t / "external-dir").symlink_to(outside, target_is_directory=True)
    (t / "missing.py").symlink_to("not-here.py")
    (t / "loop.py").symlink_to("loop.py")

    original_open = type(secret).open

    def guard_open(path, *args, **kwargs):
        assert path.resolve() != secret.resolve(), f"outside fixture opened via {path}"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(type(secret), "open", guard_open)
    for path in ("outside.py", "external-dir/fixture.py", "../tree-neighbor/fixture.py",
                 str(secret), "missing.py", "loop.py", "src"):
        assert analysis.hallucination_checks(t, {"file": path, "line": 1}) == {"file_missing": True}
    assert analysis.hallucination_checks(t, {
        "file": "safe.py", "line": 1, "evidence": "`inside_fixture()` then `outside_fixture()`",
    }) == {"line_out_of_range": False, "quotes": 2, "quotes_found": 1}
    assert "outside_fixture()" not in analysis.tree_text(t)

def test_set_disposition_creates_the_sheet_and_records_the_outcome(tmp_path):
    rec = analysis.set_disposition(tmp_path, "src/a.py:0", "need-info", "waiting on the PVC decision")
    assert rec == {"issue": "src/a.py:0", "disposition": "need-info", "note": "waiting on the PVC decision"}
    assert (tmp_path / "grades.jsonl").read_text() == json.dumps(rec, sort_keys=True) + "\n"
    assert analysis.dispositions_by_issue(tmp_path) == {"src/a.py:0": "need-info"}


def test_set_disposition_updates_in_place_and_keeps_the_calibration_grade(tmp_path):
    (tmp_path / "grades.jsonl").write_text(json.dumps({"issue": "src/a.py:0", "grade": "real"}) + "\n")
    analysis.set_disposition(tmp_path, "src/a.py:0", "agree")
    assert json.loads((tmp_path / "grades.jsonl").read_text()) == {
        "issue": "src/a.py:0", "grade": "real", "disposition": "agree"}
    # A grade is not a disposition: the sheet keeps both, and each reader takes its own.
    assert analysis.grades_by_issue(tmp_path) == {"src/a.py:0": "real"}
    assert analysis.dispositions_by_issue(tmp_path) == {"src/a.py:0": "agree"}


def test_set_disposition_sorts_the_sheet_for_byte_stability(tmp_path):
    analysis.set_disposition(tmp_path, "src/b.py:0", "agree")
    analysis.set_disposition(tmp_path, "src/a.py:0", "disagree")
    lines = (tmp_path / "grades.jsonl").read_text().splitlines()
    assert [json.loads(l)["issue"] for l in lines] == ["src/a.py:0", "src/b.py:0"]


def test_set_disposition_rejects_an_unknown_outcome(tmp_path):
    with pytest.raises(Fail, match="not one of"):
        analysis.set_disposition(tmp_path, "src/a.py:0", "maybe")


def test_set_disposition_refuses_a_sheet_it_cannot_parse(tmp_path):
    (tmp_path / "grades.jsonl").write_text("{not json\n")
    with pytest.raises(Fail, match="grades.jsonl"):
        analysis.set_disposition(tmp_path, "src/a.py:0", "agree")
    # The sheet a human already wrote is left exactly as it was found.
    assert (tmp_path / "grades.jsonl").read_text() == "{not json\n"


def test_claim_grade_is_attempt_scoped_and_preserves_human_annotations(tmp_path):
    from types import SimpleNamespace

    from tests.test_compare_pr import gold_entry, make_home, make_run, member, write_claim_attempt

    home = make_home(tmp_path, [gold_entry("positive", titles=("one",))])
    run_id = "20260101-000001"
    old = {"issue": "verify/01/C01", "grade": "wrong", "note": "human", "disposition": "disagree"}
    other = {"issue": "legacy:0", "grade": "real", "extra": "keep"}
    rdir = make_run(home, run_id, grades=[old, other])
    blocks = [("unproven", "none", [member("pkg/a.go", 100, "confirmed", "one")]),
              ("not-real", "none", [member("pkg/a.go", 100, "confirmed", "two")])]
    for nn in ("01", "02"):
        write_claim_attempt(rdir / "verify" / nn, blocks)
    analysis.grade(home, SimpleNamespace(run=run_id, verify="02"))
    first = {g["issue"]: g for g in analysis.sheet_records(rdir)}
    assert first[old["issue"]] == old and first[other["issue"]] == other
    assert first["verify/02/C01"]["grade"] == ""
    assert first["verify/02/C01"]["gold_grade"] == "real"
    assert first["verify/02/C01"]["gold_expected_verdict"] == "real"
    assert "expected_verdict" not in first["verify/02/C01"]
    assert first["verify/02/C01"]["actual_verdict"] == "unproven"
    assert first["verify/02/C02"]["actual_verdict"] == "unproven"  # no recorded vote
    analysis.set_disposition(rdir, "verify/02/C01", "need-info", "new note")
    analysis.grade(home, SimpleNamespace(run=run_id, verify="01,02"))
    result = {g["issue"]: g for g in analysis.sheet_records(rdir)}
    assert result[old["issue"]]["grade"] == "wrong" and result[old["issue"]]["note"] == "human"
    assert result["verify/02/C01"]["disposition"] == "need-info"
    assert result["verify/02/C01"]["note"] == "new note" and len(result) == 7


@pytest.mark.parametrize("top_state", [None, {"status": "aborted"}])
def test_grade_preserves_legacy_audit_layout(tmp_path, top_state):
    from types import SimpleNamespace

    from tests.test_compare_pr import make_home, make_run, write_jsonl

    home = make_home(tmp_path)
    rdir = make_run(home, "20260101-000001")
    run_file = rdir / "run.json"
    run_file.write_text(json.dumps({**json.loads(run_file.read_text()), "target_state": {}}))
    if top_state is not None:
        (rdir / "state.json").write_text(json.dumps(top_state))
    fdir, vdir = rdir / "find/01", rdir / "verify/01"
    for directory, state in ((fdir, {"variant": "audit"}), (vdir, {"source": "find/01/candidates.jsonl"})):
        directory.mkdir(parents=True)
        (directory / "state.json").write_text(json.dumps(state))
    write_jsonl(vdir / "verified.jsonl", [{"id": "F1", "file": "pkg/a.go", "line": 34,
                                           "arm": "finder", "concern": "correctness", "title": "Bug",
                                           "upheld": True, "incomplete": False}])
    analysis.grade(home, SimpleNamespace(run=rdir.name, verify="01"))
    record, = analysis.sheet_records(rdir)
    assert record["issue"] == "pkg/a.go:1" and record["findings"][0]["verdict"] == "upheld"


@pytest.mark.parametrize("damage", [None, "missing_review_state", "missing_verify_ids",
                                    "missing_file", "unexpected_id", "bad_cost", "conflict"])
def test_fresh_child_spend_reconciles_ids_without_double_counting(tmp_path, damage):
    def write(rel, value):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    if damage != "missing_review_state":
        write("review/01/state.json", {"stage": "lite", "children": {"review-1": {"job": "gather"}}})
    write("verify/02/state.json", {} if damage == "missing_verify_ids"
          else {"children": {"verify-1": {"job": "merge"}}})
    write("review/01/gather/child.json", {"child_id": "review-1", "cost_usd": 1.25})
    if damage != "missing_file":
        write("verify/02/merge/child.json", {"child_id": "other" if damage == "unexpected_id" else "verify-1",
                                             "cost_usd": True if damage == "bad_cost" else 0.5})
    write("verify/02/copied/child.json", {"child_id": "review-1", "cost_usd": 9 if damage == "conflict" else 1.25})
    spend = analysis.fresh_child_spend(tmp_path, {"review": "01", "verify": "02"})
    assert spend["all_child_count"] == (1 if damage == "missing_file" else 2)
    assert spend["all_child_dollars"] == (1.75 if damage is None else None)
    assert spend["all_child_missing_cost"] == (1 if damage == "bad_cost" else 0)
    assert bool(spend["child_cost_issues"]) == (damage not in {None, "bad_cost"})
