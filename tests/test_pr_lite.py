# review-swarm: the lite stage - one gatherer, a forked panel, one consolidator
"""The contract these tests pin down: the gatherer and every claude-kind cell
start together; no fork is spawned until the gatherer has settled, and every
fork names the gatherer as its source; fork cells go seat-major with one warm
cell per seat whose first turn must land before the seat's other cells start;
a failed gather or a failed warm cell spawns nothing that depends on it and
says so in friction; a pack too big for a seat skips that seat rather than
trimming; the consolidator's verdicts land in verify-pr's shape with nothing
dropped, and the report shows refuted findings beside their refutation.
"""

import json
from types import SimpleNamespace

import pytest
from rafiki import ConnectError

from review_swarm import analysis, cli, pr_claims, pr_gather, pr_lite, pr_report, pr_runs, pr_state, pr_verify
from review_swarm.common import Fail
from tests.conftest import FakeRafiki
from tests.test_claim_stage import group, read, vote
from tests.test_pr_gather import (
    DAEMON,
    READ_ONLY_GRANT,
    fake_gh,
    make_home,
    two_commit_repo,
    write_lenses,
)

LITE = {"gather": "review-lite:gather", "panel": ["review-lite:panel-1", "review-lite:panel-2"],
        "consolidate": "review-lite:consolidate"}
SEATS = {"review-lite:gather": {"kind": "fundi", "model": "m/gather"},
         "review-lite:panel-1": {"kind": "claude", "model": "anthropic/opus"},
         "review-lite:panel-2": {"kind": "fundi", "model": "m/astra"},
         "review-lite:consolidate": {"kind": "fundi", "model": "m/sol"}}

GATHER = '```json\n{"left_out": [{"what": "tests", "why": "unchanged"}], "unresolved": [], "notes": []}\n```'
CELL_HIT = """```json
{"checklist": [{"lens": "always-lens", "answer": "findings", "reason": "src/a.py:1"}],
 "findings": [{"lens": "always-lens", "title": "Stale a", "category": "defect", "file": "src/a.py", "line": 1,
   "severity": "S2", "claim": "a is read before it is set", "evidence": "`a = 2` at src/a.py:1",
   "repro": "import twice"}],
 "process_notes": []}
```"""
CELL_OTHER = """```json
{"checklist": [{"lens": "always-lens", "answer": "findings", "reason": "src/b.py:1"}],
 "findings": [{"lens": "always-lens", "title": "B unused", "category": "quality", "file": "src/b.py", "line": 1,
   "severity": "S3", "claim": "b is never read", "evidence": "src/b.py:1", "repro": "grep b"}],
 "process_notes": []}
```"""


def consolidate_answer(ids, verdicts):
    rows = [{"id": i, "verdict": v, "reasoning": f"because {v}"} for i, v in zip(ids, verdicts, strict=True)]
    return "```json\n" + json.dumps({"verdicts": rows, "process_notes": []}) + "\n```"


class LiteFake(FakeRafiki):
    """FakeRafiki plus an event log in spawn/stop order and an optional model
    catalog. `busy_polls` keeps a child running for that many polls."""

    def __init__(self):
        super().__init__()
        self.events: list[tuple] = []
        self.polls: dict[str, int] = {}
        self.busy_polls: dict[str, int] = {}
        self.catalog: list[dict] | None = None

    def spawn_seat(self, name, **kw):
        cid, sid, delivery = super().spawn_seat(name, **kw)
        self.events.append(("seat", name, cid))
        return cid, sid, delivery

    def spawn_fork(self, name, *, lookup_session=True, **kw):
        cid, sid = super().spawn_fork(name, **kw)
        self.events.append(("fork", name, cid, kw["source"]))
        return cid, sid if lookup_session else None

    def stop(self, child_id, *, report=False):
        super().stop(child_id, report=report)
        self.events.append(("stop", child_id))

    def child_info(self, child_id):
        info = super().child_info(child_id)
        self.polls[child_id] = self.polls.get(child_id, 0) + 1
        name = self._children.get(child_id, {}).get("name", "")
        for prefix, n in self.busy_polls.items():
            if name.startswith(prefix) and self.polls[child_id] <= n:
                info["status"] = "running"
        info["cost_usd"] = 0.01
        return info

    def list_models(self):
        return self.catalog or []


@pytest.fixture
def lite(tmp_path, monkeypatch):
    target = tmp_path / "repo"
    first, head = two_commit_repo(target, remote="https://github.com/o/r.git")
    home = make_home(tmp_path, target, pr_json={"lite": LITE, "verify": False})
    monkeypatch.setattr(pr_lite, "LENSES", write_lenses(tmp_path / "lenses"))
    monkeypatch.setattr(pr_lite, "POLL", 0)
    monkeypatch.setattr(pr_runs, "gh_pr_view",
                        lambda pr, repo: {"baseRefOid": first, "headRefOid": head, "title": "Add b",
                                          "body": "Why b exists."})
    monkeypatch.setattr(pr_gather, "gh_json", fake_gh)
    rdir, run = pr_runs.pr_run_new(home, "demo", "pr", pr=7, daemon=DAEMON)
    rk = LiteFake()
    rk.presets.update(SEATS)
    p = f"lite-{run['run_id']}-"
    rk.answers[p + "gather"] = GATHER
    rk.answers[p + "panel-1--whole"] = CELL_OTHER
    rk.answers[p + "panel-2--"] = CELL_HIT
    return SimpleNamespace(rdir=rdir, run=run, home=home, rk=rk, prefix=p)


def run_stage(lite, **kw):
    args = SimpleNamespace(run=lite.run["run_id"], focus=kw.pop("focus", None), parallel=kw.pop("parallel", 2),
                           timeout=60)
    return pr_lite.stage_lite(lite.rk, lite.home, args)


