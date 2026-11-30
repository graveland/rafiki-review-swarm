# tests: compare for PR runs - the configuration label, recall against the gold
# set, precision over the confirmed rows, spend and friction
"""What these tests pin down is what a calibration number is allowed to mean: the
configuration label moves when a lens or a resolved preset moves and not when the
packet merely differs; recall counts only the gold bugs that pin the run's own
head and only the issues the run actually showed, under the member of a bucket
that matched rather than its headline claim; a cost nothing reported stays null
instead of becoming a free run; and an unmeasured recall is null, never zero.
The runs here are hand-built directories: no stage, no daemon, no model.
"""

import json
from types import SimpleNamespace

import pytest

from review_swarm import analysis, pr_report
from review_swarm.common import Fail
from review_swarm.runs import Home

PROJECT = "mgo"
# A full sha whose prefix is the short commit the gold rows carry, as a run
# records the resolved head and a gold row the PR revision.
HEAD = "c2503dda" + "0" * 32
OTHER = "46906483" + "1" * 32

PANEL = ["review-pr:panel-1", "review-pr:panel-2"]
GATHER = "review-pr:gather"


def compare_legacy_pr(home, runs):
    return analysis.compare_pr(home, runs, reachability=False)


def grade_legacy(home, args):
    return analysis.grade(home, args, reachability=False)


def gold_entry(bug, commit=HEAD[:8], grade="real", locations=("pkg/a.go:100",), titles=("a title",)):
    return {"bug": bug, "grade": grade, "description": "what goes wrong",
            "locations": list(locations), "found_by": ["human:Verolop"],
            "titles": list(titles), "ref": "mgo-720", "commit": commit,
            "graded_by": "model:first-pass"}


def manifest(lens_shas=("aaa", "bbb"), versions=None, kind=None, total_tokens=10):
    versions = versions or {GATHER: 1, "review-pr:panel-1": 3, "review-pr:panel-2": 1}
    kind = kind or {GATHER: "fundi", "review-pr:panel-1": "claude", "review-pr:panel-2": "fundi"}
    return {"entries": [{"path": "packet/intent.md", "bytes": 4, "tokens": 1}],
            "total_tokens": total_tokens, "mode": "pr", "base": "b" * 40, "head": HEAD,
            "lenses_manifest_sha256": "f" * 64,
            "lenses": [{"name": f"lens-{i}", "sha256": s, "always": False}
                       for i, s in enumerate(lens_shas)],
            "seats": {name: {"version": versions[name], "kind": kind[name], "model": f"m-{name}",
                             "max_cost": 1, "context_window": None}
                      for name in sorted(versions)}}


def member(file, line, verdict, title="a finding", mid=None):
    return {"id": mid or f"{file}:{line}:{title}", "verdict": verdict, "seats": ["review-pr:verify-2"],
            "title": title, "file": file, "line": line, "claim": f"{title}: what goes wrong",
            "raised_by": ["review-pr:panel-2"], "source": "panel"}


def verdict_rows(rows):
    return [{"key": key, "verdict": verdict, "members": members, "votes": [],
             "title": members[0]["title"], "file": members[0]["file"], "line": members[0]["line"],
             "claim": members[0]["claim"], "raised_by": members[0]["raised_by"], "source": ["panel"]}
            for key, verdict, members in rows]


def make_home(tmp_path, gold=()):
    home = Home(tmp_path)
    pdir = home.projects / PROJECT
    (pdir / "gold").mkdir(parents=True)
    (pdir / "project.json").write_text(json.dumps({"name": PROJECT, "target": "~/nowhere"}) + "\n")
    if gold:
        with (pdir / "gold" / "mgo-720.jsonl").open("w") as fh:
            for e in gold:
                fh.write(json.dumps(e, sort_keys=True) + "\n")
    return home


def make_run(home, run_id, *, head=HEAD, packet_manifest=None, verdicts=(), grades=(), children=(),
             friction=(), target=None, review_attempt="01"):
    """A run directory as the stages leave it: run.json, the packet manifest the
    configuration label is read from, the newest verify attempt's verdicts, and
    whatever child metrics and friction the test needs."""
    rdir = home.runs / PROJECT / run_id
    (rdir / "packet").mkdir(parents=True)
    (rdir / "run.json").write_text(json.dumps({
        "run_id": run_id, "kind": "pr", "mode": "pr", "project": {"name": PROJECT},
        "target": target or str(home.path / "target"), "base": "b" * 40, "head": head,
        "tree": str(rdir / "tree")}) + "\n")
    if packet_manifest is not None:
        (rdir / "packet" / "manifest.json").write_text(
            json.dumps(packet_manifest, indent=1, sort_keys=True) + "\n")
    if verdicts:
        vdir = rdir / "verify" / "01"
        vdir.mkdir(parents=True)
        with (vdir / "verdicts.jsonl").open("w") as fh:
            for row in verdicts:
                fh.write(json.dumps(row, sort_keys=True) + "\n")
    if grades:
        with (rdir / "grades.jsonl").open("w") as fh:
            for g in grades:
                fh.write(json.dumps(g, sort_keys=True) + "\n")
    for stage, attempt, key, kid in children:
        cdir = rdir / stage / attempt / key
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "child.json").write_text(json.dumps(kid, sort_keys=True) + "\n")
    # A verify attempt, as the stage leaves it, has written verdicts and names the
    # review attempt it verified.
    for vdir in (rdir / "verify").glob("*") if (rdir / "verify").exists() else ():
        (vdir / "verdicts.jsonl").touch()
        if not (vdir / "state.json").exists():
            (vdir / "state.json").write_text(json.dumps({"review": review_attempt}) + "\n")
    if friction:
        with (rdir / "friction.jsonl").open("w") as fh:
            for e in friction:
                fh.write(json.dumps(e, sort_keys=True) + "\n")
    return rdir


def one_row(home, run_id):
    rows = compare_legacy_pr(home, [run_id])
    assert len(rows) == 1
    return rows[0]


# --- the configuration label ----------------------------------------------------


def test_the_configuration_label_is_the_same_for_the_same_lenses_and_seats(tmp_path):
    home = make_home(tmp_path)
    make_run(home, "20260101-000001", packet_manifest=manifest())
    # Same lens set and same resolved versions, different packet sizes and models:
    # the label is about the configuration, not about what the packet happened to
    # measure.
    other = manifest(total_tokens=999)
    for seat in other["seats"].values():
        seat["model"] = "a different model"
    make_run(home, "20260101-000002", packet_manifest=other)
    assert one_row(home, "20260101-000001")["config"] == one_row(home, "20260101-000002")["config"]


def test_the_configuration_label_changes_when_a_lens_sha_changes(tmp_path):
    home = make_home(tmp_path)
    make_run(home, "20260101-000001", packet_manifest=manifest(lens_shas=("aaa", "bbb")))
    make_run(home, "20260101-000002", packet_manifest=manifest(lens_shas=("aaa", "ccc")))
    assert one_row(home, "20260101-000001")["config"] != one_row(home, "20260101-000002")["config"]


def test_the_configuration_label_changes_when_a_resolved_preset_version_changes(tmp_path):
    home = make_home(tmp_path)
    make_run(home, "20260101-000001", packet_manifest=manifest())
    bumped = manifest(versions={GATHER: 1, "review-pr:panel-1": 4, "review-pr:panel-2": 1})
    make_run(home, "20260101-000002", packet_manifest=bumped)
    assert one_row(home, "20260101-000001")["config"] != one_row(home, "20260101-000002")["config"]


def test_a_run_that_never_gathered_has_no_configuration_label(tmp_path):
    home = make_home(tmp_path)
    make_run(home, "20260101-000001", packet_manifest=None)
    assert one_row(home, "20260101-000001")["config"] is None


# --- recall ---------------------------------------------------------------------


def test_recall_counts_only_the_gold_bugs_pinned_to_the_run_head(tmp_path):
    gold = [gold_entry("head-bug", locations=("pkg/a.go:100",)),
            gold_entry("other-commit-bug", commit=OTHER[:8], locations=("pkg/b.go:40",)),
            gold_entry("head-nit", grade="nit", locations=("pkg/c.go:7",))]
    home = make_home(tmp_path, gold)
    make_run(home, "20260101-000001", packet_manifest=manifest(), verdicts=verdict_rows([
        ("pkg/a.go:3", "confirmed", [member("pkg/a.go", 101, "confirmed")]),
        ("pkg/b.go:1", "confirmed", [member("pkg/b.go", 41, "confirmed")]),
        ("pkg/c.go:0", "confirmed", [member("pkg/c.go", 8, "confirmed")]),
    ]))
    row = one_row(home, "20260101-000001")
    assert row["gold_entries"] == 2 and row["gold_real"] == 1
    assert row["gold_matched"] == ["head-bug", "head-nit"]
    # The nit is reported as matched but is not credited: recall is over the real
    # bugs the head pins, so a matched nit cannot push it past 1.
    assert row["recall"] == 1.0


