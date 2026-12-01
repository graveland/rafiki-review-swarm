"""Exercise claim report dispatch and rendering through on-disk attempts."""

import json
import re

import pytest

from review_swarm import pr_claims, pr_report
from review_swarm.common import Fail
from tests import test_claim_stage as driver
from tests.test_pr_report import make_run, section, wrj


SEATS = {
    "fork-a": {"kind": "fundi", "model": "gpt/gpt-5", "family": "openai"},
    "fork-b": {"kind": "fundi", "model": "gpt/gpt-5", "family": "openai"},
    "independent": {"kind": "claude", "model": "anthropic/sonnet", "family": "anthropic"},
    "check-a": {"kind": "claude", "model": "anthropic/sonnet", "family": "anthropic"},
    "check-b": {"kind": "fundi", "model": "gptapi/gpt-5", "family": "openai"},
}


def dump(path, value):
    path.write_text(json.dumps(value) + "\n")


def candidate(id, title, severity, raised_by, *, file="src/a.go", line=7, **extra):
    return dict(id=id, title=title, file=file, line=line, severity=severity, raised_by=raised_by,
                claim=f"{title} mechanism", evidence=f"{title} original evidence", **extra)


def group(id, members, representative=None, **extra):
    occurrence = representative if representative is not None else members[0]
    raw = occurrence["candidate"]
    return dict(id=id, members=[r["row_id"] for r in members], representative=occurrence["row_id"],
                title=raw["title"], mechanism=raw["claim"], consequence=f"{raw['title']} consequence",
                file=raw["file"], line=raw["line"], **extra)


def vote(verdict, severity, *, seat="check-a", family="anthropic", trigger="", base="",
         refutation="", checked=(), error=None):
    slot = dict(seat=seat, family=family, same_family=False, verdict=verdict)
    if verdict is None:
        return dict(slot, error=error)
    return dict(slot, severity=severity, trigger=trigger, base=base, refutation=refutation, checked=list(checked))


def verdict(claim, result, severity, raised, votes, *, sources=("independent",),
            raised_by=("independent",), same_family=False, family_fallback=False):
    slots = [dict(v, slot=i, claim=claim["id"]) for i, v in enumerate(votes, 1)]
    return dict({k: v for k, v in claim.items() if k != "fallback"}, format=pr_claims.LEGACY_FORMAT,
                verdict=result, severity=severity, raised_severity=raised, votes=slots,
                sources=list(sources), raised_by=list(raised_by), same_family=same_family,
                family_fallback=family_fallback)


def positive(severity, *, result="introduced"):
    return vote(result, severity, trigger="tree/src/a.go:7 `return early`",
                base="base_tree/src/a.go:9 `return normal`", checked=["src/other.go:18"])


