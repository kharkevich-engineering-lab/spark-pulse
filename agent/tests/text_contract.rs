//! The few words the control plane still reads out of an agent's answers.
//!
//! Most of what the agent says is typed. These are not, either because an
//! older agent said them that way (the control plane keeps the text as the
//! fallback for it) or because they are a sentence an operator sees. Each is
//! a constant at its source; this pins the exact value, and
//! `tests/test_agent_text_contract.py` holds the Python side to the same.

use spark_pulse_agent::executor::{memory, NO_OP_TEXT, UNKNOWN_OP};
use spark_pulse_agent::facts::STAGE_BEING_CHECKED;

#[test]
fn the_words_the_control_plane_reads_are_pinned() {
    assert_eq!(UNKNOWN_OP, "UnknownOp");
    assert_eq!(NO_OP_TEXT, "command carries no op");
    assert_eq!(memory::SUDO_RULE_MISSING, "sudo rule missing");
    assert_eq!(
        STAGE_BEING_CHECKED, "the staged helper is being checked",
        "agent_update.py waits on `being checked`"
    );
}

#[tokio::test]
async fn an_unknown_operation_is_answered_with_the_typed_failure() {
    use spark_pulse_agent::executor::{CommandContext, Executor};
    let executor = Executor::connect().await;
    let result = executor
        .execute(
            spark_pulse_agent::proto::Command {
                command_id: "c1".into(),
                ..Default::default()
            },
            CommandContext::detached(),
        )
        .await;
    let Some(spark_pulse_agent::proto::command_result::Outcome::Failure(failure)) = result.outcome
    else {
        panic!("a command with no operation is a failure");
    };
    assert_eq!(failure.r#type, UNKNOWN_OP);
    assert_eq!(failure.message, NO_OP_TEXT);
}
