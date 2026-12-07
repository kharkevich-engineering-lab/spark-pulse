//! The generated protocol types, from `spark_pulse/agent/helper.proto`.

#[allow(clippy::all, clippy::pedantic, missing_docs)]
mod generated {
    include!(concat!(env!("OUT_DIR"), "/sparkpulse.helper.v1.rs"));
}
pub use generated::*;

/// The encoded descriptor set, for the unknown-field check.
pub const DESCRIPTOR_SET: &[u8] =
    include_bytes!(concat!(env!("OUT_DIR"), "/helper_descriptor.bin"));

impl Failure {
    pub fn new(kind: FailureKind, detail: impl Into<String>) -> Self {
        Failure {
            kind: kind as i32,
            detail: detail.into(),
        }
    }
}
