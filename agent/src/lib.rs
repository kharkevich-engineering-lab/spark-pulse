//! The spark-pulse node agent.
//!
//! Split into a library and a thin binary so the integration tests can drive
//! the same code the binary runs, rather than a copy of it.

pub mod apple_model;
pub mod endpoints;
pub mod enroll;
pub mod executor;
pub mod facts;
pub mod helper_install;
pub mod identity;
pub mod install;
#[cfg(target_os = "macos")]
pub mod macos;
pub mod netaddrs;
pub mod proto;
pub mod render;
pub mod session;
pub mod tasks;
#[cfg(test)]
mod testutil;