def test_recall_matches_a_member_of_a_bucket_not_only_its_representative(tmp_path):
    home = make_home(tmp_path, [gold_entry("buried-bug", locations=("pkg/a.go:100",))])
    # The bucket's headline claim sits in the same file but its own member is what
    # points at the gold location.
    make_run(home, "20260101-000001", packet_manifest=manifest(), verdicts=verdict_rows([
        ("pkg/a.go:0", "contested", [member("pkg/a.go", 4, "confirmed", title="headline"),
                                     member("pkg/a.go", 103, "contested", title="buried")]),
    ]))
    row = one_row(home, "20260101-000001")
    assert row["gold_matched"] == ["buried-bug"] and row["recall"] == 1.0


def test_a_refuted_or_incomplete_member_never_matches_gold(tmp_path):
    home = make_home(tmp_path, [gold_entry("gone-bug", locations=("pkg/a.go:100",))])
    make_run(home, "20260101-000001", packet_manifest=manifest(), verdicts=verdict_rows([
        ("pkg/a.go:3", "refuted", [member("pkg/a.go", 101, "refuted")]),
        ("pkg/a.go:6", "incomplete", [member("pkg/a.go", 190, "incomplete")]),
    ]))
    row = one_row(home, "20260101-000001")
    assert row["gold_matched"] == [] and row["recall"] == 0.0


def test_a_missing_or_unmeasured_recall_is_null_never_zero(tmp_path):
    home = make_home(tmp_path, [gold_entry("head-bug", locations=("pkg/a.go:100",)),
                                gold_entry("elsewhere", commit=OTHER[:8])])
    # No verify attempt ran: nothing was shown, so nothing was measured.
    make_run(home, "20260101-000001", packet_manifest=manifest())
    row = one_row(home, "20260101-000001")
    assert row["gold_real"] == 1 and row["recall"] is None and row["precision"] is None
    # A head that pins no real gold bug has no denominator either.
    make_run(home, "20260101-000002", head="f" * 40, packet_manifest=manifest(),
             verdicts=verdict_rows([
                 ("pkg/b.go:0", "confirmed", [member("pkg/b.go", 3, "confirmed")])]))
    assert one_row(home, "20260101-000002")["recall"] is None


# --- precision ------------------------------------------------------------------


def test_precision_is_the_confirmed_rows_matching_gold_or_graded_real(tmp_path):
    home = make_home(tmp_path, [gold_entry("head-bug", locations=("pkg/a.go:100",))])
    make_run(home, "20260101-000001", packet_manifest=manifest(),
             verdicts=verdict_rows([
                 ("pkg/a.go:3", "confirmed", [member("pkg/a.go", 105, "confirmed")]),
                 ("pkg/b.go:1", "confirmed", [member("pkg/b.go", 40, "confirmed", title="graded")]),
                 ("pkg/c.go:1", "confirmed", [member("pkg/c.go", 40, "confirmed", title="not graded")]),
                 ("pkg/d.go:1", "refuted", [member("pkg/d.go", 40, "refuted")]),
                 ("pkg/e.go:1", "contested", [member("pkg/e.go", 40, "contested")]),
             ]),
             grades=[{"issue": "pkg/b.go:1", "grade": "real"},
                     {"issue": "pkg/c.go:1", "grade": ""}])
    row = one_row(home, "20260101-000001")
    # Three confirmed rows, two of them accounted for: gold matched, and a sheet
    # grade of real. A refuted or contested row is not in the denominator.
    assert row["confirmed_rows"] == 3 and row["precision"] == round(2 / 3, 4)


def test_a_mixed_grade_counts_as_real_and_a_nit_does_not(tmp_path):
    home = make_home(tmp_path)
    make_run(home, "20260101-000001", packet_manifest=manifest(),
             verdicts=verdict_rows([
                 ("pkg/a.go:1", "confirmed", [member("pkg/a.go", 1, "confirmed", title="mixed")]),
                 ("pkg/b.go:1", "confirmed", [member("pkg/b.go", 1, "confirmed", title="nit")]),
             ]),
             grades=[{"issue": "pkg/a.go:1", "grade": "mixed"},
                     {"issue": "pkg/b.go:1", "grade": "nit"}])
    assert one_row(home, "20260101-000001")["precision"] == 0.5


# --- spend and friction ---------------------------------------------------------


def child(preset, cost=None, tin=None, tout=None):
    return {"preset": preset, "cost_usd": cost, "input_tokens": tin, "output_tokens": tout,
            "model_turns": 3}


def test_a_child_with_no_cost_reported_is_not_counted_as_a_free_child(tmp_path):
    home = make_home(tmp_path)
    make_run(home, "20260101-000001", packet_manifest=manifest(),
             children=[("review", "01", "panel-2", child("review-pr:panel-2", cost=0.25)),
                       ("verify", "01", "00-x-verify-2", child("review-pr:panel-2", cost=None)),
                       # A metric that is not a number is not a reported cost either.
                       ("verify", "01", "01-y-verify-2", child("review-pr:panel-2", cost=True))])
    row = one_row(home, "20260101-000001")
    assert row["fundi_dollars"] == 0.25 and row["children"] == 3 and row["children_no_cost"] == 2


def test_a_preset_the_manifest_does_not_name_is_never_assumed_fundi(tmp_path):
    home = make_home(tmp_path)
    make_run(home, "20260101-000001", packet_manifest=manifest(),
             children=[("review", "01", "panel-1", child("review-pr:panel-1", tin=10, tout=2)),
                       ("review", "01", "panel-2", child("review-pr:panel-2", cost=0.25, tin=999)),
                       # The manifest names neither of these presets, so the run
                       # records no kind for them: neither cost nor tokens are
                       # booked, and the run report shows them in the same
                       # "kind the run does not record" table.
                       ("verify", "01", "00-x-verify-9", child("review-pr:verify-9", cost=9.5, tin=5)),
                       ("verify", "01", "01-y-verify-9", child("", cost=1.0, tin=500, tout=100))])
    row = one_row(home, "20260101-000001")
    assert row["fundi_dollars"] == 0.25
    assert row["claude_tokens"] == 12     # only the named claude seat is summed
    assert row["children"] == 4 and row["children_unknown_kind"] == 2
    assert row["children_no_cost"] == 0


def test_a_named_preset_with_no_kind_is_a_fundi_seat(tmp_path):
    home = make_home(tmp_path)
    bare = manifest()
    del bare["seats"]["review-pr:panel-2"]["kind"]
    make_run(home, "20260101-000001", packet_manifest=bare,
             children=[("review", "01", "panel-2", child("review-pr:panel-2", cost=0.5))])
    row = one_row(home, "20260101-000001")
    assert row["fundi_dollars"] == 0.5 and row["children_unknown_kind"] == 0


def test_a_run_that_never_gathered_books_no_child_into_a_kind(tmp_path):
    home = make_home(tmp_path)
    make_run(home, "20260101-000001", packet_manifest=None,
             children=[("review", "01", "panel-2", child("review-pr:panel-2", cost=0.25, tin=10))])
    row = one_row(home, "20260101-000001")
    assert row["config"] is None and row["fundi_dollars"] is None and row["claude_tokens"] is None
    assert row["children_unknown_kind"] == 1


def test_a_run_where_nothing_reported_a_cost_has_no_dollar_figure(tmp_path):
    home = make_home(tmp_path)
    make_run(home, "20260101-000001", packet_manifest=manifest(),
             children=[("review", "01", "panel-2", child("review-pr:panel-2", cost=None))])
    assert one_row(home, "20260101-000001")["fundi_dollars"] is None


def test_claude_kind_tokens_are_summed_over_what_was_reported_only(tmp_path):
    home = make_home(tmp_path)
    make_run(home, "20260101-000001", packet_manifest=manifest(),
             children=[("review", "01", "panel-1", child("review-pr:panel-1", tin=100, tout=20)),
                       ("verify", "01", "00-x-verify-1", child("review-pr:panel-1", tin=None, tout=7))])
    assert one_row(home, "20260101-000001")["claude_tokens"] == 127


def test_a_claude_run_that_reported_no_tokens_has_no_token_figure(tmp_path):
    home = make_home(tmp_path)
    make_run(home, "20260101-000001", packet_manifest=manifest(),
             children=[("review", "01", "panel-1", child("review-pr:panel-1", tin=None, tout=None))])
    assert one_row(home, "20260101-000001")["claude_tokens"] is None


def test_friction_is_counted_and_rows_are_sorted_by_run_id(tmp_path):
    home = make_home(tmp_path)
    make_run(home, "20260101-000002", packet_manifest=manifest(),
             friction=[{"stage": "gather", "kind": "spawn-error", "note": "one"}])
    make_run(home, "20260101-000001", packet_manifest=manifest())
    rows = compare_legacy_pr(home, ["20260101-000002", "20260101-000001"])
    assert [r["run"] for r in rows] == ["20260101-000001", "20260101-000002"]
    assert [r["friction"] for r in rows] == [0, 1]


# --- errors stay errors ---------------------------------------------------------


