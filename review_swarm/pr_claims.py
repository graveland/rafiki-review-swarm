"""Claim identity, verifier selection, and the versioned claim disk contract."""

from collections import Counter
from copy import deepcopy
from itertools import chain
import json
from pathlib import Path
import re


SEVERITIES = ("S1", "S2", "S3", "none")
PR_VERDICTS = ("introduced", "incomplete")  # Historical PR attribution buckets.
ATTRIBUTIONS = (*PR_VERDICTS, "pre-existing", "unknown")
LEGACY_VOTE_VERDICTS = (*ATTRIBUTIONS[:-1], "not-real", "unproven")
VOTE_VERDICTS = ("real", "not-real", "unproven")
LEGACY_FORMAT = "claim-v1"
FORMAT = "claim-v2"
FORMATS = (LEGACY_FORMAT, FORMAT)
_CLAIM_ID = re.compile(r"C[0-9]+")
_ROW_ID = re.compile(r"R[0-9]{6,}")
_TEXT_FIELDS = ("title", "mechanism", "consequence")
_CANONICAL_FIELDS = (*_TEXT_FIELDS, "file", "line", "members", "representative")
_KNOWN_FAMILIES = {"openai", "anthropic"}


def _positive_int(value):
    return type(value) is int and value > 0


def _line(value):
    return type(value) is int and value >= 0


def _present(value):
    return isinstance(value, str) and bool(value.strip())


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def verify_config(prd, tier, mode):
    """Resolve tier defaults and independently validate verification overrides."""
    if mode in ("design", "delta"):
        return None
    sections = [("verify", prd)]
    tier_section = prd.get(tier)
    if isinstance(tier_section, dict):
        sections.append((f"{tier}.verify", tier_section))
    cfg = {"per_claim": 1 if tier == "lite" else 2,
           "escalate": ["S1"] if tier == "lite" else [], "escalate_to": 2,
           "compare_base": True, "cross_family": True}
    enabled = tier == "lite" and mode == "pr" and isinstance(tier_section, dict)
    defaults = {**cfg, "escalate": cfg["escalate"].copy()}
    for label, section in sections:
        if "verify" not in section:
            continue
        block = section["verify"]
        if block is False:
            enabled = False
            cfg = {**defaults, "escalate": defaults["escalate"].copy()}
            continue
        if not isinstance(block, dict):
            raise ValueError(f"{label} must be an object or false")
        enabled = True
        for key, value in block.items():
            path = f"{label}.{key}"
            if key not in cfg:
                raise ValueError(f"{path}: unknown key")
            if key in ("per_claim", "escalate_to") and not _positive_int(value):
                raise ValueError(f"{path} must be a positive integer")
            if key in ("compare_base", "cross_family") and type(value) is not bool:
                raise ValueError(f"{path} must be a boolean")
            if key == "escalate":
                if (not isinstance(value, list) or any(s not in SEVERITIES[:3] for s in value)
                        or len(value) != len(set(value))):
                    raise ValueError(f"{path} must be a list of distinct S1, S2, or S3 values")
                value = value.copy()
            cfg[key] = value
    return cfg if enabled else None


def snapshot_rows(candidates, refutations):
    """Copy each raw occurrence, including rows with identical legacy IDs."""
    return [{"row_id": f"R{i:06d}", "candidate": deepcopy(row)}
            for i, row in enumerate(chain(candidates, refutations), 1)]


def file_buckets(rows, *, payload=lambda row: row):
    """Order raw rows by normalized file key, legacy ID, then occurrence ID."""
    buckets = {}
    for row in rows:
        buckets.setdefault(str(payload(row).get("file") or ""), []).append(row)
    return [{"file": file, "rows": sorted(buckets[file],
                                         key=lambda r: (str(payload(r).get("id") or ""), r["row_id"]))}
            for file in sorted(buckets)]