def attempt(tmp_path, *, empty=False, include_incomplete=False):
    _, rdir = make_run(tmp_path, mode="delta")
    radir = rdir / "review" / "02"
    radir.mkdir()
    wrj(radir / "checklist.jsonl", [{"lens": "selected-lens", "answer": "nothing", "reason": "selected reason"}])
    wrj(radir / "prior.jsonl", [{"id": "old-finding", "status": "fixed", "reason": "selected prior"}])
    wrj(rdir / "friction.jsonl", [
        {"kind": "run-level", "note": "untagged run note"},
        {"kind": "packet", "stage": "gather", "note": "shared packet note"},
        {"kind": "context-window", "stage": "lite", "note": "lite pre-attempt seat policy"},
        {"kind": "preflight", "stage": "verify-pr", "note": "verify pre-attempt note"},
        {"kind": "review", "stage": "lite", "attempt": "02", "note": "selected panel note"},
        {"kind": "parse-error", "stage": "verify-pr", "attempt": "02", "note": "selected verifier note"},
        {"kind": "same-family", "stage": "verify-pr", "attempt": "02",
         "note": "C01: availability weakened family separation"},
        {"kind": "merge-fallback", "stage": "verify-pr", "attempt": "01", "note": "STALE VERIFY"},
        {"kind": "review", "stage": "review", "attempt": "03", "note": "STALE REVIEW"},
        {"kind": "packet", "stage": "gather", "attempt": "02", "note": "UNSELECTED STAGE"},
    ])
    stale_review = rdir / "review" / "03"
    wrj(stale_review / "checklist.jsonl", [{"lens": "STALE CHECKLIST"}])
    wrj(stale_review / "prior.jsonl", [{"reason": "STALE PRIOR"}])
    vdir = rdir / "verify" / "02"
    vdir.mkdir()
    dump(vdir / "state.json", {"format": pr_claims.LEGACY_FORMAT, "stage": "lite", "review": "02", "seats": SEATS,
                               "ballots": {"C01": {"sources": {"fork-a": ["openai"], "fork-b": ["openai"],
                                                               "independent": ["anthropic"]}},
                                           "C03": {"sources": {"untracked": ["unknown"]}}}})
    (vdir / "slot").mkdir()
    dump(vdir / "slot" / "child.json", {"preset": "check-a", "input_tokens": 123, "output_tokens": 45})

    # The first two rows have equal fingerprints and different supplied text.
    c1 = candidate("a" * 12, "socket | leak\n## forged", "S1", "fork-a", meta={"nullable": None})
    c2 = dict(c1, raised_by="fork-b", evidence="second occurrence\n```\n## fake heading ó")
    c3 = dict(c1, raised_by="independent", evidence="strongest evidence with `ticks`")
    c4 = candidate("b" * 12, "same anchor, other consequence", "S3", "independent")
    c5 = candidate("c" * 12, "uncertain output", "S2", "untracked")
    c6 = candidate("d" * 12, "old behavior", "S1", "independent", line=9)
    c7 = candidate("e" * 12, "not yet located", "S2", [], file="", line=0)
    c8 = candidate("f" * 12, "synthesized checklist refutation", "S3", "check-a",
                   source="claim:selected-lens", evidence_notes=["refutation occurrence detail"])
    rows = pr_claims.snapshot_rows([c1, c2, c3, c4, c5, c6, c7], [c8])
    a, b, c, d, e, f, g, h = rows
    claims = [group("C01", [a, b, c], c, fallback=False), group("C02", [d], fallback=False),
              group("C03", [e], fallback=False), group("C04", [f], fallback=False),
              group("C05", [g], fallback=True), group("C06", [h], fallback=False)]
    claims[5].update(mechanism="merge-only mechanism", consequence="merge-only consequence", line=14)
    verdicts = [verdict(claims[0], "introduced", "S2", "S1", [positive("S2")],
                        sources=("lite-fork", "independent"), raised_by=("fork-a", "fork-b", "independent"),
                        same_family=True, family_fallback=True),
                verdict(claims[1], "introduced", "S3", "S3", [positive("S3")]),
                verdict(claims[2], "contested", "none", "S2", [dict(positive("S2"), checked="malformed"),
                        vote("not-real", "none", seat="check-b", family="openai",
                             refutation="tree/src/a.go:12 rejects it"),
                        vote(None, None, seat="untracked-check", family="unknown", error="invalid reply")],
                        raised_by=("untracked",), sources=("untracked",)),
                verdict(claims[3], "pre-existing", "S2", "S1", [positive("S2", result="pre-existing")]),
                verdict(claims[4], "unproven", "none", "S2", [], raised_by=(), sources=()),
                verdict(claims[5], "not-real", "none", "S3", [
                    vote("not-real", "none", refutation="tree/src/a.go:10 prevents the result",
                         checked=["additional negative detail"]),
                    vote("not-real", "none", seat="check-b", family="openai", refutation="second refuting line")])]
    if include_incomplete:
        for severity in ("S3", "S2", "S1"):
            raw = candidate(severity, f"safeguard gap {severity}", severity, "independent")
            occurrence = dict(row_id=f"R{len(rows) + 1:06d}", candidate=raw)
            claim = group(f"C{len(claims) + 1:02d}", [occurrence], fallback=False)
            rows.append(occurrence)
            claims.append(claim)
            evidence = dict(positive(severity, result="incomplete"),
                            added_guard="tree/src/a.go:10 `if blocked` misses requests without a key")
            verdicts.append(verdict(claim, "incomplete", severity, severity, [evidence]))
    if empty:
        rows, claims, verdicts = [], [], []
    else:
        wrj(vdir / "claims.jsonl", [{"lens": "selected-lens", "verdict": "refuted", "findings": [c8]}])
    dump(vdir / "merge.json", {"format": pr_claims.LEGACY_FORMAT, "rows": rows[::-1], "claims": claims, "notes": []})
    wrj(vdir / "verdicts.jsonl", verdicts[::-1])
    return rdir, vdir, rows