def test_a_verdict_row_without_members_is_a_fail_not_a_zero(tmp_path):
    home = make_home(tmp_path, [gold_entry("head-bug")])
    rdir = make_run(home, "20260101-000001", packet_manifest=manifest())
    (rdir / "verify" / "01").mkdir(parents=True)
    (rdir / "verify" / "01" / "verdicts.jsonl").write_text(json.dumps({"key": "pkg/a.go:3"}) + "\n")
    with pytest.raises(Fail):
        compare_legacy_pr(home, ["20260101-000001"])


def test_a_gold_line_that_does_not_parse_stops_the_comparison(tmp_path):
    home = make_home(tmp_path)
    (home.projects / PROJECT / "gold" / "mgo-720.jsonl").write_text("{not json}\n")
    make_run(home, "20260101-000001", packet_manifest=manifest())
    with pytest.raises(Fail):
        compare_legacy_pr(home, ["20260101-000001"])


def test_an_unknown_run_is_a_fail(tmp_path):
    home = make_home(tmp_path)
    with pytest.raises(Fail):
        compare_legacy_pr(home, ["20260101-999999"])


def test_only_the_graded_attempts_spend_and_friction_count(tmp_path):
    # A rerun leaves the abandoned review attempt 01 in the run. The grade comes
    # from verify 01, which verified review 02, so 01's child and its friction
    # belong to no grade; an untagged operator note is counted apart.
    home = make_home(tmp_path)
    make_run(home, "20260101-000001", packet_manifest=manifest(), review_attempt="02",
             children=[("review", "01", "panel-2", child("review-pr:panel-2", cost=9.0)),
                       ("review", "02", "panel-2", child("review-pr:panel-2", cost=0.25)),
                       ("verify", "01", "00-x-verify-2", child("review-pr:panel-2", cost=0.5))],
             friction=[{"stage": "gather", "kind": "self", "note": "g"},
                       {"stage": "review", "attempt": "01", "kind": "parse-error", "note": "old"},
                       {"stage": "review", "attempt": "02", "kind": "parse-error", "note": "new"},
                       {"stage": "verify-pr", "attempt": "01", "kind": "self", "note": "v"},
                       {"kind": "operator", "note": "untagged"}])
    row = one_row(home, "20260101-000001")
    assert row["review"] == "02" and row["verify"] == "01"
    assert row["fundi_dollars"] == 0.75 and row["children"] == 2
    assert row["friction"] == 3 and row["friction_untagged"] == 1


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def write_claim_attempt(vdir, blocks, *, review="01", seats=None, config=None):
    """Minimal published shape for grade/compare tests, not an acceptance ballot."""
    from review_swarm.pr_claims import LEGACY_FORMAT as FORMAT, snapshot_rows

    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "state.json").write_text(json.dumps({
        "format": FORMAT, "stage": "lite", "review": review,
        "source": f"review/{review}/candidates.jsonl", "seats": seats or {}, "config": config or {},
    }))
    raw, claims, verdicts = [], [], []
    blocks = list(blocks)
    for i, (outcome, severity, members) in enumerate(blocks, 1):
        top = members[0]
        ids = [f"R{j:06d}" for j in range(len(raw) + 1, len(raw) + len(members) + 1)]
        raw.extend(members)
        claim = {"id": f"C{i:02d}", "title": top["title"], "file": top["file"], "line": top["line"],
                 "mechanism": "wrong counter", "consequence": "extra work", "members": ids,
                 "representative": ids[0], "fallback": False}
        claims.append(claim)
        verdicts.append({**{k: v for k, v in claim.items() if k != "fallback"}, "format": FORMAT,
                         "verdict": outcome, "severity": severity, "raised_severity": "S2", "sources": [],
                         "raised_by": [], "votes": [], "same_family": False, "family_fallback": False})
    (vdir / "merge.json").write_text(json.dumps({"format": FORMAT, "rows": snapshot_rows(raw, []),
                                                "claims": claims, "notes": []}))
    write_jsonl(vdir / "verdicts.jsonl", verdicts)
    return raw


@pytest.mark.parametrize(("status", "artifact"), [
    ("lite-running", "no-attempt"),
    ("lite-running", "bad-state"),
    ("lite-failed", "state-only"),
    ("aborted", "state-only"),
    ("lite-failed", "complete"),
    ("aborted", "complete"),
])
def test_incomplete_lite_is_refused_before_metrics_or_artifact_errors(tmp_path, status, artifact):
    home = make_home(tmp_path)
    rdir = make_run(home, "20260101-000001", grades=[{"issue": "verify/01/C01", "disposition": "disagree"}])
    vdir = rdir / "verify/01"
    (rdir / "state.json").write_text(json.dumps({"status": status}))
    if artifact != "no-attempt":
        write_claim_attempt(vdir, [])
        if artifact != "complete":
            (vdir / "merge.json").unlink()
            (vdir / "verdicts.jsonl").unlink()
        if artifact == "bad-state":
            (vdir / "state.json").write_text("{")
    out = tmp_path / "report.md"
    # Neither successful metrics nor a lower-level parse error can mask the
    # lifecycle refusal. Existing annotations and partial artifacts stay intact.
    before = {p: p.read_bytes() for p in rdir.rglob("*") if p.is_file()}
    message = f"status is {status!r}.*lite is incomplete"
    with pytest.raises(Fail, match=message):
        one_row(home, rdir.name)
    with pytest.raises(Fail, match=message):
        pr_report.write_report(rdir, out)
    with pytest.raises(Fail, match=message):
        grade_legacy(home, SimpleNamespace(run=rdir.name, verify="01"))
    assert not out.exists()
    assert {p: p.read_bytes() for p in rdir.rglob("*") if p.is_file()} == before


def test_claim_metrics_use_exact_members_and_separate_classification(tmp_path):
    run_id = "20260101-000001"

    def case(slug, case, title, outcome, **extra):
        return dict(gold_entry(slug, titles=(title,)), case=case, base="b" * 8,
                    expected_verdict=outcome, **extra)

    gold = [gold_entry("positive", titles=("introduced member",)),
            case("bad", "C", "coincidental", "not-real"),
            case("old", "D", "pre-existing issue", "pre-existing"),
            case("bad", "S2-30", "different historical title", "not-real"),
            case("old", "S2-53", "another old issue title", "pre-existing"),
            case("missing", "F", "unreported", "introduced"),
            dict(case("unproven", "B", "maybe", "introduced"), locations=["pkg/b.go:100"]),
            dict(case("disputed", "A", "disputed", "introduced"), locations=["pkg/c.go:100"]),
            dict(case("different-base", "G", "wrong base", "introduced"), base="abcd")]
    home = make_home(tmp_path, gold)
    rdir = make_run(home, run_id, packet_manifest=manifest(),
                    grades=[{"issue": "verify/02/C02", "grade": "real", "disposition": "disagree"},
                            {"issue": "verify/01/C02", "grade": "real"}],
                    children=[("review", "01", "abandoned", child(GATHER, cost=9)),
                              ("review", "03", "gather", dict(child(GATHER, cost=0), child_id="g1")),
                              ("verify", "02", "dup", dict(child(GATHER, cost=0), child_id="g1")),
                              ("verify", "02", "new", child("verifier", cost=None, tin=10, tout=5))],
                    friction=[{"stage": "lite", "attempt": n} for n in ["01", "02", "03"]] +
                             [{"stage": "verify-pr", "attempt": n} for n in ["02", "03"]])

    def finding(title, file="pkg/a.go"):
        return member(file, 100, "confirmed", title)

    vdir = rdir / "verify" / "02"
    write_claim_attempt(vdir, [
        ("introduced", "S2", [finding("headline", "elsewhere.go"), finding("introduced member")]),
        ("introduced", "S3", [finding("coincidental")]),
        ("pre-existing", "S2", [finding("pre-existing issue")]),
        ("not-real", "none", [finding("no match", "elsewhere.go")]),
        ("unproven", "none", [finding("maybe", "pkg/b.go")]),
        ("contested", "none", [finding("disputed", "pkg/c.go")]),
    ], review="03", seats={"verifier": {"kind": "claude", "version": 4}})
    r = one_row(home, run_id)
    assert r["format"] == "claim-v1"
    assert r["review"] == "03" and r["friction"] == 2
    assert r["verdict_counts"] == {"introduced": 2, "incomplete": 0, "pre-existing": 1, "not-real": 1, "unproven": 1,
                                   "contested": 1}
    assert r["raw_rows"] == 7 and r["distinct_claims"] == 6
    assert r["precision_numerator"] == 1 and r["precision_denominator"] == 2
    assert r["gold_detected"] == ["positive"] and r["recall"] is None
    assert r["gold_positives_measured"] == 3 and r["classification_accuracy"] is None
    assert "confirmed_rows" not in r
    assert r["all_child_dollars"] is None and r["all_child_missing_cost"] == 1 and r["all_child_count"] == 2
    assert r["fundi_dollars"] == 0 and r["claude_tokens"] == 15
    cases = {c["case"]: c for c in r["classification"]}
    assert cases["C"]["observed"] == ["introduced"] and cases["S2-30"]["observed"] == ["introduced"]
    assert cases["D"]["observed"] == ["pre-existing"] == cases["S2-53"]["observed"]
    assert cases["F"]["status"] == "unaligned" and "G" not in cases
    p = vdir / "new" / "child.json"
    p.write_text(json.dumps(child("verifier", cost=0, tin=10, tout=5)))
    assert one_row(home, run_id)["all_child_dollars"] == 0


