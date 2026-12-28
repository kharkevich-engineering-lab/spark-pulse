//! `spark-pulse-agent` — run the node agent.
//!
//! Two modes, and the interesting behaviour is the boundary between them.
//!
//! *Already enrolled* — the identity directory holds a complete identity and
//! the agent simply runs. No token is needed and none may be given.
//!
//! *Not yet enrolled* — a token and the bundle's pin are required (the pin may
//! be the one a `sp-join-v1.<pin>.<secret>` token embeds). With
//! `--trust-bundle` the bundle is read from disk; without it the agent fetches
//! it from the enrolment listener, checks it against the pin and only then
//! sends the token. It enrols once, writes the identity out, and then runs.
//!
//! **An existing identity plus a token is refused, loudly.** Converging is not
//! possible: a second enrolment mints a second uuid and orphans the first, so
//! the cluster would hold two records for one machine with no way to tell
//! which is live. Refusing names the directory and says what to delete, so the
//! operator makes that choice rather than discovering it. `--rotate` is the
//! explicit form of that choice.
//!
//! Two flags exist for the SSH installer and are worth knowing about anywhere
//! the agent is driven by a program rather than by hand:
//!
//! `--token-file`
//!     Read the token from a file rather than the command line. An argument is
//!     visible in `ps(1)` to every user on the node; a 0600 file the installer
//!     shreds afterwards is not.
//! `--enroll-only`
//!     Enrol, write the identity out, print the node id and exit. The installer
//!     watches enrolment happen and *then* starts a unit carrying no token at
//!     all — so a restart of that unit can never be the refused case above.

use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;

use anyhow::{bail, Context, Result};
use clap::{CommandFactory, Parser};

use tokio::signal::unix::{signal, SignalKind};

use spark_pulse_agent::{apple_model, enroll, executor, identity, install, session};

#[derive(Parser, Debug)]
#[command(
    name = "spark-pulse-agent",
    about = "Run the spark-pulse node agent.",
    // spark-pulse's version, not the crate's — see `facts::AGENT_VERSION`.
    version = spark_pulse_agent::facts::AGENT_VERSION
)]
struct Args {
    /// The control plane's session listener (mTLS). A comma-separated list
    /// names every control plane the agent may dial; it keeps the list in its
    /// identity and learns more from the server.
    #[arg(
        long,
        value_name = "HOST:PORT",
        required_unless_present_any = ["reset_epoch", "enroll_only"]
    )]
    control: Option<String>,

    /// The control plane's enrolment listener; required to enrol. A
    /// comma-separated list is tried in order, a standby being skipped.
    #[arg(long, value_name = "HOST:PORT", default_value = "")]
    enroll_target: String,

    /// Single-use enrolment token.
    #[arg(long, default_value = "")]
    token: String,

    /// Read the single-use token from this file rather than the command line,
    /// and prefer it — an argument is visible in ps(1) to every user on the
    /// node, which is why the SSH installer uses this.
    #[arg(long, value_name = "PATH")]
    token_file: Option<PathBuf>,

    /// PEM file holding the cluster CA bundle.
    #[arg(long, value_name = "PATH")]
    trust_bundle: Option<PathBuf>,

    /// SPKI pin over the trust bundle, as printed by the control plane.
    #[arg(long, default_value = "")]
    pin: String,

    /// Identity directory (default ~/.config/spark-pulse/agent).
    #[arg(long, value_name = "PATH")]
    dir: Option<PathBuf>,

    /// Operator-facing label for this node.
    #[arg(long, default_value = "")]
    name: String,

    /// Destroy any existing identity and enrol again (Remove, then join).
    #[arg(long)]
    rotate: bool,

    /// Forget the highest control-plane epoch this node has seen, leaving the
    /// identity alone, and exit. The recovery when a control plane was
    /// restored from an older state and the node refuses it.
    #[arg(long)]
    reset_epoch: bool,

    /// Enrol, write the identity out, and exit without running. What an
    /// installer does: the token is spent while the installer is still
    /// watching, and the unit it then starts carries no token at all.
    #[arg(long)]
    enroll_only: bool,

    /// Ask the control plane where the identity on disk stands and print one
    /// word: accepted, awaiting, unknown, denied, expired or unreachable. What the join
    /// installer asks before it reuses an identity (it needs --control).
    #[arg(long)]
    check_identity: bool,

    /// Log at DEBUG rather than INFO.
    #[arg(long)]
    verbose: bool,
}

/// Something an operator has to fix by hand, which a restart cannot. Exits 2,
/// the status the unit's `RestartPreventExitStatus` names, so systemd does not
/// loop on it.
#[derive(Debug)]
struct ConfigError(String);

impl std::fmt::Display for ConfigError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for ConfigError {}