def test_report_orders_incomplete_by_verified_severity_and_counts_only_s1_s2(tmp_path):
    rdir, _, _ = attempt(tmp_path, include_incomplete=True)
    text = pr_report.write_report(rdir, tmp_path / "report.md").read_text()
    assert "**3 S1+S2 claims against the PR (introduced or incomplete)**" in text
    incomplete = "Incomplete (added safeguard misses a case)"
    assert text.index("## Introduced") < text.index(f"## {incomplete}") < text.index("## Contested")
    body = section(text, incomplete)
    assert re.findall(r"^### (C\d+):", body, re.M) == ["C09", "C08", "C07"]
    assert "Added safeguard / missed case: tree/src/a.go:10" in body
    assert "misses requests without a key" in body
    assert "| `verify/02/C08` | incomplete | S2 |" in text
    assert "### R000010 (C08)" in text


def test_claim_report_sections_headline_votes_and_provenance(tmp_path):
    rdir, _, _ = attempt(tmp_path)
    text = pr_report.write_report(rdir, tmp_path / "report.md").read_text()
    assert text.startswith("# Review: demo delta ")
    assert "**1 S1+S2 claim against the PR (introduced or incomplete)**" in text
    assert "2 introduced; 0 incomplete; 1 contested; 1 pre-existing; 1 unproven; 1 not-real." in text
    assert "Pre-existing claims are not charged to the PR" in text
    assert re.findall(r"^## (.+)$", text, re.M) == [
        "Introduced", "Incomplete (added safeguard misses a case)", "Contested", "Pre-existing", "Unproven", "Not real", "Checklist diagnostics",
        "Prior findings", "Triage", "Process", "Cost", "Appendix: raw rows", "Disposition"]
    introduced = section(text, "Introduced")
    assert re.findall(r"^### (C\d+):", introduced, re.M) == ["C01", "C02"]
    assert "- Verified severity: S2\n- Raised severity: S1" in introduced
    assert "- Strongest row: `R000003` at src/a.go:7" in introduced
    assert "- Members: R000001, R000002, R000003" in introduced
    assert "Distinct sources: independent, lite-fork (same-family; family fallback)" in introduced
    assert "Head / trigger: tree/src/a.go:7" in introduced and "Base: base" in introduced
    contested = section(text, "Contested")
    for fragment in ("introduced; severity: S2", "not-real; severity: none", "tree/src/a.go:12 rejects it",
                     "invalid reply", "no verdict", "family: unknown", "unknown source provenance"):
        assert fragment in contested
    assert "Invalid checked field (expected a list): malformed" in contested
    assert "- Checked: m" not in contested
    assert "(unlocated)" in section(text, "Unproven")
    negative = section(text, "Not real")
    assert "`C06`" in negative and "tree/src/a.go:10 prevents the result" in negative
    assert "additional negative detail" not in negative
    assert "additional negative detail" in section(text, "Appendix: raw rows")
    appendix = section(text, "Appendix: raw rows")
    assert "second refuting line" in appendix
    for detail in ("Mechanism: merge-only mechanism", "Consequence: merge-only consequence",
                   "Claim location: src/a.go:14", "Members: R000008"):
        assert detail in appendix and detail not in negative
    checklist = section(text, "Checklist diagnostics")
    assert "selected reason" in checklist and "refuted" in checklist and '"findings"' not in checklist
    assert "selected prior" in section(text, "Prior findings")
    assert "STALE" not in text and "foo:9" not in text
    process = section(text, "Process")
    assert "parse-error" in process
    assert "### family-fallback" in process and "### same-family" not in process
    for note in ("untagged run note", "shared packet note", "lite pre-attempt seat policy",
                 "verify pre-attempt note", "selected panel note", "selected verifier note"):
        assert note in process
    assert "UNSELECTED STAGE" not in process
    cost = section(text, "Cost")
    assert "| check-a | 1 | 123 | 45 | 0 |" in cost
    assert "anthropic/sonnet" in cost and "review-pr:verify-3" not in cost


