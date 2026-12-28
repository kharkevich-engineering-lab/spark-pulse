"""The words the control plane reads out of the agent, held to the agent's.

Most of an agent's answer is typed. A few strings are not: an older agent's
answer to an operation it does not know, a reason it gives while it looks at
the staged helper, a note about a missing sudo rule, and the opening of a
half-done helper failure from before ``PARTIAL`` existed. Each has one constant
on the Python side and one at its source in Rust, and agent/tests/text_contract.rs
pins the Rust value; this holds the two to one another.
"""

from __future__ import annotations

import re
from pathlib import Path

from spark_pulse.agent import errors
from spark_pulse.agent.errors import NodeOperationError, agent_too_old
from spark_pulse.tools import helper

REPO = Path(__file__).resolve().parent.parent


def rust_const(path: str, name: str) -> str:
    text = (REPO / path).read_text()
    found = re.search(rf'pub const {name}: &str = "([^"]*)";', text)
    assert found, f"{name} is not a string constant in {path}"
    return found.group(1)


def test_the_unknown_operation_words_are_the_agents():
    assert rust_const("agent/src/executor/mod.rs", "UNKNOWN_OP") == errors.UNKNOWN_OP
    assert rust_const("agent/src/executor/mod.rs", "NO_OP_TEXT") == errors.NO_OP_TEXT


def test_the_stage_and_sudo_words_are_contained_in_the_agents():
    stage = rust_const("agent/src/facts.rs", "STAGE_BEING_CHECKED")
    assert errors.STAGE_BEING_CHECKED in stage
    sudo = rust_const("agent/src/executor/memory.rs", "SUDO_RULE_MISSING")
    assert sudo == errors.SUDO_RULE_MISSING


def test_the_legacy_partial_opening_is_what_the_helper_still_writes():
    # The helper's `partial()` keeps the opening for a control plane that
    # predates the PARTIAL kind.
    source = (REPO / "helper/src/services.rs").read_text()
    assert f'format!("{helper._LEGACY_PARTIAL}{{detail}}")' in source


def test_an_agent_too_old_is_read_from_its_type_or_from_its_words():
    typed = NodeOperationError("n", errors.UNKNOWN_OP, "whatever it says")
    legacy = NodeOperationError("n", "ValueError", errors.NO_OP_TEXT)
    other = NodeOperationError("n", "RuntimeError", "the daemon is down")
    assert agent_too_old(typed) and agent_too_old(legacy)
    assert not agent_too_old(other)
    # What a caller kept of the error as text.
    assert agent_too_old(str(typed)) and agent_too_old(str(legacy))
    assert agent_too_old(RuntimeError(errors.NO_OP_TEXT))
    assert not agent_too_old(str(other)) and not agent_too_old(RuntimeError("x"))


def test_a_partial_helper_failure_is_never_retried_whichever_way_it_is_said():
    typed = helper.HelperRefused("PARTIAL", "partial: a step ran")
    legacy = helper.HelperRefused("FAILED", "partial: a step ran")
    plain = helper.HelperRefused("FAILED", "the step failed")
    assert helper.is_partial(typed) and helper.is_partial(legacy)
    assert not helper.is_partial(plain)
    assert helper.partial_detail(typed) == "a step ran"


def test_the_rollback_refusal_type_is_the_agents():
    from spark_pulse.tools import agent_update

    assert (
        rust_const("agent/src/executor/selfupdate.rs", "ROLLED_BACK")
        == agent_update.ROLLED_BACK
    )