def _claim_problem(claim, known):
    if not isinstance(claim, dict):
        return "claim must be an object"
    issues = []
    if not _matches(_CLAIM_ID, claim.get("id")):
        issues.append("invalid claim id")
    for field in _TEXT_FIELDS:
        if not _present(claim.get(field)):
            issues.append(f"{field} must be a nonempty string")
    if not isinstance(claim.get("file"), str):
        issues.append("file must be a string")
    if not _line(claim.get("line")):
        issues.append("line must be a nonnegative integer")
    members = claim.get("members")
    if not isinstance(members, list) or not members or not all(isinstance(m, str) for m in members):
        issues.append("members must be a nonempty list of row IDs")
    else:
        unknown = sorted(set(members) - known)
        if unknown:
            issues.append(f"unknown member IDs {unknown!r}")
        if claim.get("representative") not in members:
            issues.append("representative must be a member")
    return "; ".join(issues)


def _singleton(row):
    raw = row["candidate"]
    file = raw.get("file")
    line = raw.get("line")
    texts = (str(raw[src]) if raw.get(src) is not None else "" for src in ("title", "claim", "evidence"))
    fields = {dst: text if text.strip() else "Not supplied" for dst, text in zip(_TEXT_FIELDS, texts)}
    return {**fields, "file": file if isinstance(file, str) else "", "line": line if _line(line) else 0,
            "members": [row["row_id"]], "representative": row["row_id"], "fallback": True}


def claim_category(members, lenses):
    """Only claims raised entirely by known quality lenses are quality claims."""
    return "quality" if all(
        lenses.get(str(row.get("lens") or row.get("concern") or ""), {}).get("category") == "quality"
        for row in members
    ) else "defect"


def merge_claims(rows, doc, *, lenses=None):
    """Keep only sound membership groups and account for every remaining row."""
    by_id = {r["row_id"]: r for bucket in file_buckets(rows, payload=lambda row: row["candidate"])
             for r in bucket["rows"]}
    order = {row_id: i for i, row_id in enumerate(by_id)}
    known = set(by_id)
    notes = []
    proposed = doc.get("claims") if isinstance(doc, dict) else None
    if not isinstance(proposed, list):
        notes.append(f"merge response must contain a claims list; affected rows {list(by_id)!r}")
        proposed = []

    # Count occurrences even in groups that fail validation, so their duplicate
    # memberships cannot make another group appear unambiguous.
    def member_ids(group):
        members = group.get("members") if isinstance(group, dict) else None
        return [m for m in members if isinstance(m, str)] if isinstance(members, list) else []

    counts = Counter(m for group in proposed for m in member_ids(group))
    claim_ids = Counter(g["id"] for g in proposed
                        if isinstance(g, dict) and _matches(_CLAIM_ID, g.get("id")))
    claims = []
    retained = set()
    mentioned = set()
    for i, group in enumerate(proposed):
        members = member_ids(group)
        mentioned.update(members)
        claim_id = group.get("id") if isinstance(group, dict) else None
        problems = [_claim_problem(group, known)]
        if _matches(_CLAIM_ID, claim_id) and claim_ids[claim_id] > 1:
            problems.append("duplicate claim id")
        duplicates = sorted({m for m in members if counts[m] > 1})
        if duplicates:
            problems.append(f"duplicate membership {duplicates!r}")
        if reason := "; ".join(filter(None, problems)):
            notes.append(f"claims[{i}] ({claim_id!r}), affected rows {members!r}: {reason}")
            continue
        claims.append({**{k: group[k] for k in _CANONICAL_FIELDS if k != "members"},
                       "members": sorted(members, key=order.__getitem__), "fallback": False})
        retained.update(members)

    for row_id, row in by_id.items():
        if row_id not in retained:
            reason = "no valid group" if row_id in mentioned else "missing from merge claims"
            notes.append(f"{row_id}: {reason}; kept as singleton")
            claims.append(_singleton(row))
    claims.sort(key=lambda c: order[c["members"][0]])
    for i, claim in enumerate(claims, 1):
        claim.update(id=f"C{i:02d}", category=claim_category(
            (by_id[m]["candidate"] for m in claim["members"]), lenses or {}))
    return claims, notes