def test_incomplete_claim_grade_and_comparison_keep_exact_classification(tmp_path):
    gold = [dict(gold_entry(slug, titles=(slug,)), expected_verdict=expected)
            for slug, expected in [("missed safeguard", "incomplete"), ("new consequence", "introduced"),
                                   ("refuted safeguard", "not-real")]]
    home = make_home(tmp_path, gold)
    run_id = "20260101-000001"
    key = "verify/01/C01"
    rdir = make_run(home, run_id, grades=[{"issue": key, "grade": "real", "expected_verdict": "incomplete"}])
    write_claim_attempt(rdir / "verify/01", [
        ("incomplete", "S2", [member("pkg/a.go", 100, "confirmed", e["bug"])]) for e in gold
    ])
    grade_legacy(home, SimpleNamespace(run=run_id, verify="01"))
    records = analysis.sheet_records(rdir, validate_claim_annotations=True)
    claim = next(g for g in records if g["issue"] == key)
    assert claim["gold_expected_verdict"] == claim["actual_verdict"] == claim["expected_verdict"] == "incomplete"
    row = one_row(home, run_id)
    assert row["verdict_counts"]["incomplete"] == 3
    assert row["precision_numerator"] == 2 and row["precision_denominator"] == 3
    assert row["incomplete_with_grade_or_exact_gold"] == 3 and row["incomplete_without_grade_or_exact_gold"] == 0
    assert row["recall"] == 1 and row["gold_detected"] == ["missed safeguard", "new consequence"]
    assert row["classification_correct"] == 1
    assert all(c["observed"] == ["incomplete"] for c in row["classification"])

    claim["grade"] = "wrong"
    write_jsonl(rdir / "grades.jsonl", records)
    row = one_row(home, run_id)
    assert row["alignment_suggestions"]["C01"]["rejected"]
    assert row["precision_numerator"] == 1 and row["gold_detected"] == ["new consequence"]


def test_empty_claim_attempt_is_measured_and_missing_verdict_is_corruption(tmp_path):
    home = make_home(tmp_path, [gold_entry("positive")])
    run_id = "20260101-000001"
    rdir = make_run(home, run_id, packet_manifest=manifest())
    vdir = rdir / "verify" / "01"
    write_claim_attempt(vdir, [])
    r = one_row(home, run_id)
    assert r["recall"] == 0 and r["precision"] is None and r["raw_rows"] == r["distinct_claims"] == 0
    assert set(r["verdict_counts"].values()) == {0} and len(r["verdict_counts"]) == 6
    (vdir / "verdicts.jsonl").unlink()
    with pytest.raises(Fail, match="verdicts.jsonl"):
        one_row(home, run_id)


def test_unknown_attempt_format_fails_even_without_verdicts(tmp_path):
    home = make_home(tmp_path)
    run_id = "20260101-000001"
    vdir = make_run(home, run_id) / "verify" / "01"
    vdir.mkdir(parents=True)
    (vdir / "state.json").write_text('{"format":"future"}')
    with pytest.raises(Fail, match="state.json.*unknown verify format"):
        one_row(home, run_id)


def test_claim_config_versions_and_effective_options_do_not_change_legacy_label(tmp_path):
    home = make_home(tmp_path)
    m = manifest()
    for i, version, budget in ((0, None, None), (1, 1, 1), (2, 2, 1), (3, 2, 2)):
        rdir = make_run(home, f"20260101-00000{i}", packet_manifest=m)
        if version:
            write_claim_attempt(rdir / "verify" / "01", [], config={"per_claim": budget},
                                seats={"review-merge:merge": {"version": version}})
    rows = compare_legacy_pr(home, [f"20260101-00000{i}" for i in range(4)])
    assert rows[0]["config"] == analysis.config_label(m)
    assert len({r["config"] for r in rows}) == 4


def test_legacy_lite_pre_existing_gold_does_not_boost_confirmed_precision(tmp_path):
    gold = [dict(gold_entry("pre-existing"), expected_verdict="pre-existing", base="bbbbbbbb")]
    home = make_home(tmp_path, gold)
    run_id = "20260101-000001"
    rdir = make_run(home, run_id, verdicts=verdict_rows([
        ("pkg/a.go:3", "confirmed", [member("pkg/a.go", 100, "confirmed")]),
    ]))
    (rdir / "verify" / "01" / "state.json").write_text('{"stage":"lite","review":"01"}')
    row = one_row(home, run_id)
    assert row["format"] == "legacy" and row["confirmed_rows"] == 1
    assert row["precision"] == 0 and row["gold_matched"] == [] and row["gold_real"] == 0


def test_legacy_lite_incomplete_gold_counts_as_positive(tmp_path):
    gold = [dict(gold_entry("safeguard gap"), expected_verdict="incomplete", base="bbbbbbbb")]
    home = make_home(tmp_path, gold)
    run_id = "20260101-000001"
    rdir = make_run(home, run_id, verdicts=verdict_rows([
        ("pkg/a.go:3", "confirmed", [member("pkg/a.go", 100, "confirmed")]),
    ]))
    (rdir / "verify" / "01" / "state.json").write_text('{"stage":"lite","review":"01"}')
    row = one_row(home, run_id)
    assert row["format"] == "legacy" and row["gold_real"] == 1
    assert row["gold_matched"] == ["safeguard gap"] and row["precision"] == row["recall"] == 1


def test_location_only_and_conflicting_members_do_not_establish_claim_identity(tmp_path):
    home = make_home(tmp_path, [gold_entry("alpha", titles=("Exact alpha",)),
                                gold_entry("beta", grade="wrong", titles=("Exact beta",),
                                           locations=("other.go:100",))])
    run_id = "20260101-000001"
    rdir = make_run(home, run_id)
    vdir = rdir / "verify" / "01"
    write_claim_attempt(vdir, [
        ("introduced", "S2", [member("pkg/a.go", 100, "confirmed", "Unrelated title")]),
        ("introduced", "S2", [member("pkg/a.go", 100, "confirmed", "Exact alpha"),
                              member("other.go", 100, "confirmed", "Exact beta")]),
    ])
    row = one_row(home, run_id)
    assert row["precision"] is None and row["recall"] is None
    assert row["classification_correct"] is None and row["classification_accuracy"] is None
    assert row["introduced_without_grade_or_exact_gold"] == 2
    assert row["alignment_suggestions"]["C01"]["nearby"] == {"alpha": ["R000001"]}
    assert row["alignment_suggestions"]["C02"]["ambiguous"]


@pytest.mark.parametrize("legacy_null", [False, True])
def test_human_real_grade_counts_even_near_negative_gold(tmp_path, legacy_null):
    gold = [dict(gold_entry(slug, titles=(slug,)), expected_verdict=verdict)
            for slug, verdict in [("negative", "not-real"), ("old", "pre-existing")]]
    home = make_home(tmp_path, gold)
    run_id = "20260101-000001"
    rdir = make_run(home, run_id, grades=[{"issue": "verify/01/C01", "grade": "wrong"}])
    write_claim_attempt(rdir / "verify/02", [
        ("introduced", "S2", [member("pkg/a.go", 100, "confirmed", title)])
        for title in ("new wording", "negative", "old")
    ])
    args = SimpleNamespace(run=run_id, verify="02")
    grade_legacy(home, args)
    assert one_row(home, run_id)["precision_numerator"] == 0
    records = analysis.sheet_records(rdir)
    for r in records[1:]:
        assert "expected_verdict" not in r
        r.update(grade="real", graded_by="reviewer", disposition="agree")
        if legacy_null:
            r["expected_verdict"] = None
    write_jsonl(rdir / "grades.jsonl", records)
    grade_legacy(home, args)
    saved = analysis.sheet_records(rdir)
    assert saved[0] == records[0] and all(r["disposition"] == "agree" for r in saved[1:])
    row = one_row(home, run_id)
    assert row["precision"] == 0.3333 and row["precision_numerator"] == 1
    assert row["introduced_with_grade_or_exact_gold"] == 3
    assert row["gold_detected"] == []
    assert set(row["alignment_suggestions"]["C01"]["nearby"]) == {"negative", "old"}


@pytest.mark.parametrize("actual, expected_recall, expected_correct", [("introduced", 1, 1), ("unproven", 0, 0)])
def test_human_bug_aligns_semantic_rewording_without_using_location(tmp_path, actual, expected_recall,
                                                               expected_correct):
    home = make_home(tmp_path, [dict(gold_entry("known"), base="b" * 8)])
    run_id = "20260101-000001"
    key = "verify/01/C01"
    rdir = make_run(home, run_id, grades=[{"issue": key, "grade": "real", "bug": "known",
                                         "graded_by": "gold:old-import"}])
    write_claim_attempt(rdir / "verify/01", [(actual, "S2" if actual == "introduced" else "none",
                                             [member("other.go", 1, "confirmed", "reworded")])])
    assert one_row(home, run_id)["recall"] is None
    write_jsonl(rdir / "grades.jsonl", [{"issue": key, "grade": "real", "bug": "known"}])
    row = one_row(home, run_id)
    assert row["recall"] == expected_recall and row["classification_accuracy"] == expected_correct
    assert row["classification"][0]["observed"] == [actual]
    assert row["classification"][0]["status"] == "matched"


