import json
import re
from collections import Counter

import pytest

from review_swarm import pr_claims as pc


@pytest.mark.parametrize("tier,mode,per_claim,escalate", [("lite", "pr", 1, ["S1"]),
                                                       ("full", "pr", 2, [])])
def test_verify_config_defaults(tier, mode, per_claim, escalate):
    assert pc.verify_config({"verify": {}}, tier, mode) == {
        "per_claim": per_claim, "escalate": escalate, "escalate_to": 2,
        "compare_base": True, "cross_family": True,
    }
    assert pc.verify_config({tier: {"verify": {}}}, tier, mode) is not None


@pytest.mark.parametrize("tier", ["lite", "full"])
@pytest.mark.parametrize("block", [{}, {"per_claim": 4}, None])
def test_delta_stays_on_legacy_path(tier, block):
    assert pc.verify_config({"verify": block}, tier, "delta") is None
    assert pc.verify_config({tier: {"verify": block}}, tier, "delta") is None


def test_lite_defaults_are_enabled_only_for_pr_with_a_lite_section():
    defaults = {"per_claim": 1, "escalate": ["S1"], "escalate_to": 2,
                "compare_base": True, "cross_family": True}
    assert pc.verify_config({"lite": {}}, "lite", "pr") == defaults
    assert pc.verify_config({}, "lite", "pr") is None
    assert pc.verify_config({"lite": {}}, "full", "pr") is None
    assert pc.verify_config({"lite": {}}, "lite", "design") is None
    assert pc.verify_config({"lite": {}}, "lite", "delta") is None
    pc.verify_config({"lite": {}}, "lite", "pr")["escalate"].clear()
    assert pc.verify_config({"lite": {}}, "lite", "pr") == defaults


def test_false_disables_and_tier_override_can_reenable_from_defaults():
    assert pc.verify_config({"lite": {}, "verify": False}, "lite", "pr") is None
    assert pc.verify_config({"lite": {"verify": False}}, "lite", "pr") is None
    assert pc.verify_config({"verify": {"per_claim": 4}, "lite": {"verify": False}}, "lite", "pr") is None
    assert pc.verify_config({"verify": False, "lite": {"verify": {}}}, "lite", "pr")["per_claim"] == 1
    assert pc.verify_config({"verify": False, "full": {"verify": {}}}, "full", "pr")["per_claim"] == 2
    assert pc.verify_config({"verify": {}, "lite": {"verify": False}}, "full", "pr")["per_claim"] == 2
    assert pc.verify_config({"verify": False}, "full", "pr") is None


def test_config_overlays_tier_values_fieldwise():
    assert pc.verify_config({"full": {"verify": {}}}, "lite", "pr") is None
    assert pc.verify_config({"verify": None}, "full", "design") is None
    prd = {"verify": {"per_claim": 4, "escalate": ["S1", "S3"], "cross_family": False},
           "lite": {"verify": {"escalate": [], "escalate_to": 1, "compare_base": False}}}
    assert pc.verify_config(prd, "lite", "pr") == {
        "per_claim": 4, "escalate_to": 1, "escalate": [], "cross_family": False, "compare_base": False,
    }
    pc.verify_config(prd, "full", "pr")["escalate"].clear()
    assert pc.verify_config(prd, "full", "pr")["escalate"] == ["S1", "S3"]
    lite = {"verify": {}}
    pc.verify_config(lite, "lite", "pr")["escalate"].clear()
    assert pc.verify_config(lite, "lite", "pr")["escalate"] == ["S1"]


@pytest.mark.parametrize("block,key", [(None, "verify"), (True, "verify"), ([], "verify"), ({"extra": 1}, "extra"),
    ({"per_claim": 0}, "per_claim"), ({"per_claim": True}, "per_claim"),
    ({"per_claim": 1.2}, "per_claim"), ({"escalate_to": -1}, "escalate_to"),
    ({"escalate_to": False}, "escalate_to"), ({"compare_base": 0}, "compare_base"),
    ({"cross_family": "false"}, "cross_family"), ({"escalate": "S1"}, "escalate"),
    ({"escalate": ["S1", "S1"]}, "escalate"), ({"escalate": ["none"]}, "escalate"),
    ({"escalate": [["S1"]]}, "escalate")])