def claim_sources(members, delivery_of):
    """Collapse fork deliveries for display without changing the raising seats."""
    sources = set()
    for member in members:
        seats = member.get("raised_by") or []
        if isinstance(seats, str):
            seats = [seats]
        sources.update("lite-fork" if delivery_of.get(seat) == "fork" else seat
                       for seat in seats if _present(seat))
    return sorted(sources)


def model_family(kind, model):
    """Classify known routes without inferring independence from a seat name."""
    route = model.split("[", 1)[0] if isinstance(model, str) else ""
    if kind == "claude" or route.startswith("anthropic/"):
        return "anthropic"
    if route.startswith(("gpt/", "gptapi/")):
        return "openai"
    return "unknown"


def choose_verifier(seats, raisers, used, *, cross_family, opposite_of=None, peer_families=None,
                    prefer_family=None):
    """For baseline votes, prioritize source separation over peer diversity.

    Only added escalation slots supply opposite_of, which outranks both and
    applies even when cross_family is off. Failed dispatches reserve their
    seats but need not count as peers.
    """
    raising_families = _KNOWN_FAMILIES.intersection(raisers.values())
    if peer_families is None:
        peer_families = {family for seat, family in seats if seat in used}
    peer_families = _KNOWN_FAMILIES.intersection(peer_families)

    def rank(candidate):
        _, family = candidate
        known = family in _KNOWN_FAMILIES
        opposite = (opposite_of in _KNOWN_FAMILIES and known and family != opposite_of)
        outside = cross_family and known and family not in raising_families
        diverse = cross_family and bool(peer_families) and known and family not in peer_families
        claude = cross_family and raising_families == _KNOWN_FAMILIES and family == "anthropic"
        return not opposite, not outside, not diverse, not claude, family != prefer_family

    return min((s for s in seats if s[0] not in raisers and s[0] not in used), key=rank, default=None)


def _validate_v1_vote(claim_id, raw, *, compare_base):
    """Check shape and evidence presence, not the accuracy of a quotation."""
    if not isinstance(raw, dict):
        raise ValueError("vote must be an object")
    if raw.get("claim") != claim_id:
        raise ValueError(f"claim must match {claim_id!r}")
    verdict, severity = raw.get("verdict"), raw.get("severity")
    if verdict not in LEGACY_VOTE_VERDICTS:
        raise ValueError("invalid verdict")
    if severity not in SEVERITIES:
        raise ValueError("invalid severity")
    for key in ("trigger", "base", "refutation"):
        if not isinstance(raw.get(key), str):
            raise ValueError(f"{key} must be a string")
    checked = raw.get("checked")
    if not isinstance(checked, list) or not all(isinstance(item, str) for item in checked):
        raise ValueError("checked must be a list of strings")
    if "added_guard" in raw and not isinstance(raw["added_guard"], str):
        raise ValueError("added_guard must be a string")
    if verdict in (*PR_VERDICTS, "pre-existing"):
        if not compare_base:
            raise ValueError("compare_base is required for a positive verdict")
        for key in ("trigger", "base"):
            if not _present(raw[key]):
                raise ValueError(f"{key} evidence must be nonempty for a positive verdict")
        if not any(_present(item) for item in checked):
            raise ValueError("checked must contain evidence for a positive verdict")
        if verdict in PR_VERDICTS and severity == "none":
            raise ValueError(f"{verdict} requires severity S1, S2, or S3")
        if verdict == "incomplete" and not _present(raw.get("added_guard")):
            raise ValueError("incomplete requires added_guard evidence: quoted head code and its missed case")
        if verdict == "pre-existing" and severity == "S1":
            raise ValueError("pre-existing cannot have severity S1")
    if verdict == "not-real" and not _present(raw["refutation"]):
        raise ValueError("not-real requires a nonempty refutation")
    return raw