@pytest.mark.parametrize("bug, issue", [(None, None), ("other", "conflicts with an exact"),
                                        ("wrong-base", "revision-matched gold")])
def test_nearby_suggestions_do_not_override_exact_title_or_corrupt_reviewed_alignment(tmp_path, bug, issue):
    gold = [dict(gold_entry("exact", titles=("Exact title",)), fingerprints=None, ids=None),
            dict(gold_entry("other", locations=("other.go:100",)), expected_verdict="not-real"),
            dict(gold_entry("wrong-base"), base="a" * 8)]
    home = make_home(tmp_path, gold)
    run_id = "20260101-000001"
    rdir = make_run(home, run_id, grades=[{"issue": "verify/01/C01", "grade": "real", "bug": bug}])
    write_claim_attempt(rdir / "verify/01", [
        ("introduced", "S2", [member("pkg/a.go", 100, "confirmed", "Exact title"),
                              member("other.go", 100, "confirmed", "Nearby but unrelated")]),
    ])
    row = one_row(home, run_id)
    proposal = row["alignment_suggestions"]["C01"]
    assert proposal["nearby"] == {"other": ["R000002"]}
    if issue:
        assert issue in proposal["alignment_issue"] and proposal["ambiguous"]
        assert row["precision"] == (0 if bug == "other" else 1) and row["recall"] is None
        assert row["gold_matched"] == row["gold_detected"] == []
        assert row["classification"][0]["status"] == "ambiguous"
    else:
        assert proposal["bug"] == "exact" and not proposal["ambiguous"]
        assert row["precision"] == 1 and row["recall"] == 1
        assert [c["status"] for c in row["classification"]] == ["matched", "unaligned"]


@pytest.mark.parametrize("bug, grade", [("neg", "real"), ("neg", "wrong"), ("bogus", "wrong")])
def test_reviewed_conflict_with_exact_positive(tmp_path, bug, grade):
    gold = [dict(gold_entry("neg", grade="wrong", titles=("Neg",)), case="N", expected_verdict="not-real"),
            dict(gold_entry("pos", titles=("Pos",)), case="P", expected_verdict="introduced")]
    home = make_home(tmp_path, gold)
    run_id = "20260101-000001"
    rdir = make_run(home, run_id)
    write_claim_attempt(rdir / "verify/01", [("introduced", "S2", [member("b.go", 9, "confirmed", "Pos")])])
    args = SimpleNamespace(run=run_id, verify="01")
    grade_legacy(home, args)
    records = analysis.sheet_records(rdir)
    claim = next(r for r in records if r["issue"] == "verify/01/C01")
    claim.update(bug=bug, grade=grade, note="Reviewed mechanism and consequence.")
    write_jsonl(rdir / "grades.jsonl", records)
    grade_legacy(home, args)
    assert claim in analysis.sheet_records(rdir)

    row = one_row(home, run_id)
    assert row["precision"] == row["precision_numerator"] == 0
    assert row["precision_denominator"] == 1
    assert row["recall"] is row["classification_accuracy"] is None
    assert row["gold_matched"] == row["gold_detected"] == []
    proposal = row["alignment_suggestions"]["C01"]
    assert proposal["bug"] is None and proposal["reviewed_bug"] == bug
    if bug == "neg":
        assert proposal["ambiguous"] and not proposal["rejected"]
        assert proposal["alignment_issue"] == "reviewed bug conflicts with an exact member identity"
        assert [c["status"] for c in row["classification"]] == ["ambiguous", "ambiguous"]
    else:
        assert proposal["rejected"] and not proposal["ambiguous"]
        assert "reviewed bug is not in the run's revision-matched gold" in proposal["alignment_issue"]
        assert "alignment rejected by human grade" in proposal["alignment_issue"]
        assert [c["status"] for c in row["classification"]] == ["unaligned", "unaligned"]
    assert all(c["observed"] == [] for c in row["classification"])


def test_legacy_negative_gold_does_not_shadow_a_positive_location_hit(tmp_path):
    home = make_home(tmp_path, [gold_entry("positive"),
                                dict(gold_entry("negative"), expected_verdict="not-real")])
    run_id = "20260101-000001"
    make_run(home, run_id, verdicts=verdict_rows([
        ("pkg/a.go:3", "confirmed", [member("pkg/a.go", 100, "confirmed")]),
    ]))
    row = one_row(home, run_id)
    assert row["recall"] == row["precision"] == 1 and row["gold_matched"] == ["positive"]


@pytest.mark.parametrize("conflicting", [False, True])
def test_a_reviewed_negative_bug_never_credits_an_introduction(tmp_path, conflicting):
    gold = [dict(gold_entry("old", titles=("old wording",)), case="D", expected_verdict="pre-existing")]
    if conflicting:
        gold.append(dict(gold[0], case="E", expected_verdict="introduced"))
    home = make_home(tmp_path, gold)
    run_id = "20260101-000001"
    rdir = make_run(home, run_id, grades=[{"issue": "verify/01/C01", "grade": "real", "bug": "old"}])
    write_claim_attempt(rdir / "verify/01", [
        ("introduced", "S2", [member("other.go", 1, "confirmed", "updated wording")]),
    ])
    row = one_row(home, run_id)
    assert row["recall"] is None and row["gold_detected"] == []
    if conflicting:
        assert row["precision"] == 0 and row["classification_accuracy"] is None
        assert row["gold_matched"] == []
        assert all(c["status"] == "ambiguous" for c in row["classification"])
    else:
        assert row["precision"] == 0 and row["classification_accuracy"] == 0
        assert row["classification"][0]["observed"] == ["introduced"]


@pytest.mark.parametrize("review", [{"grade": "wrong"}, {"grade": "nit"},
                                    {"grade": "real", "expected_verdict": "not-real"}])
@pytest.mark.parametrize("actual", ["introduced", "not-real"])
def test_human_negative_rejects_positive_alignment_then_review_measures_miss(tmp_path, review, actual):
    gold = [dict(gold_entry("known", titles=("Exact",)), case="A", expected_verdict="introduced")]
    home = make_home(tmp_path, gold)
    run_id = "20260101-000001"
    rdir = make_run(home, run_id)
    write_claim_attempt(rdir / "verify/01", [
        (actual, "S2" if actual == "introduced" else "none", [member("pkg/a.go", 100, "confirmed", "Exact")]),
    ])
    args = SimpleNamespace(run=run_id, verify="01")
    grade_legacy(home, args)
    key = "verify/01/C01"
    sheet = rdir / "grades.jsonl"
    claim = next(g for g in analysis.sheet_records(rdir) if g["issue"] == key)
    assert claim["grade"] == "" and "bug" not in claim and "graded_by" not in claim
    assert claim["gold_grade"] == "real" and claim["gold_bug"] == "known"
    analysis.set_disposition(rdir, key, "disagree")
    row = one_row(home, run_id)
    assert row["classification_accuracy"] == (actual == "introduced") and row["gold_matched"] == ["known"]
    assert row["precision"] == (1 if actual == "introduced" else None)

    records = analysis.sheet_records(rdir)
    next(g for g in records if g["issue"] == key).update(review, bug="known")
    write_jsonl(sheet, records)
    row = one_row(home, run_id)
    assert row["precision"] == (0 if actual == "introduced" else None)
    assert row["recall"] is row["classification_accuracy"] is None
    assert row["gold_matched"] == row["gold_detected"] == []
    assert row["alignment_suggestions"]["C01"]["rejected"]
    case = row["classification"][0]
    assert case["status"] == "unaligned" and case["observed"] == [] and case["suggestions"] == ["C01"]

    next(g for g in records if g["issue"] == "verify/01/gold/case/A")["alignment_review"] = "missing"
    write_jsonl(sheet, records)
    grade_legacy(home, args)
    row = one_row(home, run_id)
    assert row["recall"] == 0
    assert row["classification_accuracy"] == 0 and row["classification"][0]["status"] == "missing"
    saved = next(g for g in analysis.sheet_records(rdir) if g["issue"] == key)
    assert all(saved[k] == v for k, v in review.items()) and saved["disposition"] == "disagree"