def friction_of(rdir, kind):
    f = rdir / "friction.jsonl"
    return [e for e in (json.loads(l) for l in f.read_text().splitlines()) if e["kind"] == kind] if f.exists() else []


def ids_from_task(rdir):
    task = next(rdir.glob("verify/*/consolidate/task.md")).read_text()
    block = task.split("FINDINGS:\n```json\n", 1)[1].split("\n```", 1)[0]
    return [u["id"] for b in json.loads(block) for u in b["findings"]]


# --- planning ---------------------------------------------------------------------


FOCUSES = [{"name": "general", "prompt": ""}, {"name": "l1", "prompt": "L1"}, {"name": "l2", "prompt": "L2"}]
SPECS = {"s:claude": {"kind": "claude"}, "s:f1": {"kind": "fundi"}, "s:f2": {"kind": "fundi"}}


def test_a_fork_seat_gets_one_cell_per_focus_and_a_claude_seat_one_whole_cell():
    cells = pr_lite.plan_cells(["s:claude", "s:f1", "s:f2"], SPECS, FOCUSES)
    assert [(c["seat"], c["focus"], c["delivery"]) for c in cells] == [
        ("s:claude", "general", "independent"),
        ("s:f1", "general", "fork"), ("s:f1", "l1", "fork"), ("s:f1", "l2", "fork"),
        ("s:f2", "general", "fork"), ("s:f2", "l1", "fork"), ("s:f2", "l2", "fork")]
    # The independent cell carries every lens; a lens cell its one lens.
    assert cells[0]["always"] == ["l1", "l2"]
    assert cells[2]["always"] == ["l1"] and cells[2]["lens"] == "l1"
    assert cells[1]["lens"] is None and cells[1]["always"] == ["l1", "l2"]


def test_the_grant_needed_is_the_independent_cells_plus_the_parallel_forks():
    cells = pr_lite.plan_cells(["s:claude", "s:f1", "s:f2"], SPECS, FOCUSES)
    assert pr_lite.required_children(cells, 4) == 5
    assert pr_lite.required_children(cells, 0) == 2


def test_the_pack_budget_is_a_share_of_the_smallest_fork_consumers_window():
    cfg = {"consolidate": "s:f2"}
    specs = {"s:claude": {"kind": "claude", "window": 10_000},
             "s:f1": {"kind": "fundi", "window": 200_000},
             "s:f2": {"kind": "fundi", "window": 200_000}}
    cells = pr_lite.plan_cells(["s:claude", "s:f1"], specs, FOCUSES)
    budget, usable = pr_lite.pack_budget(specs, cfg, cells)
    # The claude seat never holds the pack; the consolidator is charged its reserve.
    assert usable == {"s:f1": 200_000, "s:f2": 200_000 - pr_lite.CONSOLIDATE_RESERVE_TOKENS}
    assert budget == int((200_000 - pr_lite.CONSOLIDATE_RESERVE_TOKENS) * pr_lite.PACK_FRACTION)


def test_with_no_window_reported_the_fallback_budget_is_stated():
    specs = {"s:f1": {"kind": "fundi", "window": None}, "s:c": {"kind": "claude", "window": None}}
    cells = pr_lite.plan_cells(["s:f1"], specs, FOCUSES)
    assert pr_lite.pack_budget(specs, {"consolidate": "s:c"}, cells) == (pr_lite.FALLBACK_PACK_TOKENS, {})


def test_focus_narrows_and_refuses_an_unknown_name():
    lenses = [{"name": "l1", "prompt": "L1"}, {"name": "l2", "prompt": "L2"}]
    assert [f["name"] for f in pr_lite.focus_list(lenses)] == ["general", "l1", "l2"]
    assert [f["name"] for f in pr_lite.focus_list(lenses, ["l2"])] == ["l2"]
    with pytest.raises(Fail, match="nope"):
        pr_lite.focus_list(lenses, ["nope"])


def test_consolidator_words_map_onto_votes_and_an_unknown_word_stays_unsettled():
    doc = {"verdicts": [{"id": "a", "verdict": "confirmed"}, {"id": "b", "verdict": "refuted"},
                        {"id": "c", "verdict": "uncertain"}, {"id": "d", "verdict": "maybe"},
                        {"id": "a", "verdict": "refuted"}]}
    votes, notes = pr_lite.consolidator_votes(doc, "s:c")
    assert votes["a"]["refuted"] is False and votes["b"]["refuted"] is True
    assert votes["c"]["refuted"] is None and votes["c"]["uncertain"] is True
    assert votes["d"]["refuted"] is None and votes["d"]["uncertain"] is False
    assert any("second verdict" in n for n in notes) and any("'maybe'" in n for n in notes)


