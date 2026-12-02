# review-swarm: a child with no captured transcript yet is not an error
"""The daemon answers not_found for a child whose first model request has not
been captured. A claude child reports idle in that window, so settled() must
keep waiting on it; once the child has exited or run out of time there is
nothing more to wait for, and it settles without a transcript."""

import time

import pytest
from rafiki import ConnectError

from review_swarm.stages import RATE_LIMIT_RESUME_LABEL, clock_expired, settled, wait_settled


class _NoTranscript:
    def __init__(self, status, code="not_found", labels=None):
        self.status, self.code, self.labels = status, code, labels or {}

    def child_info(self, cid):
        return {"child_id": cid, "status": self.status, "labels": dict(self.labels)}

    def export(self, cid):
        raise ConnectError(self.code, f"child {cid} has no captured conversation yet; retry")


def test_idle_child_without_a_transcript_is_not_settled():
    assert settled(_NoTranscript("idle"), "c_1") is None


@pytest.mark.parametrize("status,age", [("exited", 0), ("failed", 0), ("idle", 120)])
def test_finished_child_without_a_transcript_settles_empty(status, age):
    clock = {"spawned_at": time.time() - age}
    info, conv = settled(_NoTranscript(status), "c_1", clock, 60)
    assert info["status"] == status and conv is None


def test_other_export_errors_still_raise():
    with pytest.raises(ConnectError):
        settled(_NoTranscript("exited", code="unavailable"), "c_1")


# A claude child whose turn died of a 429 sits idle (or exits) with no final
# answer while the daemon holds a scheduled resume for the window's reset,
# marked by the row label. Settling or timing it out there stops it, which
# cancels the resume: the swarm lost 20 of 26 cells that way in one run.
PARKED = {RATE_LIMIT_RESUME_LABEL: "2026-11-14T06:50:30Z"}


@pytest.mark.parametrize("status", ["idle", "exited"])
def test_parked_child_never_settles_even_past_its_timeout(status):
    clock = {"spawned_at": time.time() - 3600}
    assert settled(_NoTranscript(status, labels=PARKED), "c_1", clock, 60) is None
    assert clock["parked"] and time.time() - clock["parked_at"] < 5


def test_a_resumed_child_gets_a_full_timeout_again():
    clock = {"spawned_at": time.time() - 3600}
    settled(_NoTranscript("idle", labels=PARKED), "c_1", clock, 60)
    # The resume fired: the label is gone and the child is working again. An
    # hour since spawn, but seconds since it was last parked.
    assert not clock_expired(clock, 60)
    assert settled(_NoTranscript("streaming"), "c_1", clock, 60) is None
    assert clock["parked"] is False


class _ParksThenAnswers:
    """Parked for the first six polls, then exited with no transcript."""

    def __init__(self):
        self.polls = 0

    def child_info(self, cid):
        self.polls += 1
        labels = PARKED if self.polls <= 6 else {}
        return {"child_id": cid, "status": "exited", "labels": labels}

    def export(self, cid):
        raise ConnectError("not_found", "nothing captured")


def test_wait_settled_waits_out_a_park_instead_of_timing_out():
    rk = _ParksThenAnswers()
    # The park (six polls, ~0.3s) outlasts the timeout (0.1s); every poll
    # refreshes the clock, so the child is waited for, not timed out.
    done = wait_settled(rk, ["c_1"], timeout=0.1, poll=0.05)
    info, conv = done["c_1"]
    assert rk.polls >= 7, "wait_settled gave up on a parked child"
    assert info["status"] == "exited"