@pytest.mark.parametrize("expected, review", [
    ("not-real", {"grade": "wrong"}),
    ("pre-existing", {"grade": "nit"}),
    ("not-real", {"grade": "real", "expected_verdict": "not-real"}),
])
@pytest.mark.parametrize("false_introduction", [False, True])
def test_human_negative_preserves_negative_gold_classification(tmp_path, expected, review, false_introduction):
    gold = [dict(gold_entry("negative", titles=("Negative",)), case="N", expected_verdict=expected),
            dict(gold_entry("positive", titles=("Positive",)), case="P")]
    home = make_home(tmp_path, gold)
    run_id = "20260101-000001"
    rdir = make_run(home, run_id, grades=[{"issue": "verify/01/C01", **review}])
    actual = "introduced" if false_introduction else expected
    write_claim_attempt(rdir / "verify/01", [
        (actual, "S2" if actual == "introduced" else "none", [member("pkg/a.go", 100, "confirmed", "Negative")]),
        ("introduced", "S2", [member("pkg/a.go", 101, "confirmed", "Positive")]),
    ])
    row = one_row(home, run_id)
    assert row["classification_accuracy"] == row["precision"] == (0.5 if false_introduction else 1)
    assert row["recall"] == 1 and row["gold_detected"] == ["positive"]
    assert row["gold_matched"] == ["negative", "positive"]
    assert row["classification_cases_measured"] == 2
    case = row["classification"][0]
    assert case["status"] == "matched" and case["observed_by_claim"] == {"C01": actual}
    assert not row["alignment_suggestions"]["C01"]["rejected"]


def test_legacy_claim_seed_does_not_infer_human_grade_from_changed_gold(tmp_path):
    gold = [gold_entry("known", grade="mixed", titles=("Exact",)),
            gold_entry("other", grade="wrong", titles=("Different",))]
    home = make_home(tmp_path, gold)
    gold_path = home.projects / PROJECT / "gold/mgo-720.jsonl"
    gold_bytes = gold_path.read_bytes()
    run_id = "20260101-000001"
    key = "verify/01/C01"
    seed = {"gold_expected_verdict": "introduced", "gold_cases": ["known"], "alignment": {"bug": "known"}}
    old = {"issue": key, "grade": "real", "bug": "known", "graded_by": "gold:mgo-720", **seed}
    rdir = make_run(home, run_id, grades=[old])
    write_claim_attempt(rdir / "verify/01", [
        ("introduced", "S2", [member("pkg/a.go", 102, "confirmed", "Reworded")]),
    ])
    args = SimpleNamespace(run=run_id, verify="01")
    assert one_row(home, run_id)["precision"] is None
    grade_legacy(home, args)
    assert one_row(home, run_id)["precision"] is None
    assert "unconfirmed gold seed" in (rdir / "grades.md").read_text()
    records = analysis.sheet_records(rdir)
    claim = next(g for g in records if g["issue"] == key)
    assert all(claim[k] == old[k] for k in ("grade", "bug", "graded_by"))
    assert claim["legacy_gold_seed"] == seed
    claim.update(bug="other", grade="real")
    write_jsonl(rdir / "grades.jsonl", records)
    assert one_row(home, run_id)["gold_matched"] == []
    claim["graded_by"] = "reviewer"
    write_jsonl(rdir / "grades.jsonl", records)
    row = one_row(home, run_id)
    assert row["gold_matched"] == ["other"] and row["gold_detected"] == []
    assert row["precision"] == 0 and row["recall"] is None
    assert gold_path.read_bytes() == gold_bytes


def test_explicit_missing_case_measures_nonempty_recall_and_survives_regrade(tmp_path):
    gold = [dict(gold_entry("reported", titles=("Exact",)), case="A"),
            dict(gold_entry("omitted", titles=("Omitted",), locations=("omitted.go:55",)),
                 case="B", description="B drops a row")]
    home = make_home(tmp_path, gold)
    run_id = "20260101-000001"
    unrelated = {"issue": "verify/01/C01", "grade": "wrong", "disposition": "agree"}
    other_attempt = {"issue": "verify/01/gold/case/B", "alignment_review": "missing"}
    rdir = make_run(home, run_id, grades=[unrelated, other_attempt])
    write_claim_attempt(rdir / "verify/02", [
        ("introduced", "S2", [member("pkg/a.go", 100, "confirmed", "Exact")]),
    ])
    args = SimpleNamespace(run=run_id, verify="02")
    grade_legacy(home, args)
    row = one_row(home, run_id)
    assert row["recall"] is None and row["classification_accuracy"] is None
    assert row["classification"][1]["status"] == "unaligned"
    sheet_md = (rdir / "grades.md").read_text()
    for detail in ("verify/02/gold/case/B", "Expected verdict: introduced", "Description: B drops a row",
                   "Titles: Omitted", "Locations: omitted.go:55", "Mechanism: wrong counter",
                   "Consequence: extra work", "R000001 at pkg/a.go:100: Exact", "Evidence: Exact: what goes wrong"):
        assert detail in sheet_md
    records = analysis.sheet_records(rdir)
    missing = next(g for g in records if g["issue"] == "verify/02/gold/case/B")
    assert missing["alignment_review"] == ""
    missing.update(alignment_review="missing", note="Reviewed every claim; none reports B.")
    write_jsonl(rdir / "grades.jsonl", records)
    grade_legacy(home, args)
    saved = analysis.sheet_records(rdir)
    assert unrelated in saved and other_attempt in saved and missing in saved
    row = one_row(home, run_id)
    assert row["raw_rows"] == 1 and row["gold_detected"] == ["reported"]
    assert row["recall"] == row["classification_accuracy"] == 0.5
    assert row["classification"][1]["status"] == "missing" and row["classification"][1]["reviewed_missing"]
    assert row["classification"][1]["observed"] == []


@pytest.mark.parametrize("reviewed, second_title", [
    ("alpha", None), ("beta", None), ("alpha", "Beta only"), ("alpha", "Alpha only"),
])
@pytest.mark.parametrize("beta_fields", [
    {"grade": "wrong"}, {"expected_verdict": "not-real"}, {"expected_verdict": "pre-existing"},
], ids=["legacy-wrong", "not-real", "pre-existing"])
def test_reviewed_bug_resolves_shared_exact_identity_but_not_a_distinct_member(
        tmp_path, reviewed, second_title, beta_fields):
    overmerge = second_title is not None
    gold = [gold_entry("alpha", titles=("Shared", "Alpha only")),
            {**gold_entry("beta", titles=("Shared", "Beta only")), **beta_fields}]
    home = make_home(tmp_path, gold)
    run_id = "20260101-000001"
    key = "verify/01/C01"
    rdir = make_run(home, run_id)
    findings = [member("pkg/a.go", 100, "confirmed", "Shared")]
    if overmerge:
        findings.append(member("pkg/a.go", 100, "confirmed", second_title))
    write_claim_attempt(rdir / "verify/01", [("introduced", "S2", findings)])
    assert one_row(home, run_id)["alignment_suggestions"]["C01"]["ambiguous"]
    grade_legacy(home, SimpleNamespace(run=run_id, verify="01"))
    records = analysis.sheet_records(rdir)
    next(g for g in records if g["issue"] == key).update(grade="real", bug=reviewed)
    write_jsonl(rdir / "grades.jsonl", records)
    row = one_row(home, run_id)
    detected = not overmerge and reviewed == "alpha"
    assert row["introduced_without_grade_or_exact_gold"] == 0
    assert row["precision"] == row["precision_numerator"] == int(detected)
    assert row["recall"] == (1 if detected else None)
    assert row["gold_detected"] == (["alpha"] if detected else [])
    assert row["gold_matched"] == ([] if overmerge else [reviewed])
    proposal = row["alignment_suggestions"]["C01"]
    assert proposal["reviewed_bug"] == reviewed
    assert proposal["ambiguous"] == overmerge and not proposal["rejected"]
    assert proposal["bug"] == (None if overmerge else reviewed)
    assert proposal["alignment_issue"] == (
        "reviewed bug conflicts with an exact member identity" if overmerge else None)
    for case in row["classification"]:
        hit = not overmerge and case["bug"] == reviewed
        assert case["status"] == ("ambiguous" if overmerge else "matched" if hit else "unaligned")
        assert case["observed"] == (["introduced"] if hit else [])
        assert case["suggestions"] == ["C01"]


def test_reviewed_legacy_wrong_gold_vetoes_without_an_exact_hit(tmp_path):
    gold = [gold_entry("alpha", titles=("Alpha",)),
            gold_entry("beta", grade="wrong", titles=("Beta",), locations=("z.go:1",))]
    home = make_home(tmp_path, gold)
    run_id = "20260101-000001"
    rdir = make_run(home, run_id, grades=[{"issue": "verify/01/C01", "grade": "real", "bug": "beta"}])
    write_claim_attempt(rdir / "verify/01", [
        ("introduced", "S2", [member("q.go", 100, "confirmed", "Unmatched title")]),
    ])
    row = one_row(home, run_id)
    assert row["precision"] == row["precision_numerator"] == 0
    assert row["precision_denominator"] == 1 and row["recall"] is None
    assert row["gold_matched"] == ["beta"] and row["gold_detected"] == []
    proposal = row["alignment_suggestions"]["C01"]
    assert proposal["exact"] == {} and proposal["bug"] == "beta" and proposal["alignment_issue"] is None
    beta = next(c for c in row["classification"] if c["bug"] == "beta")
    assert beta["status"] == "matched" and beta["expected"] is None and beta["observed"] == ["introduced"]