def test_triage_and_raw_occurrences_are_lossless_and_deterministic(tmp_path):
    rdir, _, rows = attempt(tmp_path)
    out = tmp_path / "report.md"
    first = pr_report.write_report(rdir, out).read_bytes()
    assert first == pr_report.write_report(rdir, out).read_bytes()
    text = first.decode()
    triage = section(text, "Triage")
    entries = [line for line in triage.splitlines() if line.startswith("| `verify/")]
    assert len(entries) == 6 and all(line.count("|") == 7 for line in entries)
    assert set(re.findall(r"`verify/02/(C\d+)`", triage)) == {f"C{i:02d}" for i in range(1, 7)}
    assert "socket &#124; leak / &#35;&#35; forged" in triage
    appendix = section(text, "Appendix: raw rows")
    recovered = [json.loads(raw) for raw in re.findall(r"^```json\n(.*?)\n```$", appendix, re.M | re.S)]
    assert recovered == [r["candidate"] for r in rows]
    assert "### R000007 (C05)\n\n- Merge fallback: yes; original tier: S2" in appendix


def test_empty_claim_attempt_does_not_use_old_full_format_or_attempt(tmp_path):
    rdir, _, _ = attempt(tmp_path, empty=True)
    text = pr_report.write_report(rdir, tmp_path / "empty.md").read_text()
    assert "**0 S1+S2 claims against the PR (introduced or incomplete)**" in text
    assert "## Confirmed" not in text and "leaks a socket" not in text
    for _, title in pr_report.CLAIM_SECTIONS:
        assert section(text, title).strip() == "(none)"
    assert section(text, "Appendix: raw rows").strip() == "(none)"


@pytest.mark.parametrize("value", [None, "other-v2"])
def test_unknown_format_fails_without_writing(tmp_path, value):
    rdir, vdir, _ = attempt(tmp_path, empty=True)
    dump(vdir / "state.json", {"format": value})
    out = tmp_path / "unknown.md"
    with pytest.raises(Fail, match="unknown verify format"):
        pr_report.write_report(rdir, out)
    assert not out.exists()


def test_shared_reader_error_is_reported_as_fail(tmp_path):
    rdir, vdir, _ = attempt(tmp_path)
    (vdir / "verdicts.jsonl").write_text("")
    with pytest.raises(Fail, match="missing verdicts"):
        pr_report.write_report(rdir, tmp_path / "invalid.md")


def test_claim_report_refuses_inside_run_and_leaves_run_unchanged(tmp_path):
    rdir, _, _ = attempt(tmp_path)

    def snapshot():
        return {path.relative_to(rdir): path.read_bytes() for path in rdir.rglob("*") if path.is_file()}

    before = snapshot()
    with pytest.raises(Fail, match="outside the run"):
        pr_report.write_report(rdir, rdir / "subdir" / "report.md")
    assert not (rdir / "subdir").exists()
    pr_report.write_report(rdir, tmp_path / "report.md")
    assert snapshot() == before


def test_claim_delta_prior_is_one_safe_line_per_answer(tmp_path):
    rdir, _, _ = attempt(tmp_path, empty=True)
    wrj(rdir / "review/02/prior.jsonl", [{
        "id": "old`id\n## Injected id",
        "status": "fixed\r## Injected status",
        "reason": "reason\u2028## Triage\n| injected |",
        "raised_by": "raiser\x85## Injected raiser",
    }])
    text = pr_report.write_report(rdir, tmp_path / "report.md").read_text()
    prior, = section(text, "Prior findings").strip().splitlines()
    assert prior == ("- old&#96;id / &#35;&#35; Injected id: fixed / &#35;&#35; Injected status - "
                     "reason / &#35;&#35; Triage / &#124; injected &#124; "
                     "(raised by raiser / &#35;&#35; Injected raiser)")
    assert text.count("\n## Triage\n") == 1