@pytest.mark.parametrize("tier_local", [False, True])
def test_invalid_configs_do_not_enable_verification(block, key, tier_local):
    prd = {"verify": block}
    if tier_local:
        prd = {"full": prd}
    with pytest.raises(ValueError, match=key):
        pc.verify_config(prd, "full", "pr")


def row(file="a.py", **fields):
    return {"id": "same-fingerprint", "title": "Title", "claim": "Claim", "evidence": "Evidence",
            "file": file, "line": 7, **fields}


def group(*members, **fields):
    return {"id": "C77", "title": "Title", "mechanism": "Mechanism", "consequence": "Consequence",
            "file": "a.py", "line": 7, "members": list(members), "representative": members[0], **fields}


def assert_bijection(rows, claims):
    assert Counter(m for c in claims for m in c["members"]) == Counter(r["row_id"] for r in rows)


def test_snapshot_and_merge_use_occurrences_not_legacy_ids_or_locations():
    a, b, c, d = row("b.py"), row(), row(), row(None, id="another")
    c.update(extra_evidence={"citations": ["x:7"]}, row_id="R000002", fingerprints=["older"])
    rows = pc.snapshot_rows([a, b, c], [d])
    assert rows == [{"row_id": f"R{i:06d}", "candidate": r} for i, r in enumerate((a, b, c, d), 1)]
    assert rows[2]["candidate"]["extra_evidence"] is not c["extra_evidence"]
    assert pc.file_buckets(rows, payload=lambda r: r["candidate"]) == [{"file": "", "rows": [rows[3]]},
                                     {"file": "a.py", "rows": rows[1:3]},
                                     {"file": "b.py", "rows": [rows[0]]}]
    doc = {"claims": [group("R000003", id="C789"),
                      group("R000001", "R000002", file="b.py")]}
    claims, notes = pc.merge_claims(rows, doc)
    assert [c["id"] for c in claims] == ["C01", "C02", "C03"]
    assert [c["members"] for c in claims] == [["R000004"], ["R000002", "R000001"], ["R000003"]]
    assert [c["fallback"] for c in claims] == [True, False, False]
    assert claims[1]["representative"] == "R000001"
    assert claims[0]["file"] == "" and rows[3]["candidate"]["file"] is None
    assert any("R000004" in n and "missing" in n for n in notes)
    assert_bijection(rows, claims)
    assert pc.merge_claims(list(reversed(rows)), doc) == (claims, notes)
    assert pc.merge_claims(rows, {"claims": list(reversed(doc["claims"]))})[0] == claims


def test_merge_derives_category_from_all_raising_lenses():
    lenses = {"simplify": {"category": "quality"}, "correctness": {"category": "defect"}}
    rows = pc.snapshot_rows([
        row(lens="simplify", category="defect"),
        row(lens="simplify"),
        row(lens="correctness", category="quality"),
        row(concern="simplify"),
        row(category="quality"),
    ], [])
    claims, _ = pc.merge_claims(rows, {"claims": [
        group("R000001", category="defect"),
        group("R000002", "R000003", id="C78", category="quality"),
    ]}, lenses=lenses)
    assert [c["category"] for c in claims] == ["quality", "defect", "quality", "defect"]
    assert [c["fallback"] for c in claims] == [False, False, True, True]


def test_bucket_order_uses_legacy_id_before_row_id():
    rows = pc.snapshot_rows([row(id="z"), row(id="a"), row(id="a")], [])
    assert pc.file_buckets(rows, payload=lambda r: r["candidate"])[0]["rows"] == [rows[1], rows[2], rows[0]]


@pytest.mark.parametrize("bad,reason", [
    (group("R000001", "R000002", title=""), "title"),
    (group("R000001", "R000099"), "unknown member"),
    (group("R000001", "R000001"), "duplicate membership"),
    (group("R000001", representative="R000002"), "representative"),
    (group("R000001", mechanism=None), "mechanism"),
    (group("R000001", consequence="  "), "consequence"),
    (group("R000001", file=None), "file"),
    (group("R000001", line=True), "line"),
    (group("R000001", line=-1), "line"),
    (group("R000001", id="X77"), "claim id"),
    ({**group("R000001"), "members": []}, "members"),
    ({**group("R000001"), "members": ["R000001", {}]}, "members"),
    ("not a group", "object"),
])
def test_bad_groups_do_not_discard_rows_or_contaminate_unaffected_groups(bad, reason):
    rows = pc.snapshot_rows([row(), row(), row()], [])
    claims, notes = pc.merge_claims(rows, {"claims": [bad, group("R000003", id="C9")]})
    assert_bijection(rows, claims)
    assert [c["fallback"] for c in claims] == [True, True, False]
    assert any(reason in note for note in notes)