@pytest.mark.parametrize("has_clean_claim", [False, True])
@pytest.mark.parametrize("beta_fields", [
    {"expected_verdict": "introduced"}, {"expected_verdict": "not-real"}, {"expected_verdict": "pre-existing"},
    {"grade": "wrong"}, {"grade": "nit"},
], ids=["introduced", "not-real", "pre-existing", "legacy-wrong", "legacy-nit"])
def test_graded_overmerge_precision_depends_on_member_gold(tmp_path, has_clean_claim, beta_fields):
    gold = [gold_entry(slug, titles=(slug,)) for slug in ("alpha", "beta", "clean")]
    gold[1].update(beta_fields)
    beta_verdict = beta_fields.get("expected_verdict")
    home = make_home(tmp_path, gold)
    run_id = "20260101-000001"
    rdir = make_run(home, run_id)
    blocks = [("introduced", "S2", [member("pkg/a.go", 100, "confirmed", "alpha"),
                                   member("other.go", 120, "confirmed", "beta")])]
    if has_clean_claim:
        blocks.append(("introduced", "S2", [member("pkg/a.go", 101, "confirmed", "clean")]))
    write_claim_attempt(rdir / "verify/01", blocks)
    grade_legacy(home, SimpleNamespace(run=run_id, verify="01"))
    sheet = rdir / "grades.jsonl"
    records = analysis.sheet_records(rdir)
    claim = next(g for g in records if g["issue"] == "verify/01/C01")
    for grade in ("real", "mixed", "wrong"):
        claim["grade"] = grade
        write_jsonl(sheet, records)
        row = one_row(home, run_id)
        earns_precision = grade != "wrong" and beta_verdict == "introduced"
        assert row["precision"] == (1 if earns_precision else 0.5 if has_clean_claim else 0)
        assert row["precision_numerator"] == earns_precision + has_clean_claim
        assert row["precision_denominator"] == row["introduced_with_grade_or_exact_gold"] == 1 + has_clean_claim
        assert row["recall"] is row["classification_accuracy"] is None
        assert row["gold_matched"] == row["gold_detected"] == (["clean"] if has_clean_claim else [])
        proposal = row["alignment_suggestions"]["C01"]
        rejected = grade == "wrong" and beta_verdict == "introduced"
        assert proposal["bug"] is None and proposal["ambiguous"] == (not rejected)
        assert proposal["rejected"] == rejected
        assert row["classification"][1]["expected"] == beta_verdict
        assert row["classification"][1]["status"] == ("unaligned" if rejected else "ambiguous")


@pytest.mark.parametrize("same_member", [True, False], ids=["same-member", "distinct-members"])
@pytest.mark.parametrize("beta_fields, beta_expected", [
    pytest.param({"expected_verdict": "introduced", "grade": "wrong"}, "introduced", id="introduced"),
    pytest.param({"expected_verdict": "not-real"}, "not-real", id="not-real"),
    pytest.param({"expected_verdict": "pre-existing"}, "pre-existing", id="pre-existing"),
    pytest.param({"grade": "wrong"}, None, id="legacy-wrong"),
    pytest.param({"grade": "nit"}, None, id="legacy-nit"),
    pytest.param({"grade": "real"}, "introduced", id="legacy-real"),
])
@pytest.mark.parametrize("grade", ["real", "wrong", "nit", None], ids=["real", "wrong", "nit", "unset"])
@pytest.mark.parametrize("reviewed", ["alpha", "beta", None], ids=["review-alpha", "review-beta", "no-review"])
def test_claim_identity_and_human_grade_matrix(tmp_path, same_member, beta_fields, beta_expected, grade, reviewed):
    # A reviewed same-member choice alone determines both rejection and veto.
    # Without that choice, neither grades nor expected labels can pick a slug.
    # All strong candidates then count: reject only if all are positive; any
    # negative prevents unaligned real precision credit. Only a mapped positive
    # can earn detection credit, and unreviewed misses do not measure recall.
    titles = ["Shared", "Shared"] if same_member else ["Alpha", "Beta"]
    home = make_home(tmp_path, [gold_entry("alpha", titles=(titles[0],)),
                                dict(gold_entry("beta", titles=(titles[1],)), **beta_fields)])
    run_id = "20260101-000001"
    grade_record = {"issue": "verify/01/C01"}
    if grade is not None:
        grade_record["grade"] = grade
    if reviewed is not None:
        grade_record["bug"] = reviewed
    rdir = make_run(home, run_id, grades=[grade_record])
    findings = [member("pkg/a.go", 100, "confirmed", titles[0])]
    if not same_member:
        findings.append(member("other.go", 120, "confirmed", titles[1]))
    write_claim_attempt(rdir / "verify/01", [("introduced", "S2", findings)])

    row = one_row(home, run_id)
    expected = {"alpha": "introduced", "beta": beta_expected}
    gold_positives = 1 + (beta_expected == "introduced")
    choice = reviewed if same_member else None
    negative_grade = grade in ("wrong", "nit")
    if choice:
        positive_choice = expected[choice] == "introduced"
        rejected = negative_grade and positive_choice
        mapped = None if rejected else choice
        precision = int(positive_choice and not negative_grade)
    else:
        rejected = negative_grade and gold_positives == 2
        mapped = None
        precision = int(gold_positives == 2) if grade == "real" else 0 if negative_grade else None
    ambiguous = choice is None and not rejected
    issue = ("alignment rejected by human grade" if rejected else None if choice else
             "reviewed bug conflicts with an exact member identity" if reviewed else
             "conflicting exact member identities")
    assert row["alignment_suggestions"]["C01"] == {
        "bug": mapped, "reviewed_bug": reviewed, "rejected": rejected, "ambiguous": ambiguous,
        "alignment_issue": issue, "nearby": {},
        "exact": {"alpha": ["R000001"], "beta": ["R000001" if same_member else "R000002"]},
    }
    assert row["precision"] == precision
    assert row["precision_numerator"] == (precision or 0) and row["precision_denominator"] == 1
    assert row["introduced_with_grade_or_exact_gold"] == int(precision is not None)
    assert row["gold_matched"] == ([mapped] if mapped else [])
    detected = mapped is not None and expected[mapped] == "introduced"
    assert row["gold_detected"] == ([mapped] if detected else [])
    assert row["gold_real"] == gold_positives and row["gold_positives_measured"] == int(detected)
    assert row["recall"] == (1.0 if detected and gold_positives == 1 else None)

    assert [case["bug"] for case in row["classification"]] == ["alpha", "beta"]
    for case in row["classification"]:
        matched = case["bug"] == mapped
        assert case["expected"] == expected[case["bug"]]
        assert case["status"] == ("ambiguous" if ambiguous else "matched" if matched else "unaligned")
        assert case["observed"] == (["introduced"] if matched else [])
        assert case["claim_ids"] == (["C01"] if matched else [])
        assert case["observed_by_claim"] == ({"C01": "introduced"} if matched else {})
        assert case["suggestions"] == ["C01"]
    measured = mapped is not None and expected[mapped] is not None
    assert row["classification_cases_measured"] == int(measured)
    assert row["classification_correct"] == (int(detected) if measured else None)
    assert row["classification_accuracy"] == (1.0 if detected and beta_expected is None else None)


@pytest.mark.parametrize("value", [None, "", " ", "bogus", "Introduced", " introduced ", False, 1, [], {}])
@pytest.mark.parametrize("grade", ["real", "wrong", "nit"])
def test_present_gold_expected_verdict_requires_an_exact_label(tmp_path, grade, value):
    # Only omission allows fallback to legacy grade; neither null nor any other
    # invalid value may change metrics or leak into the grading sheet.
    home = make_home(tmp_path, [dict(gold_entry("known", grade=grade), case="A", expected_verdict=value)])
    run_id = "20260101-000001"
    rdir = make_run(home, run_id, verdicts=verdict_rows([
        ("legacy", "confirmed", [member("pkg/a.go", 100, "confirmed", "a title")]),
    ]))
    pattern = r"/gold: case 'A': expected_verdict must be one of introduced, incomplete, pre-existing, not-real, unproven, contested"
    with pytest.raises(Fail, match=pattern):
        one_row(home, run_id)  # Legacy compare must not silently drop malformed gold either.
    write_claim_attempt(rdir / "verify/01", [
        ("introduced", "S2", [member("pkg/a.go", 100, "confirmed", "a title")]),
    ])
    with pytest.raises(Fail, match=pattern):
        one_row(home, run_id)
    with pytest.raises(Fail, match=pattern):
        grade_legacy(home, SimpleNamespace(run=run_id, verify="01"))
    assert not (rdir / "grades.jsonl").exists()


@pytest.mark.parametrize("field, value", [
    ("grade", "Wrong"), ("grade", "Real"),
    ("expected_verdict", "Introduced"), ("expected_verdict", " introduced "),
] + [(field, value) for field in ("grade", "expected_verdict")
     for value in (" ", "unknown", False, 0, 1.5, [], {})])
