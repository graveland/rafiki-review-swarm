# review-swarm: checked-in seats pass the daemon's per-kind preset rule
"""The daemon refuses a claude- or script-kind preset that sets any field the
kind's engine cannot honour (rafiki pkg/presets Validate), even an empty list.
The stage tests run on fakes that accept anything, so this is the only check
that a seat file will survive `presets sync`."""

import json
import re

import pytest

from review_swarm.common import PRESETS, PROMPTS, last_json_block, render_prompt
from review_swarm.pr_claims import validate_vote
from review_swarm.presets import checkout_seats, resolved_preset

# Mirrors rafiki pkg/presets Validate. Present-but-empty counts as set there.
CLAUDE_FORBIDDEN = ("thinking", "tools", "skills", "mcp_servers", "context_files", "system_prompt")
SCRIPT_FORBIDDEN = CLAUDE_FORBIDDEN + ("model", "provider")


@pytest.mark.parametrize("name,spec", sorted(checkout_seats().items()))
def test_seat_sets_no_field_its_kind_refuses(name, spec):
    kind = spec.get("kind", "fundi")
    forbidden = {"claude": CLAUDE_FORBIDDEN, "script": SCRIPT_FORBIDDEN}.get(kind, ())
    set_fields = [f for f in forbidden if f in spec and spec[f] not in (None, "")]
    assert not set_fields, f"{name} ({kind}) sets {set_fields}"
    if (spec.get("model") or "").startswith("anthropic/"):
        assert kind == "claude"


@pytest.mark.parametrize("filename,name,kind,model,prompt", [
    ("review-merge.json", "review-merge:merge", "fundi", "gptapi/gpt-terra-latest", "seat-claim-merge.md"),
    ("review-lite-verify-gpt.json", "review-lite:verify-gpt", "fundi", "gptapi/gpt-sol-latest",
     "seat-claim-verifier.md"),
    ("review-lite-verify-claude.json", "review-lite:verify-claude", "claude", "anthropic/claude-opus-5-5",
     "seat-claim-verifier.md"),
])
def test_claim_seat_policy_and_prompt(filename, name, kind, model, prompt):
    spec, missing = resolved_preset(PRESETS / filename)
    assert missing == []
    assert spec == checkout_seats()[name]
    assert spec["name"] == name
    assert spec["kind"] == kind
    assert spec["model"] == model
    assert spec.get("provider") in (None, model.split("/", 1)[0])
    if kind == "fundi":
        assert spec["tools"] == ["read", "glob", "grep", "ls"]
        assert spec["mcp_servers"] == ["codescan"]
        assert spec["skills"] == []
        assert spec["context_files"] is False
    else:
        assert not set(CLAUDE_FORBIDDEN) & spec.keys()
    assert spec["max_cost"] == 30
    assert spec["max_depth"] == spec["max_children"] == 0
    assert spec["append_system_prompt"] == "\n\n".join(
        (PROMPTS / name).read_text().strip() for name in ("seat-common.md", prompt)
    )


@pytest.mark.parametrize("prompt,fields,keys", [
    ("task-pr-claim-merge.md", {"buckets": '[{"file": "example.py", "rows": []}]'}, {"claims"}),
    ("task-pr-claim-verifier.md", {
        "claim": '{"id": "C99"}',
        "base_rules": "Comparison enabled.",
        "severity_rubric": "Severity rules go here.",
        "quality_rules": "Quality rules go here.",
    }, {"claim", "verdict", "severity", "trigger", "base", "added_guard", "refutation", "checked", "attribution", "preconditions"}),
])
def test_claim_task_renders_exact_template_variables(prompt, fields, keys):
    template = (PROMPTS / prompt).read_text()
    variables = r"\{([a-z_]+)\}"
    assert set(re.findall(variables, template)) == fields.keys()
    rendered = render_prompt(prompt, **fields)
    assert not re.search(variables, rendered)
    assert all(value in rendered for value in fields.values())
    assert rendered.count("```json\n") == 1
    example = last_json_block(rendered)
    assert example.keys() == keys
    if prompt == "task-pr-claim-verifier.md":
        claim_id = json.loads(fields["claim"])["id"]
        assert example["claim"] not in {"C01", claim_id}
        assert example["verdict"] == "unproven"
        assert example["severity"] == "none"
        assert example["trigger"] == example["base"] == ""
        assert example["checked"] == []
        assert example["refutation"].strip()
        with pytest.raises(ValueError, match="claim must match"):
            validate_vote(claim_id, example, compare_base=True)
        same_id_example = {**example, "claim": claim_id}
        assert validate_vote(claim_id, same_id_example, compare_base=True) == same_id_example