/// `spark-pulse-agent install` and `render` are subcommands with flags of their
/// own; every other invocation is the agent itself, whose flags a unit and an
/// installer already depend on, so they are told apart by the first word.
#[derive(Parser, Debug)]
#[command(name = "spark-pulse-agent")]
struct InstallCli {
    #[command(subcommand)]
    command: InstallCommand,
}

#[derive(clap::Subcommand, Debug)]
enum InstallCommand {
    /// Install this agent for the current user: release, unit, sudoers
    /// drop-ins, enrolment. `--dry-run --json` reports what it would do.
    Install(Box<install::InstallArgs>),
    /// Install the privileged helper's root services from an agent bundle.
    /// Re-runs itself under sudo when it is not root.
    InstallHelper(spark_pulse_agent::helper_install::InstallHelperArgs),
    /// Stop and remove the agent this user installed; the identity is kept
    /// unless `--remove-identity`.
    Uninstall(install::UninstallArgs),
    /// Print the text the installer would write, for the doctor to compare.
    Render {
        #[command(subcommand)]
        what: install::RenderWhat,
    },
    /// Load the agent's launchd job. What a Mac's boot daemon runs.
    #[command(hide = true)]
    LoadJob,
    /// Serve the model macOS ships. What a run of it starts; not for a person.
    #[command(name = apple_model::NAME, hide = true)]
    AppleModel(apple_model::ServeArgs),
}

fn run_subcommand(cli: InstallCli) -> ExitCode {
    let runtime = match tokio::runtime::Runtime::new() {
        Ok(runtime) => runtime,
        Err(error) => {
            eprintln!("could not start the async runtime: {error}");
            return ExitCode::FAILURE;
        }
    };
    let code = match cli.command {
        InstallCommand::Install(args) => {
            if rustls::crypto::ring::default_provider()
                .install_default()
                .is_err()
            {
                eprintln!("a rustls crypto provider was already installed");
            }
            runtime.block_on(install::run_install(*args))
        }
        InstallCommand::InstallHelper(args) => {
            spark_pulse_agent::helper_install::run_install_helper(args)
        }
        InstallCommand::Uninstall(args) => install::run_uninstall(args),
        InstallCommand::Render { what } => install::run_render(what),
        InstallCommand::LoadJob => install::run_load_job(),
        InstallCommand::AppleModel(args) => match runtime.block_on(apple_model::serve(args)) {
            Ok(()) => 0,
            Err(error) => {
                eprintln!("{error:#}");
                1
            }
        },
    };
    ExitCode::from(code as u8)
}

/// Exit 2, which the systemd unit does not restart on. launchd has no such
/// exception and restarts every failure, so as its job (it names the job in
/// `XPC_SERVICE_NAME`) the agent ends cleanly and stays down instead.
fn config_error_code(service: Option<&str>) -> ExitCode {
    if service == Some(spark_pulse_agent::render::LAUNCHD_LABEL) {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(2)
    }
}

fn is_subcommand(word: &str) -> bool {
    InstallCli::command()
        .get_subcommands()
        .any(|command| command.get_name() == word)
}

fn main() -> ExitCode {
    if std::env::args()
        .nth(1)
        .is_some_and(|word| is_subcommand(&word))
    {
        return run_subcommand(InstallCli::parse());
    }
    let args = Args::parse();
    let builder = tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| if args.verbose { "debug" } else { "info" }.into()),
        )
        .with_target(false);
    if args.enroll_only || args.check_identity {
        // stdout is the node id the installer reads; logs must not mix into it.
        builder.with_writer(std::io::stderr).init();
    } else {
        builder.init();
    }

    // rustls 0.23 wants one process-wide provider chosen explicitly. Doing it
    // here rather than lazily means a build that somehow linked two providers
    // fails at startup instead of at the first handshake.
    if rustls::crypto::ring::default_provider()
        .install_default()
        .is_err()
    {
        tracing::debug!("a rustls crypto provider was already installed");
    }

    // A version that was just installed and has not yet been welcomed gets a
    // few starts; past them the unit is put back on the one before it.
    let runs_as_the_agent = !(args.enroll_only || args.check_identity || args.reset_epoch);
    if runs_as_the_agent && spark_pulse_agent::executor::selfupdate::rollback_if_unconfirmed() {
        return ExitCode::FAILURE;
    }

    // An agent unpacked by one too old to stage its helper does it itself, and
    // so does the control node's, which is never sent a bundle (#619).
    std::thread::spawn(|| {
        if let Ok(exe) = std::env::current_exe() {
            executor::selfupdate::stage_own_bundle(
                &exe,
                std::path::Path::new(spark_pulse_agent::facts::HELPER_STAGE_DIR),
            );
        }
    });

    let runtime = match tokio::runtime::Runtime::new() {
        Ok(runtime) => runtime,
        Err(error) => {
            eprintln!("could not start the async runtime: {error}");
            return ExitCode::FAILURE;
        }
    };
    // A panic here would drop the runtime, which waits for every blocking read
    // still running: a wedged driver would keep a dead agent up. End at once.
    let ran =
        std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| runtime.block_on(run(args))))
            .unwrap_or_else(|_| std::process::abort());
    match ran {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            // `{:#}` prints the whole context chain. An operator reading a
            // failed install wants "the trust bundle does not match the pin"
            // and the call that produced it, not just the innermost io error.
            eprintln!("spark-pulse-agent: {error:#}");
            if error.downcast_ref::<ConfigError>().is_some() {
                // Exit 2 is not restarted: an update that cannot start for a
                // configuration its predecessor accepted would stay down.
                if runs_as_the_agent
                    && spark_pulse_agent::executor::selfupdate::rollback_now_if_unconfirmed()
                {
                    return ExitCode::FAILURE;
                }
                return config_error_code(std::env::var("XPC_SERVICE_NAME").ok().as_deref());
            }
            ExitCode::FAILURE
        }
    }
}