@pytest.mark.parametrize("record_attempt", ["01", "00"])
def test_invalid_claim_annotation_fails_grade_and_compare(tmp_path, field, value, record_attempt):
    home = make_home(tmp_path, [gold_entry("known")])
    run_id = "20260101-000001"
    key = f"verify/{record_attempt}/C01"
    rdir = make_run(home, run_id, grades=[{"issue": "pkg/a.go:3"}, {"issue": key, field: value}])
    write_claim_attempt(rdir / "verify/01", [
        ("introduced", "S2", [member("pkg/a.go", 100, "confirmed", "a title")]),
    ])
    sheet = rdir / "grades.jsonl"
    before = sheet.read_bytes()
    # Claim workflows validate the whole sheet, even records from attempts
    # they are not comparing or regenerating. No artifact for 00 is needed.
    for read in (lambda: one_row(home, run_id),
                 lambda: grade_legacy(home, SimpleNamespace(run=run_id, verify="01"))):
        with pytest.raises(Fail) as error:
            read()
        assert str(error.value).startswith(f"{sheet}:2: {key!r}: {field} ")
        assert f"got {value!r}" in str(error.value)
        assert sheet.read_bytes() == before
        assert not (rdir / "grades.md").exists()


@pytest.mark.parametrize("fields, rejected", [
    ({}, False),
    ({"grade": None, "expected_verdict": None}, False),
    ({"grade": "", "expected_verdict": ""}, False),
    ({"grade": "real"}, False), ({"grade": "mixed"}, False),
    ({"grade": "nit"}, True), ({"grade": "wrong"}, True),
    ({"expected_verdict": "introduced"}, False),
    ({"expected_verdict": "pre-existing"}, True),
    ({"expected_verdict": "not-real"}, True),
    ({"expected_verdict": "unproven"}, True),
    ({"expected_verdict": "contested"}, True),
])
def test_valid_claim_annotations_keep_semantics_and_values(tmp_path, fields, rejected):
    home = make_home(tmp_path, [dict(gold_entry("known"), case="A")])
    run_id = "20260101-000001"
    key = "verify/01/C01"
    # Non-claim records keep their historical fields without enum validation.
    other = [{"issue": "pkg/a.go:3", "grade": "Wrong", "expected_verdict": []},
             {"issue": "verify/01/gold/case/A", "grade": "Wrong", "expected_verdict": []}]
    human = {"issue": key, "note": "Keep this", **fields}
    rdir = make_run(home, run_id, grades=[human, *other])
    write_claim_attempt(rdir / "verify/01", [
        ("introduced", "S2", [member("pkg/a.go", 100, "confirmed", "a title")]),
    ])
    row = one_row(home, run_id)
    assert row["alignment_suggestions"]["C01"]["rejected"] is rejected
    assert row["precision"] == (0.0 if rejected else 1.0)
    assert row["recall"] == row["classification_accuracy"] == (None if rejected else 1.0)

    grade_legacy(home, SimpleNamespace(run=run_id, verify="01"))
    saved = {g["issue"]: g for g in analysis.sheet_records(rdir)}
    for record in (human, *other):
        assert {k: saved[record["issue"]][k] for k in record} == record
    if "expected_verdict" not in fields:
        assert "expected_verdict" not in saved[key]
    assert one_row(home, run_id) == row


@pytest.mark.parametrize("value", ["Missing", "absent", True, None, 0])
def test_invalid_alignment_review_fails_grade_and_compare(tmp_path, value):
    home = make_home(tmp_path, [dict(gold_entry("known"), case="A")])
    run_id = "20260101-000001"
    rdir = make_run(home, run_id)
    write_claim_attempt(rdir / "verify/01", [])
    args = SimpleNamespace(run=run_id, verify="01")
    grade_legacy(home, args)
    key = "verify/01/gold/case/A"
    sheet = rdir / "grades.jsonl"
    records = analysis.sheet_records(rdir)
    records[0]["alignment_review"] = value
    write_jsonl(sheet, records)
    before = sheet.read_bytes()
    pattern = rf"grades\.jsonl:1: '{key}': alignment_review"
    with pytest.raises(Fail, match=pattern):
        one_row(home, run_id)
    with pytest.raises(Fail, match=pattern):
        grade_legacy(home, args)
    assert sheet.read_bytes() == before


@pytest.mark.parametrize("case", ["A", None])
def test_revision_matched_gold_requires_bug_for_claim_grading(tmp_path, case):
    gold = dict(gold_entry("known"), case=case)
    del gold["bug"]
    home = make_home(tmp_path, [gold])
    run_id = "20260101-000001"
    rdir = make_run(home, run_id)
    write_claim_attempt(rdir / "verify/01", [])
    with pytest.raises(Fail, match="/gold: case .* needs a nonempty bug slug"):
        one_row(home, run_id)
    with pytest.raises(Fail, match="/gold: case .* needs a nonempty bug slug"):
        grade_legacy(home, SimpleNamespace(run=run_id, verify="01"))
    assert not (rdir / "grades.jsonl").exists()


def test_reviewed_missing_does_not_ignore_another_aligned_claim(tmp_path):
    home = make_home(tmp_path, [dict(gold_entry("known", titles=("Exact",)), case="A")])
    run_id = "20260101-000001"
    rdir = make_run(home, run_id)
    write_claim_attempt(rdir / "verify/01", [
        ("introduced", "S2", [member("pkg/a.go", line, "confirmed", "Exact")]) for line in (100, 101)
    ])
    grade_legacy(home, SimpleNamespace(run=run_id, verify="01"))
    records = {g["issue"]: g for g in analysis.sheet_records(rdir)}
    records["verify/01/C01"]["grade"] = "wrong"
    records["verify/01/gold/case/A"]["alignment_review"] = "missing"
    write_jsonl(rdir / "grades.jsonl", records.values())
    row = one_row(home, run_id)
    case = row["classification"][0]
    assert case["status"] == "ambiguous" and case["claim_ids"] == ["C02"]
    assert row["precision"] == 0.5 and row["recall"] is row["classification_accuracy"] is None


def test_compare_pr_regrades_v1_by_head_and_reports_ungated_discovery(tmp_path):
    cases = [dict(gold_entry("a", titles=("Case A",)), case="A", test_established=True,
                  expected_reachability="real", expected_verdict="not-real"),
             dict(gold_entry("b", titles=("Case B",)), case="B", test_established=True,
                  expected_reachability="not-real"),
             dict(gold_entry("c", titles=("Case C",)), case="C", test_established=True,
                  expected_reachability="real"),
             dict(gold_entry("d", titles=("Case D",)), case="D", expected_verdict="introduced")]
    home = make_home(tmp_path, cases)
    run_id = "20260101-000001"
    rdir = make_run(home, run_id)
    vdir = rdir / "verify/01"
    write_claim_attempt(vdir, [("pre-existing", "S2", [member("pkg/a.go", 100, "confirmed", "Case A")]),
                               ("unproven", "none", [member("pkg/b.go", 101, "confirmed", "Case B")])])
    path = vdir / "verdicts.jsonl"
    rows = analysis.read_object_rows(path)
    rows[0]["votes"] = [{"slot": 1, "claim": "C01", "verdict": "pre-existing", "severity": "S2",
                         "trigger": "head line", "base": "base line", "checked": ["head", "base"], "refutation": ""}]
    rows[1]["votes"] = [{"slot": 1, "claim": "C02", "verdict": "unproven", "severity": "none",
                         "trigger": "", "base": "", "checked": [], "refutation": "evidence unavailable"}]
    write_jsonl(path, rows)
    before = path.read_bytes()
    [result] = analysis.compare_pr(home, [run_id])
    assert result["format"] == "claim-v1" and result["verdict_semantics"] == "reachability"
    assert result["test_established_cases"] == 3 and result["discovered_test_established_cases"] == 2
    assert result["discovery_recall"] is None and result["unresolved_test_established_cases"] == 1
    assert result["classification_cases_measured"] == 2 and result["classification_accuracy"] == 1
    assert result["real_attribution_counts"]["pre-existing"] == 1
    assert result["classification"][0]["observed"] == ["real"]
    assert result["classification"][2]["classification_pass"] is None
    assert (vdir / "verdicts.jsonl").read_bytes() == before
    write_jsonl(rdir / "grades.jsonl", [{"issue": "verify/01/gold/case/C", "alignment_review": "missing"}])
    [reviewed] = analysis.compare_pr(home, [run_id])
    assert reviewed["unresolved_test_established_cases"] == 0
    assert reviewed["discovery_recall"] == pytest.approx(0.6667)
    rows[1]["votes"] = [{"slot": 1, "verdict": None, "error": "timeout"}]
    write_jsonl(path, rows)
    [result] = analysis.compare_pr(home, [run_id])
    assert result["discovered_test_established_cases"] == 2 and result["classification_cases_measured"] == 1
    assert result["classification"][1]["claims_with_missing_ballots"] == ["C02"]
    assert result["classification"][1]["classification_pass"] is None
    rows[0]["votes"].append(rows[0]["votes"][0].copy())
    write_jsonl(path, rows)
    [result] = analysis.compare_pr(home, [run_id])
    assert result["classification"][0]["claims_with_missing_ballots"] == ["C01"]
    assert result["classification"][0]["classification_pass"] is None