def test_duplicates_invalidate_all_implicated_groups_even_if_one_is_malformed():
    rows = pc.snapshot_rows([row()] * 5, [])
    claims, notes = pc.merge_claims(rows, {"claims": [
        group("R000001", "R000002", line=False), group("R000002", "R000003", id="C78"),
        group("R000004", "R000004", id="C79"), group("R000005", id="C80"),
    ]})
    assert_bijection(rows, claims)
    assert [c["fallback"] for c in claims] == [True, True, True, True, False]
    assert sum("duplicate membership" in note for note in notes) == 3


def test_duplicate_proposed_claim_ids_reject_both_groups():
    rows = pc.snapshot_rows([row(), row()], [])
    claims, notes = pc.merge_claims(rows, {"claims": [group("R000001"), group("R000002")]})
    assert_bijection(rows, claims)
    assert all(c["fallback"] for c in claims)
    assert sum("duplicate claim id" in note for note in notes) == 2


@pytest.mark.parametrize("doc", [None, [], {}, {"claims": {}}, {"claims": None}])
def test_invalid_or_absent_merge_falls_back_with_friction(doc):
    rows = pc.snapshot_rows([row(title=None, claim="", evidence=None)], [])
    claims, notes = pc.merge_claims(rows, doc)
    assert_bijection(rows, claims)
    assert claims == [group("R000001", id="C01", title="Not supplied", mechanism="Not supplied",
                            consequence="Not supplied", fallback=True, category="defect")]
    assert notes and "R000001" in notes[0]


def test_empty_merge_and_large_numeric_claim_order():
    assert pc.merge_claims([], {"claims": []}) == ([], [])
    rows = pc.snapshot_rows([row()] * 101, [])
    claims, notes = pc.merge_claims(rows, {"claims": []})
    assert_bijection(rows, claims)
    assert [c["id"] for c in claims[-3:]] == ["C99", "C100", "C101"]
    assert all(c["fallback"] for c in claims) and len(notes) == 101


def test_sources_display_forks_once_and_keep_independent_and_checklist_presets():
    members = [{"raised_by": "fork-a"}, {"raised_by": "fork-b"},
               {"raised_by": ["independent", "independent"]},
               {"raised_by": "checklist-verifier", "source": "claim:some-lens"}]
    assert pc.claim_sources(members, {"fork-a": "fork", "fork-b": "fork",
                                      "independent": "independent"}) == [
        "checklist-verifier", "independent", "lite-fork",
    ]
    assert members[0]["raised_by"] != members[1]["raised_by"]


@pytest.mark.parametrize("kind,model,family", [
    ("fundi", "gpt/gpt-large[sort=price]", "openai"), ("fundi", "gptapi/latest", "openai"),
    ("claude", None, "anthropic"), (None, "anthropic/latest", "anthropic"),
    # Read-only historical attribution, not an eligible spawn configuration.
    ("fundi", "anthropic/latest[prefer=vendor]", "anthropic"),
    ("fundi", None, "unknown"), ("fundi", "gpt-largest", "unknown"),
    ("fundi", "model[prefer=anthropic/]", "unknown"),
])
def test_model_family(kind, model, family):
    assert pc.model_family(kind, model) == family


GPT = ("verify-g", "openai")
CLAUDE = ("verify-c", "anthropic")
UNKNOWN = ("verify-u", "unknown")
GPT2 = ("verify-g-alt", "openai")
CLAUDE2 = ("verify-c-alt", "anthropic")