/// The token, from the file if one was given, else the argument.
///
/// The file wins when both are present rather than being an error: the
/// installer passes a file, and a unit template that still carried a stale
/// `--token` should not stop the install it is in the middle of.
fn read_token(args: &Args) -> Result<String> {
    if let Some(path) = &args.token_file {
        let raw = std::fs::read_to_string(path)
            .with_context(|| format!("reading the token file {}", path.display()))?;
        return Ok(raw.trim().to_string());
    }
    Ok(args.token.trim().to_string())
}

/// `--check-identity`: print where the identity in `directory` stands.
async fn check_identity(args: &Args, directory: &std::path::Path) -> Result<()> {
    let Some(control) = args.control.clone() else {
        return Err(ConfigError("--control is required to check an identity".into()).into());
    };
    let (word, reason) = install::check_standing(&control, directory).await?;
    if !reason.is_empty() {
        eprintln!("{reason}");
    }
    println!("{word}");
    Ok(())
}

async fn run(args: Args) -> Result<()> {
    let directory = args
        .dir
        .clone()
        .unwrap_or_else(identity::default_identity_dir);
    if args.reset_epoch {
        identity::reset_epoch(&directory).context("removing the epoch file")?;
        println!("epoch reset in {}", directory.display());
        return Ok(());
    }
    if args.check_identity {
        return check_identity(&args, &directory).await;
    }
    let token = read_token(&args)?;
    if let Some(control) = &args.control {
        if spark_pulse_agent::endpoints::parse_list(control).is_empty() {
            return Err(ConfigError(format!(
                "--control {control:?} holds no usable host:port address \
                 (a comma-separated list of host:port; an IPv6 host is bracketed)"
            ))
            .into());
        }
    }

    if args.rotate {
        if identity::AgentIdentity::load(&directory)?.is_some() {
            tracing::warn!(
                directory = %directory.display(),
                "--rotate: destroying this node's identity and enrolling again. \
                 The control plane's record of the old uuid becomes an orphan."
            );
        }
        identity::AgentIdentity::destroy(&directory)?;
        // `destroy` only logs a failure to clear the epoch; here it is said
        // out loud, and without a token nothing else will enrol over it.
        if let Err(error) = identity::clear_epoch(&directory) {
            tracing::error!("--rotate could not remove the epoch file: {error:#}");
            if token.is_empty() {
                bail!("--rotate could not remove the epoch file: {error:#}");
            }
        }
    }

    let existing = identity::AgentIdentity::load(&directory)?;
    let identity = match (existing, token.is_empty()) {
        // Enrolled, and nobody offered a token. The ordinary case.
        (Some(identity), true) => identity,

        // Enrolled, *and* a token was offered. Refuse, and say what to do.
        (Some(identity), false) => bail!(
            "{} already holds the identity {}, and a token was supplied. \
             Enrolling again would mint a second uuid for this machine and \
             orphan the first, so this is refused rather than guessed at. \
             Start the agent without a token to use the identity it has, or \
             pass --rotate to destroy it and enrol again.",
            directory.display(),
            identity.meta.node_id
        ),

        // Never enrolled and no token: there is nothing to run as.
        (None, true) => bail!(
            "this node has no identity in {} and no enrolment token was given. \
             An installer supplies --token-file, --trust-bundle and --pin.",
            directory.display()
        ),

        // Never enrolled, and a token. Enrol.
        (None, false) => {
            let target = if args.enroll_target.is_empty() {
                bail!("--enroll-target is required to enrol")
            } else if spark_pulse_agent::endpoints::parse_list(&args.enroll_target).is_empty() {
                return Err(ConfigError(format!(
                    "--enroll-target {:?} holds no usable host:port address",
                    args.enroll_target
                ))
                .into());
            } else {
                args.enroll_target.clone()
            };
            let pin = enroll::resolve_pin(&args.pin, &token)
                .map_err(|message| anyhow::Error::new(ConfigError(message)))?;
            let bundle = match (&args.trust_bundle, &pin) {
                (Some(path), _) => {
                    std::fs::read(path).with_context(|| format!("reading {}", path.display()))?
                }
                // No bundle on disk: fetch it from the enrolment listener and
                // hold it to the pin before anything is sent.
                (None, Some(pin)) => enroll::fetch_trust_bundle(&target, pin).await?,
                (None, None) => {
                    return Err(ConfigError(
                        "--pin is required to enrol without --trust-bundle (or a \
                         join token that embeds it)"
                            .into(),
                    )
                    .into())
                }
            };
            enroll::enroll(enroll::Enrolment {
                target: &target,
                token: &token,
                trust_bundle_pem: &bundle,
                trust_bundle_pin: pin.as_deref().unwrap_or(""),
                directory: &directory,
                requested_name: &args.name,
                docker_version: String::new(),
            })
            .await?
        }
    };

    if args.enroll_only {
        // The installer reads this line. Keep it on stdout, one field, no
        // decoration: it is parsed, not read.
        println!("{}", identity.meta.node_id);
        return Ok(());
    }

    // `required_unless_present_any` makes this unreachable without --control;
    // it is `Option` only because --reset-epoch and --enroll-only need none.
    let Some(control) = args.control.clone() else {
        return Err(ConfigError("--control is required to run the agent".into()).into());
    };
    // The memory guard is a thread of its own, started before anything else
    // that could be slow; it keeps its mode beside the identity.
    executor::guard::start_global(directory.clone());
    if identity.meta.cluster_confirmed {
        executor::labels::set_install(&identity.meta.cluster_id);
    }
    let executor = Arc::new(
        executor::Executor::connect()
            .await
            .with_epoch_dir(&directory)
            .map_err(|error| {
                // Exit 2 only for a file that is there and does not parse; an
                // I/O error may pass, so systemd is allowed to retry it.
                if error.downcast_ref::<identity::EpochFileCorrupt>().is_some() {
                    anyhow::Error::new(ConfigError(format!("{error:#}")))
                } else {
                    error
                }
            })?,
    );
    // `stop` writes to the runtime's own socket; a node without one can only warn.
    if let Some(guard) = executor::guard::global() {
        guard.set_socket(executor.socket_path().map(std::path::Path::to_path_buf));
    }
    let agent = session::Agent::new(identity, control.clone(), executor);
    tracing::info!(node = %agent.node_id(), control = %control, "agent starting");

    // SIGTERM is what systemd sends on `stop` and on a restart during an
    // upgrade, so it is handled rather than left to kill the process: an agent
    // that is told to stop should close its stream, which the control plane
    // reads as a clean end rather than as a node that vanished.
    let (tx, rx) = tokio::sync::watch::channel(false);
    spark_pulse_agent::tasks::vital("signals", async move {
        let mut term = match signal(SignalKind::terminate()) {
            Ok(term) => term,
            Err(error) => {
                tracing::warn!(%error, "cannot listen for SIGTERM");
                return;
            }
        };
        tokio::select! {
            _ = tokio::signal::ctrl_c() => tracing::info!("interrupted"),
            _ = term.recv() => tracing::info!("terminated"),
        }
        let _ = tx.send(true);
    });

    let signalled = rx.clone();
    agent.run_forever(rx).await;
    // Stopped by a real shutdown signal: the unit being stopped, not this build
    // failing. A sender that went away without a signal is not that.
    if *signalled.borrow() {
        spark_pulse_agent::executor::selfupdate::forgive_shutdown();
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_subcommand_is_known_by_its_word() {
        for word in [
            "install",
            "install-helper",
            "uninstall",
            "render",
            "apple-model",
        ] {
            assert!(is_subcommand(word), "{word}");
        }
        assert!(!is_subcommand("--control"));
    }

    #[test]
    fn enrolment_flags_parse_with_and_without_a_trust_bundle() {
        let base = ["agent", "--control", "a:1", "--enroll-target", "a:2,b:2"];
        let without = Args::try_parse_from(base).expect("no --trust-bundle");
        assert!(without.trust_bundle.is_none());
        let with = Args::try_parse_from(base.iter().copied().chain(["--trust-bundle", "ca.pem"]))
            .expect("--trust-bundle");
        assert_eq!(with.trust_bundle, Some(PathBuf::from("ca.pem")));
        assert_eq!(with.enroll_target, "a:2,b:2");
    }
}