def test_claim_report_orders_tied_claim_ids_numerically(tmp_path):
    rdir, vdir, _ = attempt(tmp_path, empty=True)
    raw = pr_claims.snapshot_rows([candidate(str(i), f"issue {i}", "S2", "independent")
                                  for i in (100, 11, 99)], [])
    groups = [group(f"C{i}", [row], fallback=False) for i, row in zip((100, 11, 99), raw)]
    dump(vdir / "merge.json", {"format": pr_claims.LEGACY_FORMAT, "rows": raw, "claims": groups, "notes": []})
    wrj(vdir / "verdicts.jsonl", [verdict(c, "introduced", "S2", "S2", [positive("S2")]) for c in groups])
    text = pr_report.write_report(rdir, tmp_path / "report.md").read_text()
    assert re.findall(r"^### (C\d+):", section(text, "Introduced"), re.M) == ["C11", "C99", "C100"]
    assert re.findall(r"`verify/02/(C\d+)`", section(text, "Triage")) == ["C11", "C99", "C100"]


def test_checklist_diagnostics_distinguish_incomplete_and_unchecked(tmp_path):
    rdir, vdir, _ = attempt(tmp_path, empty=True)
    wrj(rdir / "review/02/checklist.jsonl", [{"answer": "nothing"}] * 4 + [{"answer": "findings"}])
    wrj(vdir / "claims.jsonl", [{"verdict": outcome} for outcome in ("holds", "refuted", "incomplete")])
    text = pr_report.write_report(rdir, tmp_path / "report.md").read_text()
    checklist = section(text, "Checklist diagnostics")
    assert "Review answers: 5 (4 checklist claims)." in checklist
    assert "Verification records: 3 (1 holds; 1 refuted; 1 incomplete)." in checklist
    assert "Checklist claims without a verification record: 1." in checklist
    assert "**0 S1+S2 claims against the PR (introduced or incomplete)**" in text


def test_claim_report_reads_fake_driver_output(tmp_path, fake_rafiki, monkeypatch):
    fake = fake_rafiki
    source = driver.PANEL[0]
    originals = [driver.cand("with-source", "known source", raised_by=source),
                 dict(driver.cand("without-source", "anonymous occurrence", raised_by=""),
                      row_id="outside-id", fingerprint="supplied-fingerprint", fingerprints=["old-fingerprint"])]
    _, rdir, run, project = driver.setup_case(tmp_path, fake, originals, [driver.CLAIM],
                                             policy={"per_claim": 3}, verify_claims=True)
    dump(rdir / "packet/manifest.json", {"seats": {source: driver.OPENAI,
                                                   driver.CLAIM["raised_by"]: driver.OPENAI}})
    known = driver.group(1, "R000001")
    anonymous = dict(driver.group(2, "R000002"), file="src/bar.go", line=12,
                     mechanism="canonical merge mechanism", consequence="canonical merge consequence")

    def reply(key, _):
        if key == "merge":
            return {"claims": [known, anonymous]}
        if key.startswith("checklist"):
            return {"holds": True, "reasoning": "Checklist reasoning survived"}
        claim = key.split("-")[1].upper()
        return driver.vote(claim, verdict="not-real", severity="none")

    driver.respond(fake, monkeypatch, reply)
    vdir, _ = driver.shared(fake, rdir, run, project)
    [_, anonymous_row], raw = pr_claims.load_claim_rows(vdir)
    state = driver.read(vdir / "state.json")
    assert state["ballots"]["C01"]["sources"] == {source: ["openai"]}
    assert state["ballots"]["C02"]["sources"] == {"": ["unknown"]}
    assert (anonymous_row["file"], anonymous_row["line"]) == ("src/foo.go", 10)
    # The shared driver only publishes the attempt; represent lite finalizing it.
    dump(rdir / "state.json", {"status": "done"})
    text = pr_report.write_report(rdir, tmp_path / "report.md").read_text()
    appendix = section(text, "Appendix: raw rows")
    assert '"row_id": "outside-id"' in appendix
    assert '"fingerprint": "supplied-fingerprint"' in appendix and '"old-fingerprint"' in appendix
    known_details, anonymous_details = section(text, "Unproven").split("### C02:")
    assert "Distinct sources: lite-fork (same-family)" in known_details
    assert "family: openai; same-family" in known_details
    assert "family: unknown): no verdict &#40;missing vote&#41;" in known_details
    assert "unknown source provenance" not in known_details
    assert "unknown source provenance" in anonymous_details
    assert "Checklist reasoning survived" in section(text, "Checklist diagnostics")
    assert "Verification records: 1 (1 holds; 0 refuted; 0 incomplete)." in section(text, "Checklist diagnostics")
    assert "verifier-shortfall" in section(text, "Process")
    for detail in ("canonical merge mechanism", "canonical merge consequence", "Claim location: src/foo.go:10"):
        assert detail in anonymous_details
    recovered = [json.loads(block) for block in re.findall(r"^```json\n(.*?)\n```$", appendix, re.M | re.S)]
    assert recovered == list(raw.values())