@pytest.mark.parametrize("seats,raisers,used,cross,opposite,expected", [
    ([GPT, CLAUDE], {"r": "openai"}, set(), True, None, CLAUDE),
    ([CLAUDE, GPT], {"r": "anthropic"}, set(), True, None, GPT),
    ([GPT, CLAUDE], {"r": "openai", "s": "anthropic"}, set(), True, None, CLAUDE),
    ([CLAUDE, GPT], {"r": "openai", "s": "anthropic"}, {CLAUDE[0]}, True, None, GPT),
    ([CLAUDE, CLAUDE2, GPT], {"r": "openai"}, {CLAUDE[0]}, True, None, CLAUDE2),
    ([GPT, GPT2, CLAUDE], {"r": "unknown"}, {GPT[0]}, True, None, CLAUDE),
    ([UNKNOWN, GPT, CLAUDE], {"r": "unknown"}, set(), True, None, GPT),
    ([GPT, CLAUDE], {GPT[0]: "unknown"}, set(), True, None, CLAUDE),
    ([GPT, CLAUDE], {GPT[0]: "openai"}, {CLAUDE[0]}, True, None, None),
    ([GPT, CLAUDE], {"r": "openai"}, set(), False, None, GPT),
    ([GPT, CLAUDE], {"r": "anthropic"}, set(), True, "openai", CLAUDE),
    ([UNKNOWN, GPT, CLAUDE], {}, set(), False, "openai", CLAUDE),
    ([UNKNOWN, GPT], {}, set(), True, "unknown", GPT),
    ([UNKNOWN], {}, set(), True, "openai", UNKNOWN),
])
def test_choose_verifier(seats, raisers, used, cross, opposite, expected):
    assert pc.choose_verifier(seats, raisers, used, cross_family=cross, opposite_of=opposite) == expected


def vote(**fields):
    return {"claim": "C01", "verdict": "introduced", "severity": "S1", "trigger": "a.py:7",
            "base": "base a.py:7", "checked": ["a.py"], "refutation": "", **fields}


@pytest.mark.parametrize("field", list(vote()))
def test_missing_vote_fields_do_not_uphold(field):
    raw = vote()
    del raw[field]
    with pytest.raises(ValueError, match=field):
        pc.validate_vote("C01", raw, compare_base=True, format=pc.LEGACY_FORMAT)


@pytest.mark.parametrize("fields,reason", [
    ({"claim": "C02", "claim_id": "C01"}, "claim"), ({"verdict": "contested"}, "verdict"),
    ({"verdict": []}, "verdict"), ({"severity": "S9"}, "severity"),
    ({"severity": "none"}, "severity"), ({"trigger": "  "}, "trigger"),
    ({"base": ""}, "base"), ({"refutation": None}, "refutation"),
    ({"checked": "a.py"}, "checked"), ({"checked": [1]}, "checked"),
    ({"checked": []}, "checked"), ({"checked": ["   "]}, "checked"),
    ({"verdict": "pre-existing"}, "severity"), ({"verdict": "not-real"}, "refutation"),
])
def test_invalid_votes_do_not_uphold(fields, reason):
    with pytest.raises(ValueError, match=reason):
        pc.validate_vote("C01", vote(**fields), compare_base=True, format=pc.LEGACY_FORMAT)


def test_legacy_vote_key_does_not_substitute_for_claim():
    raw = vote(claim_id="C01")
    del raw["claim"]
    with pytest.raises(ValueError, match="claim must match"):
        pc.validate_vote("C01", raw, compare_base=True, format=pc.LEGACY_FORMAT)


@pytest.mark.parametrize("severity", ["S2", "S3", "none"])
def test_pre_existing_vote_accepts_non_s1_severity(severity):
    raw = vote(verdict="pre-existing", severity=severity)
    assert pc.validate_vote("C01", raw, compare_base=True, format=pc.LEGACY_FORMAT) == raw


@pytest.mark.parametrize("verdict", ["introduced", "incomplete", "pre-existing"])
def test_no_positive_verdict_without_comparison(verdict):
    with pytest.raises(ValueError, match="compare_base"):
        pc.validate_vote("C01", vote(verdict=verdict, severity="S2"), compare_base=False, format=pc.LEGACY_FORMAT)


def test_incomplete_vote_requires_base_trigger_and_separate_guard_evidence():
    raw = vote(verdict="incomplete", severity="S2",
               added_guard="tree/a.py:7 `if blocked:` skips requests without a key")
    assert pc.validate_vote("C01", raw, compare_base=True, format=pc.LEGACY_FORMAT) == raw
    for key, value in [("base", ""), ("trigger", " "), ("added_guard", "\t"),
                       ("added_guard", []), ("severity", "none")]:
        with pytest.raises(ValueError, match=key):
            pc.validate_vote("C01", dict(raw, **{key: value}), compare_base=True, format=pc.LEGACY_FORMAT)
    del raw["added_guard"]
    with pytest.raises(ValueError, match="added_guard"):
        pc.validate_vote("C01", raw, compare_base=True, format=pc.LEGACY_FORMAT)