def validate_vote(claim_id, raw, *, compare_base, format=FORMAT):
    """Validate a vote's evidence shape. The runtime also checks cited head text."""
    if format == LEGACY_FORMAT:
        return _validate_v1_vote(claim_id, raw, compare_base=compare_base)
    if format != FORMAT:
        raise ValueError(f"unknown vote format {format!r}")
    if not isinstance(raw, dict) or raw.get("claim") != claim_id:
        raise ValueError(f"claim must match {claim_id!r}")
    verdict, severity, attribution = (raw.get(k) for k in ("verdict", "severity", "attribution"))
    if verdict not in VOTE_VERDICTS or severity not in SEVERITIES or attribution not in ATTRIBUTIONS:
        raise ValueError("invalid verdict, severity, or attribution")
    for key in ("trigger", "base", "refutation", "added_guard"):
        if not isinstance(raw.get(key), str):
            raise ValueError(f"{key} must be a string")
    checked = raw.get("checked")
    if not isinstance(checked, list) or not all(_present(item) for item in checked):
        raise ValueError("checked must be a list of nonempty strings")
    conditions = raw.get("preconditions")
    if not isinstance(conditions, list):
        raise ValueError("preconditions must be a list")
    for i, condition in enumerate(conditions):
        if (not isinstance(condition, dict)
                or condition.get("source") not in ("production-code", "documented-action")
                or not _positive_int(condition.get("line"))
                or not all(_present(condition.get(k)) for k in ("condition", "file", "quote", "explanation"))):
            raise ValueError(f"preconditions[{i}] requires a condition, production source, file, line, quote, and explanation")
    if not compare_base and raw["base"].strip():
        raise ValueError("base evidence is not permitted when comparison is disabled")
    if attribution != "incomplete" and raw["added_guard"].strip():
        raise ValueError("added_guard is only permitted for incomplete attribution")
    if verdict == "real":
        if not (_present(raw["trigger"]) and checked and conditions and severity != "none"):
            raise ValueError("real requires head trigger, checked evidence, production preconditions, and severity")
        if raw["refutation"].strip():
            raise ValueError("real cannot have refutation evidence")
        if attribution != "unknown" and not (compare_base and _present(raw["base"])):
            raise ValueError("specified attribution requires base comparison evidence")
        if attribution == "incomplete" and not _present(raw["added_guard"]):
            raise ValueError("incomplete attribution requires added_guard evidence")
    elif (attribution != "unknown" or severity != "none" or not _present(raw["refutation"])
          or (verdict == "not-real" and not checked)):
        raise ValueError("non-real verdicts require unknown attribution, no severity, and refutation; not-real requires checked evidence")
    return raw


def aggregate_attribution(votes):
    values = {v.get("attribution", "unknown") for v in votes if v and v.get("verdict") == "real"}
    return next(iter(values)) if len(values) == 1 else "unknown"


def reachability_verdict(verdict):
    return "real" if verdict in ATTRIBUTIONS[:-1] else verdict


def required_votes(cfg, first):
    """Escalate only for a valid qualifying vote in the first baseline slot."""
    baseline = cfg["per_claim"]
    if first and first["verdict"] == "real" and first["severity"] in cfg["escalate"]:
        return max(baseline, cfg["escalate_to"])
    return baseline


def aggregate_votes(votes, required):
    """Aggregate validated votes; a missing slot contributes no verdict."""
    valid = [vote for vote in votes if vote is not None]
    verdicts = {vote["verdict"] for vote in valid}
    if len(verdicts) > 1:
        return "contested", "none"
    if not valid or len(valid) < required:
        return "unproven", "none"
    verdict = verdicts.pop()
    if verdict in ("not-real", "unproven"):
        return verdict, "none"
    return verdict, max((v["severity"] for v in valid), key=SEVERITIES.index)


def _decode(text, path, line=None):
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}:{line or exc.lineno}: {exc.msg}") from exc


def _read(path):
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _require(test, where, reason):
    if not test:
        raise ValueError(f"{where}: {reason}")


