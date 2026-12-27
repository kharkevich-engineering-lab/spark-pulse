//! Signalling a process on this node.
//!
//! Deliberately narrow: send one signal to one pid and say what happened. The
//! decision about *which* processes are signalled this way belongs to the
//! control plane, which is the only side that knows what it started — a GPU
//! process inside a container it launched is ended by stopping that container,
//! an operation that already exists. This is for the rest: the stray process
//! holding VRAM that no deployment claims.
//!
//! It exists so that "kill it" does not depend on which machine the operator
//! happens to be looking at. The control node used to be the only one where
//! that button could work, because the only implementation was a `os.kill` in
//! the control plane's own process.

use crate::proto::{ProcessTermination, TerminateProcess};

pub fn terminate(request: &TerminateProcess) -> ProcessTermination {
    // `kill` reads 0 and every negative number as a group, -1 as everything
    // this user may signal, and the wire's u32 wraps into those. 1 is init, and
    // this agent does not end itself.
    let pid = match libc::pid_t::try_from(request.pid) {
        Ok(pid) if pid > 1 && request.pid != std::process::id() => pid,
        _ => {
            return ProcessTermination {
                terminated: false,
                detail: format!("pid {} is not a process to end", request.pid),
            }
        }
    };

    let signal = if request.force {
        libc::SIGKILL
    } else {
        libc::SIGTERM
    };
    // Safety: `kill` takes two integers and touches nothing of ours.
    let sent = unsafe { libc::kill(pid, signal) };
    if sent == 0 {
        return ProcessTermination {
            terminated: true,
            detail: String::new(),
        };
    }

    let error = std::io::Error::last_os_error();
    let detail = match error.raw_os_error() {
        // Already gone. Not a failure: the operator asked for it to be gone.
        Some(libc::ESRCH) => "no such process".to_string(),
        Some(libc::EPERM) => "not permitted to signal this process".to_string(),
        _ => error.to_string(),
    };
    ProcessTermination {
        terminated: false,
        detail,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_process_that_is_not_there_says_so_rather_than_failing() {
        // Above every kernel's pid limit, so no process has it.
        let result = terminate(&TerminateProcess {
            pid: i32::MAX as u32,
            force: false,
        });

        assert!(!result.terminated);
        assert_eq!(result.detail, "no such process");
    }

    #[test]
    fn a_number_that_means_a_group_init_or_this_agent_is_refused() {
        for pid in [0, 1, u32::MAX, i32::MAX as u32 + 1, std::process::id()] {
            let result = terminate(&TerminateProcess { pid, force: false });

            assert!(!result.terminated, "{pid}");
            assert!(result.detail.contains("not a process to end"), "{pid}");
        }
    }

    #[test]
    fn a_real_process_is_signalled() {
        let mut child = std::process::Command::new("sleep")
            .arg("30")
            .spawn()
            .expect("sleep is on every machine this runs on");

        let result = terminate(&TerminateProcess {
            pid: child.id(),
            force: true,
        });

        assert!(result.terminated, "{}", result.detail);
        let status = child.wait().unwrap();
        assert!(!status.success(), "the child should have been killed");
    }
}