def test_vote_validation_accepts_only_evidence_presence_contract():
    for raw in (vote(),
                vote(verdict="not-real", refutation="not reachable", checked=[], base="", trigger=""),
                vote(verdict="unproven", checked=[], base="", trigger="")):
        assert pc.validate_vote("C01", raw, compare_base=True, format=pc.LEGACY_FORMAT) == raw
        if raw["verdict"] in ("not-real", "unproven"):
            assert pc.validate_vote("C01", raw, compare_base=False, format=pc.LEGACY_FORMAT) == raw


@pytest.mark.parametrize("first", [None, vote(severity="S2"), vote(severity="S3"),
    vote(verdict="pre-existing", severity="S2"), vote(verdict="not-real", refutation="x"),
    vote(verdict="unproven")])
def test_no_escalation_for_other_first_slot_outcomes(first):
    cfg = pc.verify_config({"verify": {}}, "lite", "pr")
    assert pc.required_votes(cfg, first) == 1


def test_escalation_total_never_decreases_baseline():
    assert pc.required_votes(pc.verify_config({"verify": {}}, "lite", "pr"), vote(verdict="real")) == 2
    assert pc.required_votes(pc.verify_config({"verify": {}}, "full", "pr"), vote(verdict="real")) == 2
    assert pc.required_votes({"per_claim": 4, "escalate_to": 2, "escalate": ["S1"]}, vote(verdict="real")) == 4


@pytest.mark.parametrize("votes,required,expected", [
    ([], 1, ("unproven", "none")), ([None, vote()], 2, ("unproven", "none")),
    ([vote(), vote(severity="S3")], 2, ("introduced", "S3")),
    ([vote(verdict="incomplete", severity=s, added_guard="guard evidence") for s in ("S2", "S3")],
     2, ("incomplete", "S3")),
    ([vote(), vote(verdict="incomplete", added_guard="guard evidence")], 2, ("contested", "none")),
    ([vote(verdict="pre-existing", severity=s) for s in ("S2", "none")], 2, ("pre-existing", "none")),
    ([vote(), vote(verdict="unproven"), None], 3, ("contested", "none")),
    ([vote(verdict="not-real", refutation="no trigger")] * 2, 2, ("not-real", "none")),
    ([vote(verdict="unproven")], 1, ("unproven", "none")),
])
def test_aggregate_votes(votes, required, expected):
    assert pc.aggregate_votes(votes, required) == expected


def persist(vdir, merge, verdicts):
    (vdir / "state.json").write_text(json.dumps({"format": "claim-v1"}))
    (vdir / "merge.json").write_text(json.dumps(merge))
    (vdir / "verdicts.jsonl").write_text("".join(json.dumps(v) + "\n" for v in verdicts))


def disk_fixture(count=3):
    rows = pc.snapshot_rows([row()] * count, [])
    claims, notes = pc.merge_claims(rows, {"claims": [group("R000001")] if count else []})
    for claim in claims:
        del claim["category"]
    merge = {"format": "claim-v1", "rows": rows, "claims": claims, "notes": notes}
    # Construct the writer schema independently; merge-only fallback is not persisted here.
    verdicts = [{"format": "claim-v1", "id": c["id"], "title": c["title"],
                 "mechanism": c["mechanism"], "consequence": c["consequence"], "file": c["file"],
                 "line": c["line"], "representative": c["representative"], "members": c["members"].copy(),
                 "sources": ["a"], "raised_by": ["a"], "raised_severity": "S2", "severity": "none",
                 "verdict": "unproven", "votes": [], "same_family": False, "family_fallback": False}
                for c in claims]
    if verdicts:
        raw = pc.validate_vote("C01", vote(verdict="pre-existing", severity="S2"), compare_base=True,
                               format=pc.LEGACY_FORMAT)
        verdict, severity = pc.aggregate_votes([raw], required=1)
        verdicts[0].update(verdict=verdict, severity=severity, votes=[
            dict(raw, seat="verifier", family="anthropic", slot=1, same_family=False),
        ])
    return merge, verdicts


@pytest.mark.parametrize("count", [0, 101])
def test_disk_reader_accepts_empty_and_returns_numeric_order_with_raw_rows(tmp_path, count):
    merge, verdicts = disk_fixture(count)
    persist(tmp_path, merge, list(reversed(verdicts)))
    loaded, raw = pc.load_claim_rows(tmp_path)
    if count:
        assert [v["fallback"] for v in loaded[:2]] == [False, True]
    assert loaded == [dict(v, fallback=c["fallback"]) for v, c in zip(verdicts, merge["claims"])]
    assert raw == {r["row_id"]: r["candidate"] for r in merge["rows"]}
    assert all("fallback" not in json.loads(line)
               for line in (tmp_path / "verdicts.jsonl").read_text().splitlines())