def _versioned_object(doc, where, expected=FORMATS):
    _require(isinstance(doc, dict) and doc.get("format") in expected, where,
             f"expected an object with format in {expected!r}")


def _claim_order(claim):
    digits = claim["id"][1:].lstrip("0")
    return len(digits), digits


def load_claim_rows(vdir, *, reachability=False):
    """Read native claim rows, or explicitly project v1 to historical reachability."""
    vdir = Path(vdir)
    state_path = vdir / "state.json"
    state = _decode(_read(state_path), state_path)
    _versioned_object(state, state_path)
    fmt = state["format"]
    merge_path = vdir / "merge.json"
    merge = _decode(_read(merge_path), merge_path)
    _versioned_object(merge, merge_path, (fmt,))
    for key in ("rows", "claims", "notes"):
        _require(isinstance(merge.get(key), list), merge_path, f"{key} must be a list")

    raw_by_row_id = {}
    for i, row in enumerate(merge["rows"]):
        where = f"{merge_path} rows[{i}]"
        _require(isinstance(row, dict), where, "row must be an object")
        row_id = row.get("row_id")
        _require(_matches(_ROW_ID, row_id), where, "invalid row_id")
        # Older claim-v1 attempts stored the payload and occurrence ID flat.
        raw = row if "id" in row else row.get("candidate")
        _require(isinstance(raw, dict) and isinstance(raw.get("id"), str), where, "legacy id must be a string")
        _require(row_id not in raw_by_row_id, where, f"duplicate row_id {row_id!r}")
        raw_by_row_id[row_id] = raw

    claims = {}
    known = set(raw_by_row_id)
    seen_members = set()
    for i, claim in enumerate(merge["claims"]):
        where = f"{merge_path} claims[{i}]"
        problem = _claim_problem(claim, known)
        _require(not problem, where, problem)
        _require(type(claim.get("fallback")) is bool, where, "fallback must be a boolean")
        claim_id = claim["id"]
        _require(claim_id not in claims, where, f"duplicate claim id {claim_id!r}")
        claims[claim_id] = claim
        for row_id in claim["members"]:
            _require(row_id not in seen_members, where, f"duplicate membership for {row_id!r}")
            seen_members.add(row_id)
    _require(seen_members == known, merge_path, f"rows missing from claims: {sorted(known - seen_members)!r}")

    verdict_path = vdir / "verdicts.jsonl"
    verdicts = {}
    lines = _read(verdict_path).split("\n")
    if lines[-1] == "":
        lines.pop()
    for i, text in enumerate(lines, 1):
        where = f"{verdict_path}:{i}"
        verdict = _decode(text, verdict_path, i)
        _versioned_object(verdict, where, (fmt,))
        claim_id = verdict.get("id")
        _require(isinstance(claim_id, str) and claim_id in claims, where, f"unknown claim id {claim_id!r}")
        _require(claim_id not in verdicts, where, f"duplicate verdict for {claim_id!r}")
        canonical = claims[claim_id]
        for key in _CANONICAL_FIELDS:
            value = verdict.get(key)
            _require(type(value) is type(canonical[key]) and value == canonical[key], where,
                     f"{claim_id} {key} does not match merge.json")
        if "category" in canonical or "category" in verdict:
            _require(canonical.get("category") in ("defect", "quality")
                     and verdict.get("category") == canonical["category"], where,
                     f"{claim_id} invalid category or category does not match merge.json")
        fallback = canonical["fallback"]
        if "fallback" in verdict:
            _require(verdict["fallback"] is fallback, where, f"{claim_id} fallback does not match merge.json")
        allowed = VOTE_VERDICTS if fmt == FORMAT else LEGACY_VOTE_VERDICTS
        _require(verdict.get("verdict") in (*allowed, "contested"), where, "invalid verdict")
        if fmt == FORMAT:
            _require(verdict.get("attribution") in ATTRIBUTIONS, where, "invalid attribution")
        for key in ("severity", "raised_severity"):
            _require(verdict.get(key) in SEVERITIES, where, f"invalid {key}")
        _require(isinstance(verdict.get("votes"), list), where, "votes must be a list")
        if fmt == FORMAT:
            compare_base = (state.get("config") or {}).get("compare_base", True)
            valid = []
            for slot in verdict["votes"]:
                _require(isinstance(slot, dict), where, "vote slot must be an object")
                if slot.get("verdict") is None:
                    _require(_present(slot.get("error")), where, "missing vote needs an error")
                    continue
                try:
                    valid.append(validate_vote(claim_id, slot, compare_base=compare_base))
                except ValueError as exc:
                    raise ValueError(f"{where}: {claim_id} invalid stored vote: {exc}") from exc
            verdict_result, severity = aggregate_votes(valid, len(verdict["votes"]))
            attribution = aggregate_attribution(valid) if verdict_result == "real" else "unknown"
            _require((verdict["verdict"], verdict["severity"], verdict["attribution"])
                     == (verdict_result, severity, attribution), where, "aggregate does not match votes")
        for key in ("sources", "raised_by"):
            values = verdict.get(key)
            _require(isinstance(values, list) and all(isinstance(v, str) for v in values),
                     where, f"{key} must be a list of strings")
        for key in ("same_family", "family_fallback"):
            _require(type(verdict.get(key)) is bool, where, f"{key} must be a boolean")
        verdicts[claim_id] = dict(verdict, fallback=fallback)
    _require(verdicts.keys() == claims.keys(), verdict_path,
             f"missing verdicts for {sorted(claims.keys() - verdicts.keys())!r}")
    rows = sorted(verdicts.values(), key=_claim_order)
    if reachability and fmt == LEGACY_FORMAT:
        rows = [_project_v1_row(row, state.get("config") or {}) for row in rows]
    return rows, raw_by_row_id