def test_report_splits_real_quality_without_changing_older_runs(tmp_path, fake_rafiki, monkeypatch):
    originals = [driver.cand("defect", "actual defect"),
                 driver.cand("quality", "optional simplification", lens="simplify"),
                 driver.cand("refuted", "refuted simplification", lens="simplify")]
    _, rdir, run, project = driver.setup_case(tmp_path, fake_rafiki, originals)
    lenses_path = rdir / "packet/lenses.json"
    lenses = driver.read(lenses_path)
    lenses["lenses"].append({"name": "simplify", "category": "quality", "prompt": "Prefer simple code."})
    dump(lenses_path, lenses)

    def reply(key, _):
        if key == "merge":
            return {"claims": [dict(driver.group(i, f"R{i:06d}"), title=row["title"])
                               for i, row in enumerate(originals, 1)]}
        claim = key.split("-")[1].upper()
        return driver.vote(claim, verdict="not-real", severity="none") if claim == "C03" else driver.vote(claim)

    driver.respond(fake_rafiki, monkeypatch, reply)
    vdir, _ = driver.shared(fake_rafiki, rdir, run, project)
    dump(rdir / "state.json", {"status": "done"})
    merge = driver.read(vdir / "merge.json")
    verdicts, _ = pr_claims.load_claim_rows(vdir)
    assert [c["category"] for c in merge["claims"]] == ["defect", "quality", "quality"]
    assert [v["category"] for v in verdicts] == ["defect", "quality", "quality"]

    out = tmp_path / "report.md"
    text = pr_report.write_report(rdir, out).read_text()
    assert "**1 real S1+S2 claim** (1 introduced," in text
    assert "1 real; 0 contested; 0 unproven; 1 not-real." in text
    assert "actual defect" in section(text, "Real")
    assert "optional simplification" not in section(text, "Real")
    assert "optional simplification" in section(text, "Real quality")
    assert text.index("</details>") < text.index("## Real quality") < text.index("## Checklist diagnostics")
    triage = section(text, "Triage")
    assert "| `verify/01/C01` | real | S2 |" in triage
    assert "| `verify/01/C02`" not in triage
    assert "| `verify/01/C03` | not-real | none |" in triage
    assert "### R000002 (C02)" in section(text, "Appendix: raw rows")

    for row in merge["claims"] + verdicts:
        del row["category"]
    dump(vdir / "merge.json", merge)
    wrj(vdir / "verdicts.jsonl", verdicts)
    legacy = pr_report.write_report(rdir, out).read_text()
    assert "**2 real S1+S2 claims** (2 introduced," in legacy
    assert "2 real; 0 contested; 0 unproven; 1 not-real." in legacy
    assert "## Real quality" not in legacy
    assert "optional simplification" in section(legacy, "Real")
    assert "| `verify/01/C02` | real | S2 |" in section(legacy, "Triage")