def test_disk_reader_keeps_older_flat_rows(tmp_path):
    merge, verdicts = disk_fixture(1)
    merge["rows"] = [dict(row(candidate={"source": "operator"}), row_id="R000001")]
    persist(tmp_path, merge, verdicts)
    assert pc.load_claim_rows(tmp_path)[1] == {"R000001": merge["rows"][0]}


def test_disk_reader_accepts_matching_optional_fallback(tmp_path):
    merge, verdicts = disk_fixture(2)
    for verdict, claim in zip(verdicts, merge["claims"]):
        verdict["fallback"] = claim["fallback"]
    persist(tmp_path, merge, verdicts)
    assert pc.load_claim_rows(tmp_path)[0] == verdicts


@pytest.mark.parametrize("key,change,reason", [
    ("rows", lambda rows: rows.pop(0), "unknown member"),
    ("rows", lambda rows: rows.append(rows[0]), "duplicate row_id"),
    ("claims", lambda claims: claims.pop(0), "missing from claims"),
    ("claims", lambda claims: claims.append(claims[0]), "duplicate claim id"),
    ("claims", lambda claims: claims[1].update(members=["R000002", "R000001"]), "duplicate membership"),
    ("claims", lambda claims: claims[1].update(representative="R000001"), "representative"),
    ("verdicts", lambda verdicts: verdicts.pop(0), "missing verdicts"),
    ("verdicts", lambda verdicts: verdicts.append(verdicts[0]), "duplicate verdict"),
    ("verdicts", lambda verdicts: verdicts[1].update(members=["R000001"]), "members does not match"),
    ("verdicts", lambda verdicts: verdicts[1].update(representative="R000001"), "representative does not match"),
    ("verdicts", lambda verdicts: verdicts[1].update(line=True), "line does not match"),
    ("verdicts", lambda verdicts: verdicts[1].update(fallback=False), "fallback does not match"),
    ("verdicts", lambda verdicts: verdicts[1].update(fallback=1), "fallback does not match"),
    ("verdicts", lambda verdicts: verdicts[1].update(fallback=None), "fallback does not match"),
    ("verdicts", lambda verdicts: verdicts[1].pop("same_family"), "same_family must be a boolean"),
    ("verdicts", lambda verdicts: verdicts[1].update(family_fallback=0), "family_fallback must be a boolean"),
    ("verdicts", lambda verdicts: verdicts[1].update(verdict="holds"), "invalid verdict"),
    ("verdicts", lambda verdicts: verdicts[1].update(severity="major"), "invalid severity"),
    ("verdicts", lambda verdicts: verdicts[1].update(raised_severity="major"), "invalid raised_severity"),
])
def test_disk_reader_rejects_corrupt_relationships_or_enums(tmp_path, key, change, reason):
    merge, verdicts = disk_fixture()
    change(verdicts if key == "verdicts" else merge[key])
    persist(tmp_path, merge, verdicts)
    filename = "verdicts.jsonl" if key == "verdicts" else "merge.json"
    with pytest.raises(ValueError, match=re.escape(filename) + ".*" + reason):
        pc.load_claim_rows(tmp_path)


@pytest.mark.parametrize("name", ["state.json", "merge.json", "verdicts.jsonl"])
@pytest.mark.parametrize("replacement,line", [("[]", ""), ("not-json", ":1")])
def test_disk_reader_rejects_replaced_json(tmp_path, name, replacement, line):
    persist(tmp_path, *disk_fixture())
    (tmp_path / name).write_text(replacement)
    with pytest.raises(ValueError, match=re.escape(name + line)):
        pc.load_claim_rows(tmp_path)


def test_verifier_retry_uses_peer_provenance_not_failed_seat_families():
    # The failed GPT job reserves its seat. The viable peer is Claude, so
    # another GPT seat gives diversity even if the original plan was Claude.
    assert pc.choose_verifier([GPT, CLAUDE, CLAUDE2, GPT2], {}, {GPT[0], CLAUDE[0]},
                              cross_family=True, peer_families={"anthropic"},
                              prefer_family="anthropic") == GPT2
    # If GPT raised the claim, outside-family outranks that diversity.
    assert pc.choose_verifier([GPT, CLAUDE, CLAUDE2, GPT2], {"r": "openai"}, {GPT[0], CLAUDE[0]},
                              cross_family=True, peer_families={"anthropic"},
                              prefer_family="openai") == CLAUDE2