def _project_v1_row(row, config):
    """Translate old labels, retaining unverified historical evidence and slot errors."""
    old = row["verdict"]
    projected = dict(row, verdict=reachability_verdict(old),
                     attribution=old if old in ATTRIBUTIONS[:-1] else "unknown", historical_verdict=old)
    by_slot = {}
    for item in row["votes"]:
        if isinstance(item, dict) and _positive_int(item.get("slot")):
            by_slot.setdefault(item["slot"], []).append(item)
    valid, errors = {}, {}
    for number, entries in by_slot.items():
        if len(entries) != 1:
            errors[number] = "duplicate historical slot"
            continue
        if "error" in entries[0]:
            errors[number] = entries[0]["error"]
            continue
        try:
            vote = validate_vote(row["id"], entries[0], compare_base=config.get("compare_base", True),
                                 format=LEGACY_FORMAT)
        except ValueError as exc:
            errors[number] = f"invalid historical vote: {exc}"
            continue
        valid[number] = vote
    baseline = config.get("per_claim", 1)
    baseline = baseline if _positive_int(baseline) else 1
    first = valid.get(1)
    required = baseline
    if (first and first["verdict"] in PR_VERDICTS and first["severity"] in config.get("escalate", [])):
        extra = config.get("escalate_to", baseline)
        required = max(baseline, extra) if _positive_int(extra) else baseline
    votes = []
    for number in range(1, required + 1):
        if number not in valid:
            votes.append({"slot": number, "verdict": None, "error": errors.get(number, "missing historical vote")})
            continue
        vote = valid[number].copy()
        label = vote["verdict"]
        vote.update(verdict=reachability_verdict(label),
                    attribution=label if label in ATTRIBUTIONS[:-1] else "unknown", historical_verdict=label)
        votes.append(vote)
    complete = all(v.get("verdict") is not None for v in votes)
    projected["verdict"], projected["severity"] = (aggregate_votes(votes, required) if complete
                                                    else ("unproven", "none"))
    projected["attribution"] = (aggregate_attribution(votes) if projected["verdict"] == "real" else "unknown")
    projected["votes"] = votes
    return projected
