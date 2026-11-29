# review-swarm: which assistant text a stage parses as the answer
"""A seat may deliver its answer in the message that calls agent_result and then
close with prose. answer_with_json must find that earlier fenced message without
reading inherited history or tool output, and must not hide a malformed latest
attempt."""

import json
from types import SimpleNamespace

import pytest
from rafiki import ConnectError

from review_swarm.common import Fail, last_json_block
from review_swarm.rafiki_io import Rafiki, answer_with_json, final_answer

GOOD = 'Findings below.\n```json\n{"findings": []}\n```'
BAD = 'Findings below.\n```json\n{"findings": [\n```'


def prompt(text="review this"):
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def asst(text, tool=False):
    blocks = [{"type": "text", "text": text}]
    if tool:
        blocks.append({"type": "tool_use", "id": "t1", "name": "agent_result", "input": {}})
    return {"role": "assistant", "content": blocks}


def tool_result(text):
    return {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": text}]}


def conv(*turns):
    return {"turns": list(turns)}


def test_closing_prose_falls_back_to_the_fenced_message_that_called_agent_result():
    c = conv(prompt(), asst(GOOD, tool=True), tool_result("ok"), asst("Review delivered above."))
    assert answer_with_json(c) == GOOD
    assert last_json_block(answer_with_json(c)) == {"findings": []}


def test_a_fenced_last_message_wins_without_fallback():
    last = 'Final.\n```json\n{"findings": [1]}\n```'
    c = conv(prompt(), asst(GOOD, tool=True), tool_result("ok"), asst(last))
    assert answer_with_json(c) == last


def test_a_malformed_last_block_is_not_replaced_by_an_earlier_valid_one():
    c = conv(prompt(), asst(GOOD, tool=True), tool_result("ok"), asst(BAD))
    assert answer_with_json(c) == BAD
    with pytest.raises(json.JSONDecodeError):
        last_json_block(answer_with_json(c))


def test_a_malformed_earlier_attempt_surfaces_when_the_close_is_prose():
    c = conv(prompt(), asst(BAD, tool=True), tool_result("ok"), asst("Done."))
    with pytest.raises(json.JSONDecodeError):
        last_json_block(answer_with_json(c))


def test_the_latest_fenced_message_wins_over_an_older_one():
    newer = 'Redo.\n```json\n{"findings": [2]}\n```'
    c = conv(prompt(), asst(GOOD), asst(newer, tool=True), tool_result("ok"), asst("Done."))
    assert answer_with_json(c) == newer


def test_history_before_the_latest_prompt_is_not_read():
    inherited = conv(prompt("parent task"), asst(GOOD), prompt("fork task"), asst("No json here."))
    assert answer_with_json(inherited) == "No json here."
    with pytest.raises(ValueError):
        last_json_block(answer_with_json(inherited))


def test_json_in_tool_results_or_user_turns_is_ignored():
    c = conv(prompt(GOOD), asst("working", tool=True), tool_result(GOOD), asst("Done."))
    assert answer_with_json(c) == "Done."


def test_json_in_a_tool_use_input_is_ignored():
    turn = {"role": "assistant", "content": [
        {"type": "text", "text": "calling"},
        {"type": "tool_use", "id": "t1", "name": "x", "input": {"s": GOOD}}]}
    assert answer_with_json(conv(prompt(), turn, tool_result("ok"), asst("Done."))) == "Done."


def test_an_unsettled_conversation_stays_none():
    assert answer_with_json(conv(prompt(), asst(GOOD, tool=True))) is None
    assert answer_with_json(None) is None
    assert answer_with_json(conv()) is None
    assert final_answer(conv(prompt(), asst(GOOD, tool=True))) is None


def test_spawn_seat_can_return_child_before_session_lookup():
    calls = []

    def spawn(**params):
        calls.append("spawn")
        return "child"

    def get(cid):
        calls.append(cid)
        raise ConnectError("unavailable", "lookup failed")

    rk = Rafiki(SimpleNamespace(spawn=spawn, get=get, get_preset=lambda _: {
        "version": 1, "spec": {"kind": "fundi"}}))
    args = dict(preset="fixture", cwd=".", packet_files=[], instruction="Review", labels={})
    assert rk.spawn_seat("fixture", **args, lookup_session=False) == ("child", None, "prefill")
    assert calls == ["spawn"]
    with pytest.raises(Fail, match="look up spawned child child"):
        rk.spawn_seat("fixture", **args)
    assert calls == ["spawn", "spawn", "child"]


def test_spawn_fork_can_return_child_before_session_lookup():
    spawns = []
    lookups = []

    def spawn(**params):
        spawns.append(params)
        return "child"

    def get(cid):
        lookups.append(cid)
        return SimpleNamespace(session_id="fork-session")

    rk = Rafiki(SimpleNamespace(spawn=spawn, get=get, get_preset=lambda _: {"kind": "fundi"}))
    args = dict(preset="fixture", source="parent-child", cwd=".", prompt="Review", labels={})
    assert rk.spawn_fork("fixture", **args, lookup_session=False) == ("child", None)
    assert lookups == []
    assert rk.spawn_fork("fixture", **args) == ("child", "fork-session")
    assert lookups == ["child"]
    assert all(s["fork_from"] == {"child_id": "parent-child"} for s in spawns)


@pytest.mark.parametrize("kind,model,override", [
    ("fundi", "anthropic/claude-opus-5-5", None),
    (None, "anthropic/claude-opus-5-5[prefer=vendor]", None),
    ("fundi", "openrouter/anthropic/claude-opus-5-5", None),
    (None, "openrouter/~anthropic/claude-sonnet-latest[sort=price]", None),
    ("fundi", "gptapi/test", "openrouter/~anthropic/claude-sonnet-latest"),
    ("fundi", "gptapi/test", "anthropic/claude-opus-5-5"),
    ("fundi", "gptapi/test", "claude-opus-5-5"),
    ("claude", "anthropic/claude-opus-5-5", "gptapi/test"),
])
def test_spawn_seat_refuses_explicit_mismatches_without_a_spawn(kind, model, override):
    rk = Rafiki(SimpleNamespace(get_preset=lambda _: {"kind": kind, "model": model}))
    with pytest.raises(Fail, match="claude-kind seat"):
        rk.spawn_seat("fixture", preset="fixture", cwd=".", packet_files=[], instruction="Review",
                      labels={}, model=override)


@pytest.mark.parametrize("model", [None, "legacy-alias", "openrouter/~deepseek/deepseek-flash-latest",
                                   "openrouter/z-ai/glm-5.3-flash[exclude=anthropic]"])
def test_spawn_seat_preserves_legacy_fundi_dispatch(model):
    spawns = []

    def spawn(**params):
        spawns.append(params)
        return "child"

    rk = Rafiki(SimpleNamespace(spawn=spawn, get_preset=lambda _: {"model": model}))
    assert rk.spawn_seat("fixture", preset="fixture", cwd=".", packet_files=[], instruction="Review",
                         labels={}, lookup_session=False) == ("child", None, "prefill")
    assert [params["kind"] for params in spawns] == ["fundi"]


def test_fundi_only_spawn_paths_refuse_anthropic_and_claude_seats():
    rk = Rafiki(SimpleNamespace(get_preset=lambda _: {"kind": "claude", "model": "claude-opus-5-5"}))
    with pytest.raises(Fail, match="Anthropic model requires a claude-kind seat"):
        rk.spawn("fixture", cwd=".", prefill_lines=[], labels={}, model="anthropic/claude-opus-5-5")
    with pytest.raises(Fail, match="pre-fill spawn requires a fundi seat"):
        rk.spawn("fixture", cwd=".", prefill_lines=[], labels={}, preset="fixture")
    with pytest.raises(Fail, match="fork requires a fundi seat"):
        rk.spawn_fork("fixture", preset="fixture", source="parent-child", cwd=".", prompt="Review", labels={})
