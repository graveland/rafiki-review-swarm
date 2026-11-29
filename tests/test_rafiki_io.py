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
from review_swarm.stages import RATE_LIMIT_RESUME_LABEL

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


@pytest.mark.parametrize("code,status,parked,confirmed", [
    ("not_found", None, False, True),
    ("failed_precondition", "exited", False, True),
    ("failed_precondition", "exited", True, False),
    ("failed_precondition", "running", False, False),
    ("failed_precondition", None, False, False),
    ("unavailable", None, False, False),
])
def test_strict_stop_requires_terminal_evidence(code, status, parked, confirmed):
    kill_error = ConnectError(code, "stop refused")
    lookups = []

    def stop(cid):
        raise kill_error

    def get(cid):
        lookups.append(cid)
        if status is None:
            raise ConnectError("unavailable", "status unavailable")
        return SimpleNamespace(child_id=cid, session_id=None, status=status, model=None, cost_usd=0,
                               labels={RATE_LIMIT_RESUME_LABEL: "later"} if parked else {})

    rk = Rafiki(SimpleNamespace(stop=stop, get=get))
    if confirmed:
        rk.stop_strict("child")
    else:
        with pytest.raises(Fail, match="stop child") as error:
            rk.stop_strict("child")
        assert error.value.__cause__ is kill_error
    assert lookups == (["child"] if code == "failed_precondition" else [])