def test_lite_policy_defaults_and_explicit_legacy_opt_out(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    path = project / "pr.json"
    lite = {"gather": "s:g", "panel": ["s:p"]}
    path.write_text(json.dumps({"lite": lite}))
    cfg = pr_lite.lite_config(tmp_path, "pr")
    assert cfg["verify"]["per_claim"] == 1 and "consolidate" not in cfg
    path.write_text(json.dumps({"lite": {**lite, "verify": False}}))
    with pytest.raises(Fail, match=r"lite\.consolidate must name a seat"):
        pr_lite.lite_config(tmp_path, "pr")
    path.write_text(json.dumps({"lite": {**lite, "verify": False, "consolidate": "s:c"}}))
    cfg = pr_lite.lite_config(tmp_path, "pr")
    assert cfg["verify"] is None and cfg["consolidate"] == "s:c"
    assert pr_lite.lite_config(tmp_path, "design")["verify"] is None
    assert pr_lite.lite_config(tmp_path, "delta")["verify"] is None


# --- the stage ----------------------------------------------------------------------


@pytest.mark.parametrize("opt_out", ["top", "lite"])
def test_the_stage_gathers_forks_and_consolidates(lite, opt_out):
    rk, rdir = lite.rk, lite.rdir
    if opt_out == "lite":
        path = rdir / "project/pr.json"
        project = json.loads(path.read_text())
        project["verify"] = {}
        project["lite"]["verify"] = False
        path.write_text(json.dumps(project))
    # Two findings (one per seat); the consolidator refutes the fork's, upholds the other.
    rk.answers[lite.prefix + "consolidate"] = "placeholder"
    calls = {}

    def answer(child_id, orig=rk.answer):
        name = rk._children[child_id]["name"]
        if name.endswith("consolidate"):
            ids = ids_from_task(rdir)
            calls["ids"] = ids
            return consolidate_answer(ids, ["refuted", "confirmed"][: len(ids)])
        return orig(child_id)

    rk.answer = answer
    out = run_stage(lite)
    assert out["stage"] == "lite"
    expected = {s["child_id"]: {"job": s["labels"]["review/cell"], "conversation_id": s["session_id"]}
                for s in rk.seat_spawns + rk.fork_spawns}
    assert read(rdir / "review/01/state.json") == {"stage": "lite", "children": expected}

    gather_cid = next(e[2] for e in rk.events if e[0] == "seat" and e[1].endswith("gather"))
    forks = [e for e in rk.events if e[0] == "fork"]
    # Every fork (the panel cells and the consolidator) borrows the gatherer.
    assert forks and all(e[3] == gather_cid for e in forks)
    # No fork before the gatherer was stopped, i.e. after it settled.
    stop_at = rk.events.index(("stop", gather_cid))
    assert all(rk.events.index(e) > stop_at for e in forks)
    # The claude cell started beside the gatherer, independently, with the change to read.
    claude = next(s for s in rk.seat_spawns if s["preset"] == "review-lite:panel-1")
    assert claude["packet_files"] == ["packet/intent.md", "packet/diff.patch"]
    assert "DELIVERY: INDEPENDENT" in claude["instruction"]
    fork_prompts = [s["prompt"] for s in rk.fork_spawns
                    if s["preset"] == "review-lite:panel-2" and not s["name"].endswith("--warm")]
    assert fork_prompts and all(p.startswith("DELIVERY: SHARED PACK") for p in fork_prompts)

    vdir = next(rdir.glob("verify/*"))
    rows = [json.loads(l) for l in (vdir / "verdicts.jsonl").read_text().splitlines()]
    verdicts = sorted(m["verdict"] for r in rows for m in r["members"])
    assert verdicts == ["confirmed", "refuted"]
    state = pr_state.load_state(rdir)
    assert state["status"] == "done"
    assert json.loads((vdir / "state.json").read_text())["stage"] == "lite"
    assert not (rdir / pr_lite.CLAIM).exists()

    report = pr_report.write_report(rdir, rdir.parent / "report.md").read_text()
    assert "## Refuted" in report and "because refuted" in report
    assert "Not shown" not in report
    assert "(fork)" in report and "(independent)" in report
    assert "not independent corroboration" in report


def test_a_seat_warms_with_a_throwaway_fork_before_any_cell(lite):
    """Each fork seat first forks a throwaway that asks for one word, so the
    cache entry it leaves ends at the pack; none of the seat's real cells,
    general included, is spawned until that warm fork has finished."""
    rk = lite.rk
    rk.busy_polls[lite.prefix + "panel-2--warm"] = 4
    run_stage(lite, parallel=4)
    forks = [e for e in rk.events if e[0] == "fork" and "panel-2--" in e[1]]
    assert forks[0][1].endswith("panel-2--warm")
    warm = next(s for s in rk.fork_spawns if s["name"].endswith("panel-2--warm"))
    assert warm["prompt"] == pr_lite.WARM_PROMPT and warm["source"] == forks[0][3]
    stopped = rk.events.index(("stop", warm["child_id"]))
    cells = [e for e in forks[1:]]
    assert sorted(e[1].rsplit("--", 1)[-1] for e in cells) == ["always-lens", "general", "paths-lens"]
    assert all(rk.events.index(e) > stopped for e in cells)
    assert rk.polls[warm["child_id"]] > 4


def test_a_failed_warm_up_still_runs_the_seats_cells(lite):
    """A warm fork that ends without an answer costs the cells their cache, not
    their review: they still run, and the miss is recorded."""
    rk = lite.rk
    # Answers match by sorted prefix, so the seat-wide answer is replaced by
    # per-cell ones for the warm fork to be the one that fails.
    del rk.answers[lite.prefix + "panel-2--"]
    rk.answers[lite.prefix + "panel-2--warm"] = ""
    for cell in ("general", "always", "paths"):
        rk.answers[lite.prefix + "panel-2--" + cell] = CELL_HIT
    run_stage(lite)
    cells = [e for e in rk.events if e[0] == "fork" and "panel-2--" in e[1] and not e[1].endswith("--warm")]
    assert len(cells) == 3
    assert friction_of(lite.rdir, "warm-failed")


def test_a_warm_fork_that_cannot_spawn_skips_its_seat(lite):
    rk = lite.rk
    orig = rk.spawn_fork

    def spawn_fork(name, **kw):
        if name.endswith("panel-2--warm"):
            raise Fail("spawn refused: the seat is misconfigured")
        return orig(name, **kw)

    rk.spawn_fork = spawn_fork
    run_stage(lite)
    assert not [e for e in rk.events if e[0] == "fork" and "panel-2--" in e[1]]
    assert friction_of(lite.rdir, "warm-failed")


def test_a_failed_gather_spawns_no_panel_fork_but_keeps_the_independent_seat(lite):
    rk = lite.rk
    rk.answers[lite.prefix + "gather"] = ""
    run_stage(lite)
    panel_forks = [e for e in rk.events if e[0] == "fork" and "consolidate" not in e[1]]
    assert panel_forks == []
    assert any(s["preset"] == "review-lite:panel-1" for s in rk.seat_spawns)
    assert friction_of(lite.rdir, "gather-failed") and friction_of(lite.rdir, "no-pack")
    # The consolidator has no pack to fork, so it reads independently.
    cons = next(s for s in rk.seat_spawns if s["preset"] == "review-lite:consolidate")
    assert "DELIVERY: INDEPENDENT" in cons["instruction"]


def test_a_pack_too_big_for_a_seat_skips_the_seat_instead_of_trimming(lite):
    rk = lite.rk
    # The fake gatherer's last turn is 15 tokens; a 20-token window holds 12.
    rk.catalog = [{"id": "m/astra", "context_window": 20}, {"id": "m/sol", "context_window": 10**6}]
    run_stage(lite)
    assert not [e for e in rk.events if e[0] == "fork" and "panel-2" in e[1]]
    assert friction_of(lite.rdir, "pack-exceeds-window")


def test_a_finding_the_consolidator_skips_stays_incomplete(lite):
    rk = lite.rk

    def answer(child_id, orig=rk.answer):
        if rk._children[child_id]["name"].endswith("consolidate"):
            return consolidate_answer(ids_from_task(lite.rdir)[:1], ["uncertain"])
        return orig(child_id)

    rk.answer = answer
    run_stage(lite)
    rows = [json.loads(l) for l in next(lite.rdir.glob("verify/*/verdicts.jsonl")).read_text().splitlines()]
    assert sorted(m["verdict"] for r in rows for m in r["members"]) == ["incomplete", "incomplete"]
    assert friction_of(lite.rdir, "instruction-breach")
    report = pr_report.write_report(lite.rdir, lite.rdir.parent / "r.md").read_text()
    assert "uncertain (the code does not settle it)" in report


def test_a_delta_run_is_refused(lite, monkeypatch):
    run = dict(lite.run, mode="delta")
    monkeypatch.setattr(lite.home, "load_run", lambda rid: (lite.rdir, run))
    with pytest.raises(Fail, match="delta"):
        run_stage(lite)


def test_a_run_another_stage_has_moved_is_refused_and_the_claim_released(lite):
    st = pr_state.load_state(lite.rdir)
    st["status"] = "confirmed"
    pr_state.save_state(lite.rdir, st)
    with pytest.raises(Fail, match="fresh run"):
        run_stage(lite)
    assert not (lite.rdir / pr_lite.CLAIM).exists()
    assert lite.rk.events == []


def test_a_cap_refusal_names_the_grant_needed(lite):
    lite.rk.refuse_next = 1
    with pytest.raises(Fail, match="max_children >= 3"):
        run_stage(lite)
    assert pr_state.load_state(lite.rdir)["status"] == "lite-failed"



def test_the_stage_reports_cost_cache_and_timing(lite, capsys):
    """stats.json holds every seat with its cost, cache and wall time; the same
    numbers print as a table and ride the result, small enough for its cap."""
    out = run_stage(lite)
    adir = next(lite.rdir.glob("review/*"))
    stats = json.loads((adir / "stats.json").read_text())
    seats = {r["seat"]: r for r in stats["seats"]}
    assert set(seats) == {"review-lite:gather", "review-lite:panel-1", "review-lite:panel-2",
                          "review-lite:consolidate"}
    p2 = seats["review-lite:panel-2"]
    # Three cells plus the seat's warm fork, whose cost is the seat's too.
    assert p2["delivery"] == "fork" and p2["children"] == 4
    assert p2["cost_usd"] == pytest.approx(0.04) and p2["cost_unreported"] == 0
    assert p2["input_tokens"] == 40 and p2["cache_pct"] == 0
    assert set(stats["phases_s"]) >= {"gather", "cells"}
    assert stats["cost_usd"] == pytest.approx(sum(r["cost_usd"] for r in stats["seats"]))
    assert f"lite {adir.name}:" in capsys.readouterr().out
    assert out["stats"]["seats"]["review-lite:panel-2"]["n"] == 4
    assert len(json.dumps(out["stats"])) < 4096


def test_an_unreported_cost_is_counted_not_summed_as_zero(tmp_path):
    adir, vdir = tmp_path / "review" / "01", tmp_path / "verify" / "01"
    for name, cost in (("a", 0.5), ("b", None)):
        (adir / name).mkdir(parents=True)
        (adir / name / "child.json").write_text(json.dumps(
            {"preset": "s:x", "cost_usd": cost, "input_tokens": 100, "cache_read_tokens": 300,
             "output_tokens": 5, "model_turns": 1, "wall_s": 2.0}))
    vdir.mkdir(parents=True)
    stats = pr_lite.lite_stats(adir, vdir, {}, {"a": "s:x"}, {"s:x": "fork"}, {}, 0)
    row = stats["seats"][0]
    assert row["cost_usd"] == 0.5 and row["cost_unreported"] == 1 and stats["cost_unreported"] == 1
    assert row["cache_pct"] == 75
    assert "+1 unreported" in pr_lite.stats_table("01", stats)


MERGER = pr_verify.MERGER
CLAUDE, GPT = pr_verify.LITE_VERIFIERS


@pytest.fixture
def claim_lite(lite, monkeypatch):
    project = {"lite": {"gather": LITE["gather"], "panel": LITE["panel"], "verify": {}},
               "verify": {"escalate_to": 3}, "verify_claims": True}
    path = lite.rdir / "project/pr.json"
    path.write_text(json.dumps(project))
    rk = lite.rk
    (lite.rdir / "tree/src/bar.go").write_text("package head\n")
    del rk.presets[LITE["consolidate"]]
    rk.presets.update({LITE["gather"]: {"model": "gptapi/gather"},
                       LITE["panel"][1]: {"model": "gptapi/panel", "context_window": 200_000},
                       MERGER: {**READ_ONLY_GRANT, "model": "gptapi/merge", "context_window": 10_000},
                       CLAUDE: {"kind": "claude", "model": "anthropic/claude-check"},
                       GPT: {**READ_ONLY_GRANT, "model": "gptapi/check"}})

    def info(cid):
        meta = LiteFake.child_info(rk, cid)
        spawn = next(s for s in rk.seat_spawns + rk.fork_spawns if s["child_id"] == cid)
        preset = spawn["preset"]
        spec = rk.presets[preset]
        return dict(meta, model=spec["model"], kind=spec.get("kind", "fundi"),
                    labels={**meta["labels"], "rafiki/preset": preset})

    monkeypatch.setattr(rk, "child_info", info)
    return lite, path, project


@pytest.mark.parametrize("default_policy", [False, True])
def test_claim_lite_round_trips_fresh_workers_fallback_and_all_costs(claim_lite, monkeypatch, default_policy):
    lite, path, project = claim_lite
    rk, rdir = lite.rk, lite.rdir
    # The old key is ignored even if invalid and no matching preset exists.
    project["lite"].update(consolidate=42, verify={"escalate_to": 2})
    if default_policy:
        project.pop("verify")
        project["lite"].pop("verify")
    path.write_text(json.dumps(project))
    nothing = {"checklist": [{"lens": "always-lens", "answer": "checked: nothing", "reason": "b is fine"}]}
    checklist = {"holds": False, "reasoning": "The flow does not read a.", "finding": {
        "file": "src/a.py", "line": 1, "title": "Checklist finding", "severity": "S2",
        "claim": "The flow misses a", "evidence": "a = 1"}}
    independent = json.loads(CELL_OTHER.split("```json\n")[1].split("\n```")[0])
    independent.update(nothing)
    independent["findings"].append(dict(independent["findings"][0], title="Distinct issue", line=2))
    rk.answers[lite.prefix + "panel-1--whole"] = "```json\n" + json.dumps(independent) + "\n```"
    cfg_reads = []
    real_get = rk.get_preset
    monkeypatch.setattr(rk, "get_preset", lambda name: (cfg_reads.append(name), real_get(name))[1])
    real_info = rk.child_info

    def info(cid):
        meta = real_info(cid)
        if meta["labels"].get("review/job") == "vote-c03-slot-01-try-01":
            return dict(meta, status="exited", error="provider unavailable", cost_usd=0.07)
        return meta

    monkeypatch.setattr(rk, "child_info", info)
    real_spawn = rk.spawn_seat
    statuses, peaks = [], []
    refused_mutators = False
    verification_cids = set()

    def spawn(name, **kw):
        nonlocal refused_mutators
        if not (key := kw["labels"].get("review/job")):
            return real_spawn(name, **kw)
        assert rdir / "tree" != kw["cwd"] and kw["cwd"] == rdir
        assert "files.txt" not in str(kw["packet_files"])
        assert "DELIVERY: SHARED PACK" not in kw["instruction"]
        assert (rdir / pr_lite.CLAIM).is_file() and not (rdir / pr_verify.CLAIM).exists()
        assert pr_state.load_state(rdir)["status"] == "lite-running"
        if not refused_mutators and key.startswith("vote-"):
            args = SimpleNamespace(run=lite.run["run_id"])
            before = (rdir / "state.json").read_bytes()
            assert cli.swarm_main(["--home", str(lite.home.path), "--data", str(lite.home.data),
                                   "pr", "abort", args.run]) == 1
            with pytest.raises(Fail, match=r"lite\.lock"):
                pr_lite.stage_lite(rk, lite.home, args)
            with pytest.raises(Fail, match="lite-running"):
                pr_verify.stage_verify_pr(rk, lite.home, args)
            assert (rdir / "state.json").read_bytes() == before
            refused_mutators = True
        if key == "merge":
            assert "Checklist finding" in kw["instruction"]
            answer = {"claims": [dict(group(1, "R000001", "R000003", "R000004"), file="src/a.py", line=1),
                                 dict(group(2, "R000002"), file="src/b.py", line=2),
                                 dict(group(3, "R000005"), file="src/a.py", line=1)]}
        elif key.startswith("checklist-"):
            assert kw["preset"] == GPT
            answer = checklist
        else:
            assert not kw["packet_files"]
            cid = key.split("-")[1].upper()
            answer = (vote(cid, severity="S1" if cid == "C01" else "S2")
                      if key != "vote-c03-slot-01-try-01" else None)
            if cid == "C02":
                answer = vote(cid, verdict="not-real", severity="none")
        created = real_spawn(name, **kw)
        verification_cids.add(created[0])
        peaks.append(len(verification_cids - set(rk.stops)))
        if answer is not None:
            rk.answers[name] = "```json\n" + json.dumps(answer) + "\n```"
        return created

    monkeypatch.setattr(rk, "spawn_seat", spawn)
    real_save = pr_state.save_state

    def save(directory, state):
        if directory == rdir:
            statuses.append(state["status"])
            if state["status"] == "done":
                assert (rdir / pr_lite.CLAIM).exists()
                assert (rdir / "review/01/stats.json").exists()
        real_save(directory, state)

    monkeypatch.setattr(pr_state, "save_state", save)
    # Two fork cells and one independent cell raise findings; the two fork cells are one source.
    out = run_stage(lite, focus=["general", "always-lens"], parallel=2)
    assert refused_mutators and statuses == ["lite-running", "done"] and max(peaks) == 2
    assert set(rk._children) == set(rk.stops) and not (rdir / pr_lite.CLAIM).exists()
    assert [p.name for p in (rdir / "verify").iterdir()] == ["01"]
    assert out["candidates"] == 4 and out["real"] == 2 and out["claim_findings"] == 1, (
        (rdir / "verify/01/verdicts.jsonl").read_text())
    # The second lite call performs route preflight, but cannot claim or spawn.
    assert len(set(cfg_reads[:6])) == 6 and cfg_reads[6:] == cfg_reads[:6]
    assert LITE["consolidate"] not in cfg_reads
    manifest = read(rdir / "packet/manifest.json")
    assert manifest["pack_budget_tokens"] == int(200_000 * pr_lite.PACK_FRACTION)
    assert manifest["verify"]["escalate_to"] == 2
    assert {cell["delivery"] for cell in manifest["cells"].values()} == {"fork", "independent"}
    assert manifest["seats"][MERGER] == {"kind": "fundi", "model": "gptapi/merge", "version": 1,
                                         "context_window": 10_000}
    assert not friction_of(rdir, "context-window")
    vdir = rdir / "verify/01"
    assert not (vdir / "consolidate").exists() and not (rdir / "packet/files.txt").exists()
    vst, state = read(vdir / "state.json"), pr_state.load_state(rdir)
    assert state["verify"] == vst["summary"] and state["lite"]["verify"] == state["lite"]["review"] == "01"
    rows, raw = pr_claims.load_claim_rows(vdir)
    assert len(raw) == 5 and rows[0]["sources"] == ["lite-fork", LITE["panel"][0]]
    assert vst["ballots"]["C01"]["sources"] == {LITE["panel"][0]: ["anthropic"], LITE["panel"][1]: ["openai"]}
    assert rows[0]["severity"] == "S1" and rows[0]["raised_severity"] == "S2"
    assert rows[2]["family_fallback"]
    assert vst["jobs"]["vote-c03-slot-01-try-01"]["status"] == "unavailable"
    stats = read(rdir / "review/01/stats.json")
    assert stats["phases_s"].keys() == {"gather", "cells", "merge_verify"}
    seats = {r["seat"]: r for r in stats["seats"]}
    assert seats[MERGER]["roles"] == {"merge": 1}
    assert seats[GPT]["roles"] == {"checklist": 1, "vote": 2}
    assert seats[CLAUDE]["roles"] == {"vote": 3}
    assert seats[LITE["panel"][1]]["roles"] == {"cell": 2, "warm": 1}
    assert seats[LITE["panel"][0]]["delivery"] == "independent"
    assert sum(r["children"] for r in stats["seats"]) == len(rk._children)
    assert stats["cost_usd"] == pytest.approx(0.18)
    report = pr_report.write_report(rdir, rdir.parent / "claim-report.md").read_text()
    assert "2 real S1+S2 claims" in report and "Checklist finding" in report and "R000005" in report
    gold = lite.home.projects / "demo/gold/bugs.jsonl"
    gold.write_text(json.dumps({"bug": "stale", "case": "stale-after-change", "commit": lite.run["head"],
                                "grade": "real", "titles": ["Stale a"], "locations": ["src/a.py:1"],
                                "expected_reachability": "real", "test_established": True}) + "\n")
    (comparison,) = analysis.compare_pr(lite.home, [lite.run["run_id"]])
    assert comparison["format"] == "claim-v2" and comparison["raw_rows"] == 5
    assert comparison["classification_accuracy"] == 1.0 and comparison["recall"] == 1.0
    assert comparison["precision"] == 0.5 and comparison["all_child_dollars"] == pytest.approx(stats["cost_usd"])
    assert comparison["all_child_count"] == len(rk._children) and not comparison["children_unknown_kind"]


@pytest.mark.parametrize("failure", ["stop requested", "worker read failed"])
def test_claim_lite_verify_unwind_cleans_children_without_done(claim_lite, monkeypatch, failure):
    lite, _, _ = claim_lite
    rk, rdir = lite.rk, lite.rdir
    stop = pr_lite.StopWatch(rk)
    monkeypatch.setattr(pr_lite, "StopWatch", lambda _: stop)
    original = rk.spawn_seat

    def spawn(name, **kw):
        result = original(name, **kw)
        if kw["preset"] == MERGER:
            if failure == "stop requested":
                stop.stopped.set()
            else:
                info = rk.child_info

                def fail_info(cid):
                    if cid == result[0]:
                        raise RuntimeError(failure)
                    return info(cid)

                monkeypatch.setattr(rk, "child_info", fail_info)
        return result

    statuses = []
    real_save = pr_state.save_state

    def save(directory, state):
        if directory == rdir:
            statuses.append(state["status"])
        real_save(directory, state)

    monkeypatch.setattr(pr_state, "save_state", save)
    monkeypatch.setattr(rk, "spawn_seat", spawn)
    with pytest.raises((Fail, RuntimeError), match=failure):
        run_stage(lite, focus=["general"])
    assert statuses == ["lite-running", "lite-failed"]
    assert not (rdir / pr_lite.CLAIM).exists() and not (rdir / pr_verify.CLAIM).exists()
    assert set(rk._children) == set(rk.stops)
    assert read(rdir / "verify/01/state.json")["status"] == "failed"
    assert not (rdir / "verify/01/verdicts.jsonl").exists()


@pytest.mark.parametrize("failure", ["bad metrics", "late stop", "out-of-band abort"])
def test_completed_verify_survives_incomplete_lite(claim_lite, monkeypatch, failure):
    lite, _, _ = claim_lite
    rk, rdir = lite.rk, lite.rdir
    stop = pr_lite.StopWatch(rk)
    monkeypatch.setattr(pr_lite, "StopWatch", lambda _: stop)
    original_spawn = rk.spawn_seat
    original_stats = pr_lite.lite_stats
    artifacts = {}

    def spawn(name, **kw):
        key = kw["labels"].get("review/job")
        if key == "merge":
            answer = {"claims": [group(1, "R000001", "R000002")]}
        elif key and key.startswith("vote-"):
            answer = vote()
        else:
            return original_spawn(name, **kw)
        rk.answers[name] = "```json\n" + json.dumps(answer) + "\n```"
        return original_spawn(name, **kw)

    def stats(adir, vdir, *args):
        assert pr_state.load_state(rdir)["status"] == "lite-running"
        assert (rdir / pr_lite.CLAIM).exists()
        assert read(vdir / "state.json")["status"] == "done"
        # The two readers still select the published artifact, not an older one.
        assert analysis.latest_attempt(rdir) == pr_report.latest_attempt(rdir / "verify", "verify") == vdir
        for path in (vdir / "state.json", vdir / "verdicts.jsonl", vdir / "claims.jsonl"):
            artifacts[path] = path.read_bytes()
        if failure == "bad metrics":
            next(vdir.rglob("child.json")).write_text("[]")
        summary = original_stats(adir, vdir, *args)
        if failure == "late stop":
            stop.stopped.set()
        elif failure == "out-of-band abort":
            pr_state.save_state(rdir, {"status": "aborted"})
        return summary

    monkeypatch.setattr(rk, "spawn_seat", spawn)
    monkeypatch.setattr(pr_lite, "lite_stats", stats)
    match = {"bad metrics": "child metrics must be an object", "late stop": "stop requested",
             "out-of-band abort": "cannot finish lite from status 'aborted'"}[failure]
    with pytest.raises(Fail, match=match):
        run_stage(lite, focus=["general"])
    assert set(rk.stops) == set(rk._children)
    assert not (rdir / pr_lite.CLAIM).exists()
    status = "aborted" if failure == "out-of-band abort" else "lite-failed"
    assert pr_state.load_state(rdir)["status"] == status
    report = rdir.parent / "incomplete-report.md"
    with pytest.raises(Fail, match=f"{status}.*lite is incomplete"):
        pr_report.write_report(rdir, report)
    assert not report.exists()
    with pytest.raises(Fail, match=f"{status}.*lite is incomplete"):
        analysis.compare_pr(lite.home, [lite.run["run_id"]])
    assert len(artifacts) == 3 and all(path.read_bytes() == data for path, data in artifacts.items())


@pytest.mark.parametrize("error", ["policy", "base", "preset", "route", "gather routing spec", "panel alias"])
def test_claim_lite_validates_before_gather(claim_lite, error):
    from shutil import rmtree

    lite, path, project = claim_lite
    if error == "policy":
        project["lite"]["verify"] = {"compare_base": "yes"}
        path.write_text(json.dumps(project))
        match = r"lite\.verify\.compare_base"
    elif error == "base":
        rmtree(lite.rdir / "base_tree")
        match = "frozen base_tree"
    elif error == "preset":
        del lite.rk.presets[GPT]
        match = GPT
    else:
        seat, model = {"route": (GPT, "vendor/routed-model"),
                       "gather routing spec": (LITE["gather"], "gptapi/gather[prefer=direct]"),
                       "panel alias": (LITE["panel"][0], "claude-opus-5-5")}[error]
        lite.rk.presets[seat] = {**lite.rk.presets[seat], "model": model}
        match = "expected a direct"
    with pytest.raises(Fail, match=match):
        run_stage(lite)
    assert not lite.rk.events


@pytest.mark.parametrize("seat,patch,match", [
    (CLAUDE, {"kind": "fundi"}, "must be kind claude"),
    (CLAUDE, {"model": "gptapi/check"}, "cannot use a GPT model"),
    (CLAUDE, {"model": "claude-opus-5-5"}, "expected a direct"),
    (GPT, {"kind": "claude", "model": "anthropic/check"}, "must be kind fundi"),
    (GPT, {"model": "anthropic/check"}, "requires a claude-kind seat"),
    (LITE["gather"], {"model": "anthropic/gather"}, "requires a claude-kind seat"),
    (MERGER, {"mcp_servers": ["write-server"]}, "mcp_servers must be an explicit subset"),
])
def test_claim_lite_enforces_live_runtime_and_gpt_grants(claim_lite, seat, patch, match):
    lite, _, _ = claim_lite
    lite.rk.presets[seat].update(patch)
    with pytest.raises(Fail, match=match):
        run_stage(lite)
    assert not lite.rk.events


def test_design_keeps_legacy_consolidation_even_with_verify_blocks(lite, tmp_path):
    doc = tmp_path / "design.md"
    doc.write_text("# Design\nKeep a and b consistent.\n")
    project = {"lite": {**LITE, "verify": False}, "verify": False}
    (lite.home.projects / "demo/pr.json").write_text(json.dumps(project))
    # Isolate the two runs even if both IDs would otherwise use the same second.
    lite.rdir.rename(lite.rdir.with_name("prior-pr"))
    lite.rdir, lite.run = pr_runs.pr_run_new(lite.home, "demo", "design", doc=str(doc), daemon=DAEMON)
    prefix = f"lite-{lite.run['run_id']}-"
    lite.rk.answers.update({prefix + k.removeprefix(lite.prefix): answer for k, answer in lite.rk.answers.copy().items()})
    out = run_stage(lite)
    manifest = read(lite.rdir / "packet/manifest.json")
    assert "verify" not in manifest and LITE["consolidate"] in manifest["seats"]
    assert "confirmed" in out and "introduced" not in out
    assert any(s["preset"] == LITE["consolidate"] for s in lite.rk.fork_spawns)
    assert all(s["packet_files"] == ["packet/intent.md"] for s in lite.rk.seat_spawns)


def test_head_only_claim_lite_without_consolidator_or_base(claim_lite, monkeypatch):
    from shutil import rmtree

    lite, path, project = claim_lite
    project["lite"]["verify"] = {"compare_base": False}
    path.write_text(json.dumps(project))
    rmtree(lite.rdir / "base_tree")
    del lite.rk.presets[LITE["panel"][1]]["context_window"]
    original = lite.rk.spawn_seat

    def spawn(name, **kw):
        key = kw["labels"].get("review/job")
        if key == "merge":
            answer = {"claims": [group(1, "R000001", "R000002")]}
        elif key and key.startswith("vote-"):
            assert "Base comparison disabled" in kw["instruction"]
            answer = vote(verdict="real")
        else:
            return original(name, **kw)
        lite.rk.answers[name] = "```json\n" + json.dumps(answer) + "\n```"
        return original(name, **kw)

    monkeypatch.setattr(lite.rk, "spawn_seat", spawn)
    assert run_stage(lite, focus=["general"])["real"] == 1
    [note] = friction_of(lite.rdir, "context-window")
    assert (note["stage"], note["attempt"], note["seat"]) == ("lite", "01", LITE["panel"][1])


@pytest.mark.parametrize("key,value", [
    ("kind", "claude"), ("kind", None), ("tools", None), ("tools", ["read", "bash"]),
    ("mcp_servers", None), ("mcp_servers", ["codescan", "linear"]),
    ("max_children", None), ("max_children", 1),
])
def test_unsafe_reserved_verifier_blocks_lite_before_any_spend(claim_lite, key, value):
    lite, _, _ = claim_lite
    lite.rk.presets[GPT][key] = value
    with pytest.raises(Fail, match=f"{GPT}: " + (".*fundi" if key == "kind" else key)):
        run_stage(lite)
    assert not lite.rk.events
    assert pr_state.load_state(lite.rdir)["status"] == "gathering"


@pytest.mark.parametrize("answer", ["not JSON", "```json\n{}\n```",
                                     '```json\n{"findings": [null]}\n```',
                                     '```json\n{"findings": [], "checklist": [], "process_notes": []}\n```'])
def test_lite_requires_a_usable_panel_response(lite, answer):
    rk = lite.rk
    rk.answers[lite.prefix + "panel-1--whole"] = answer
    rk.answers[lite.prefix + "panel-2--"] = "not JSON"
    if '"findings": []' in answer:
        assert run_stage(lite, focus=["general"])["candidates"] == 0
        assert pr_state.load_state(lite.rdir)["status"] == "done"
    else:
        with pytest.raises(Fail, match="no usable panel response"):
            run_stage(lite, focus=["general"])
        assert pr_state.load_state(lite.rdir)["status"] == "lite-failed"
        assert not (lite.rdir / "verify").exists()


@pytest.mark.parametrize("job", ["gather", "panel-1--whole", "panel-2--warm", "panel-2--general",
                                  "consolidate"])
def test_lite_saves_spawn_id_before_a_failing_session_lookup(lite, monkeypatch, job):
    rk = lite.rk
    attempt = lite.rdir / "review/01"
    unavailable = []
    original_info = rk.child_info
    original_stop = rk.stop

    def check_spawn(spawn):
        def wrapped(name, **kwargs):
            assert kwargs["lookup_session"] is False
            return spawn(name, **kwargs)
        return wrapped

    def info(cid):
        row = original_info(cid)
        if row["labels"]["review/cell"] == job:
            assert read(attempt / "state.json")["children"][cid] == {"job": job, "conversation_id": None}
            unavailable.append(cid)
            raise ConnectError("unavailable", "session lookup failed")
        return row

    def stop(cid, *, report=False):
        original_stop(cid, report=report)
        if cid in unavailable and job == "gather" and report:
            raise Fail("stop unavailable")

    monkeypatch.setattr(rk, "spawn_seat", check_spawn(rk.spawn_seat))
    monkeypatch.setattr(rk, "spawn_fork", check_spawn(rk.spawn_fork))
    monkeypatch.setattr(rk, "child_info", info)
    monkeypatch.setattr(rk, "stop", stop)
    with pytest.raises(ConnectError, match="session lookup failed"):
        run_stage(lite, focus=["general"])

    [cid] = unavailable
    children = read(attempt / "state.json")["children"]
    assert set(children) == set(rk._children) == set(rk.stops)
    expected = {"job": job, "conversation_id": None}
    if job == "gather":
        expected.update(ownership_uncertain=True, stop_error="stop unavailable")
    assert children[cid] == expected
    assert pr_state.load_state(lite.rdir)["status"] == "lite-failed"
    spend = analysis.fresh_child_spend(lite.rdir, {"review": "01"})
    assert spend["all_child_dollars"] is None
    assert any(cid in issue for issue in spend["child_cost_issues"])


def test_lite_records_stop_failure_on_collection_without_losing_result(lite, monkeypatch):
    rk = lite.rk
    original_stop = rk.stop

    def stop(cid, *, report=False):
        original_stop(cid, report=report)
        if rk._children[cid]["name"].endswith("panel-1--whole") and report:
            raise Fail("stop unavailable")

    monkeypatch.setattr(rk, "stop", stop)
    assert run_stage(lite, focus=["general"])["cells"] == 2
    [spawn] = [s for s in rk.seat_spawns if s["labels"]["review/cell"] == "panel-1--whole"]
    cid = spawn["child_id"]
    assert read(lite.rdir / "review/01/state.json")["children"][cid] == {
        "job": "panel-1--whole", "conversation_id": spawn["session_id"],
        "ownership_uncertain": True, "stop_error": "stop unavailable",
    }