def reachability_vote(**fields):
    return dict(vote(verdict="real", base="", added_guard="", attribution="unknown",
                     preconditions=[{"condition": "Key supplied", "source": "documented-action", "file": "guide.md",
                                     "line": 7, "quote": "Set the key", "explanation": "Users set it before starting"}]),
                **fields)


def test_v2_head_only_and_inconclusive_base_do_not_remove_a_real_vote():
    raw = reachability_vote()
    assert pc.validate_vote("C01", raw, compare_base=False) == raw
    inconclusive = dict(raw, base="base cannot be traced beyond src/a.py:2")
    assert pc.validate_vote("C01", inconclusive, compare_base=True) == inconclusive
    assert pc.required_votes(pc.verify_config({"verify": {}}, "lite", "pr"), raw) == 2


@pytest.mark.parametrize("change", [{"source": "fixture"}, {"line": True}, {"line": 0}, {"file": ""},
                                    {"quote": ""}, {"condition": ""}, {"explanation": ""}])
def test_v2_production_precondition_has_checkable_structure(change):
    raw = reachability_vote()
    raw["preconditions"][0].update(change)
    with pytest.raises(ValueError, match="preconditions"):
        pc.validate_vote("C01", raw, compare_base=True)


@pytest.mark.parametrize("changes,match", [({"preconditions": []}, "production preconditions"),
    ({"attribution": "introduced"}, "base comparison evidence"),
    ({"attribution": "incomplete", "base": "base evidence"}, "added_guard"),
    ({"trigger": ""}, "head trigger"), ({"checked": []}, "checked"),
    ({"verdict": "not-real", "severity": "none"}, "refutation")])
def test_v2_rejects_incomplete_evidence(changes, match):
    with pytest.raises(ValueError, match=match):
        pc.validate_vote("C01", reachability_vote(**changes), compare_base=True)


def test_v1_projection_reaggregates_attribution_only_dispute_and_preserves_missing_slots(tmp_path):
    merge, rows = disk_fixture(2)
    rows[0].update(verdict="contested", severity="none", votes=[vote(severity="S2", slot=1),
                   vote(verdict="pre-existing", severity="S3", slot=2)])
    rows[1].update(verdict="unproven", votes=[{"slot": 1, "verdict": None, "error": "timeout"},
                                            vote(claim="C02", trigger="", slot=2)])
    persist(tmp_path, merge, rows)
    (tmp_path / "state.json").write_text(json.dumps({"format": "claim-v1", "config": {"per_claim": 2}}))
    native, _ = pc.load_claim_rows(tmp_path)
    projected, _ = pc.load_claim_rows(tmp_path, reachability=True)
    assert native[0]["verdict"] == "contested"
    assert (projected[0]["verdict"], projected[0]["severity"], projected[0]["attribution"]) == ("real", "S3", "unknown")
    assert [v["attribution"] for v in projected[0]["votes"]] == ["introduced", "pre-existing"]
    assert all("preconditions" not in v for v in projected[0]["votes"])
    assert projected[1]["verdict"] == "unproven"
    assert projected[1]["votes"][0]["error"] == "timeout"
    assert projected[1]["votes"][1]["error"].startswith("invalid historical vote")
    assert pc.load_claim_rows(tmp_path)[0] == native


@pytest.mark.parametrize("kind", ["escalated", "duplicate", "empty"])
def test_v1_projection_does_not_certify_missing_or_duplicate_required_votes(kind):
    cfg = {"per_claim": 1, "escalate": ["S1"], "escalate_to": 2, "compare_base": True}
    first = vote(slot=1)
    votes = [first] if kind == "escalated" else [first, first.copy()] if kind == "duplicate" else []
    row = {"id": "C01", "verdict": "introduced", "severity": "S1", "votes": votes}
    projected = pc._project_v1_row(row, cfg)
    assert (projected["verdict"], projected["severity"]) == ("unproven", "none")
    assert any(v["verdict"] is None for v in projected["votes"])
    assert all("preconditions" not in v for v in projected["votes"])
