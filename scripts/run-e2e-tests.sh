#!/usr/bin/env fish
# Run the Spark Pulse end-to-end suite the way CI runs it.
#
# Builds the UI if it is missing, starts a SIMULATION_MODE=1 backend on the
# port Playwright is configured for, runs the suite, and stops the backend
# again. An already-running backend on that port is reused and left alone.
#
# Usage: ./scripts/run-e2e-tests.sh [options]
#
# Options:
#   --headed        Run with a visible browser
#   --ui            Run with Playwright UI mode
#   --debug         Run in Playwright debug mode
#   --file FILE     Run one spec (e.g. --file tests/e2e/jobs.spec.ts)
#   --project NAME  Run one project: chromium (1280x900) or mobile (390x844)
#   --repeat N      Run every test N times (to find one that fails now and then)
#   --port N        Backend port (default 8100, or $E2E_PORT)
#   --control-only  Start the backend with SPARK_PULSE_CONTROL_AGENT=off (no control node)
#   --profile NAME  Start the backend with SPARK_PULSE_SIM_PROFILE=NAME (e.g. spark-with-helper)
#   --fleet NAME    Seed SPARK_PULSE_SIM_FLEET=NAME (mixed-mac: a Spark and a Mac)
#   --help, -h      Show this help

set -l repo_root (path resolve (dirname (status filename))/..)
cd $repo_root

# The interpreter the backend runs under: the repo's venv, else a python3 that
# has uvicorn. Empty when there is neither.
set -g e2e_python ""
# Not `path resolve`: that follows the symlink out of the venv and loses it.
if test -x .venv/bin/python
  set e2e_python $repo_root/.venv/bin/python
else if python3 -c "import uvicorn" 2>/dev/null
  set e2e_python python3
end

function __e2e_python
  test -n "$e2e_python"; or return 1
  $e2e_python $argv
end

# Extra arguments for `playwright test`, collected as a list: an empty string
# passed positionally would read as a filter that matches every spec.
set -l pw_args
set -l port (test -n "$E2E_PORT"; and echo $E2E_PORT; or echo 8100)

set -l control_agent auto
set -l sim_profile ""
set -l sim_fleet ""

set -l i 1
while test $i -le (count $argv)
  switch $argv[$i]
    case --headed
      set -a pw_args --headed
    case --ui
      set -a pw_args --ui
    case --debug
      set -a pw_args --debug
    case --file
      set i (math $i + 1)
      set -a pw_args $argv[$i]
    case --repeat
      set i (math $i + 1)
      set -a pw_args --repeat-each $argv[$i]
    case --project
      set i (math $i + 1)
      set -a pw_args --project $argv[$i]
    case --port
      set i (math $i + 1)
      set port $argv[$i]
    case --control-only
      set control_agent off
    case --profile
      set i (math $i + 1)
      set sim_profile (string trim -- "$argv[$i]")
      # The names profiles.py accepts, asked of it; a typo would otherwise run
      # a Spark.
      set -l known (__e2e_python -c 'from spark_pulse.mock.profiles import PROFILES; print("\n".join(PROFILES))')
      if test -z "$known"
        echo "Could not read the simulation profiles from spark_pulse.mock.profiles" >&2
        exit 2
      end
      if not contains -- "$sim_profile" $known
        echo "Unknown or empty --profile '$sim_profile': use "(string join ', ' $known) >&2
        exit 2
      end
    case --fleet
      set i (math $i + 1)
      set sim_fleet (string trim -- "$argv[$i]")
      set -l known (__e2e_python -c 'from spark_pulse.mock.profiles import FLEETS; print("\n".join(FLEETS))')
      if not contains -- "$sim_fleet" $known
        echo "Unknown or empty --fleet '$sim_fleet': use "(string join ', ' $known) >&2
        exit 2
      end
    case --help -h
      sed -n '/^# Usage:/,/^# *--help/p' (status filename) | string replace -r '^# ?' ''
      exit 0
    case '*'
      echo "Unknown option: $argv[$i]" >&2
      exit 2
  end
  set i (math $i + 1)
end

set -l base_url "http://127.0.0.1:$port"

# ── Frontend ────────────────────────────────────────────────────────────────
# The backend refuses to serve the SPA without a build, and the suite drives
# the built SPA rather than the Vite dev server.
# Rebuild when the bundle is missing OR older than any source file. Building
# only when missing means a stale bundle silently fails specs that assert on
# markup the sources already have.
set -l needs_build false
if not test -f spark_pulse/ui/index.html
  set needs_build true
else if test -n (find web/src web/index.html web/vite.config.ts -newer spark_pulse/ui/index.html -print -quit 2>/dev/null)
  set needs_build true
  echo "ℹ️  The built SPA is older than the sources; rebuilding."
end

if test "$needs_build" = true
  echo "🔨 Building the frontend..."
  pushd web
  if not test -d node_modules
    npm ci; or begin; popd; echo "❌ npm ci failed"; exit 1; end
  end
  npm run build; or begin; popd; echo "❌ Frontend build failed"; exit 1; end
  popd
end

# ── Backend ─────────────────────────────────────────────────────────────────
set -l started_backend false
set -l backend_pid ""

function __e2e_stop_backend --argument-names pid
  if test -n "$pid"
    kill $pid 2>/dev/null
    wait $pid 2>/dev/null
  end
end

if curl -sf $base_url/health >/dev/null 2>&1
  if test "$control_agent" = off; or test -n "$sim_profile"; or test -n "$sim_fleet"
    echo "❌ A backend is already running at $base_url, so --control-only, --profile or --fleet would not apply to it."
    echo "   Stop it or pick another --port."
    exit 1
  end
  echo "✅ Reusing the backend already running at $base_url"
else
  set -l python $e2e_python
  if test -z "$python"
    echo "❌ No environment to run the backend from."
    echo "   Create one with: python3 -m venv .venv; and .venv/bin/pip install -e \".[dev]\""
    exit 1
  end

  echo "🚀 Starting the simulation backend on port $port..."
  # A home of its own (#193). Every path the product keeps hangs off $HOME —
  # settings, the database, the engine index cache, installed recipes, the
  # Hugging Face cache — and a developer who has also run the control plane
  # for real has all of them filled in: their installed recipes matched names
  # the specs look for, their engine index offered engines the fixtures do not
  # know. Only the backend moves; Playwright keeps the real home, which is
  # where its browsers are.
  set -g e2e_home (mktemp -d -t spark-pulse-e2e-home.XXXXXX)
  # The database is in it too: the simulated agents' events are stored, and a
  # run must not read what the last one (another profile) left.
  # Auth is forced off as well, so nothing can bounce the suite to the OIDC
  # login page; CI has it off already.
  # Benchmarking is forced on because it is a tab of Runs now rather than a
  # page behind a nav entry: with the flag at its default the tab is absent,
  # and `benchmarks.spec.ts` would skip itself rather than check anything.
  # Playwright reuses its connections, and a test may wait longer between two
  # requests than uvicorn's five seconds: the next one is then reset.
  env -u XDG_CONFIG_HOME -u XDG_CACHE_HOME -u XDG_DATA_HOME -u XDG_STATE_HOME \
    -u HF_HOME -u HF_HUB_CACHE -u HUGGINGFACE_HUB_CACHE -u HF_TOKEN \
    HOME=$e2e_home SIMULATION_MODE=1 SPARK_PULSE_AUTH_ENABLED=false \
    SPARK_PULSE_BENCHMARKING_ENABLED=true SPARK_PULSE_PLAYGROUND_ENABLED=true \
    SPARK_PULSE_CONTROL_AGENT=$control_agent \
    SPARK_PULSE_DATABASE_URL=sqlite:///$e2e_home/spark-pulse.db \
    SPARK_PULSE_SIM_PROFILE=$sim_profile SPARK_PULSE_SIM_FLEET=$sim_fleet \
    SPARK_PULSE_SIM_TIME_SCALE=0.05 \
    $python -m uvicorn spark_pulse.app:app --host 127.0.0.1 --port $port --workers 1 --timeout-keep-alive 120 \
    >/tmp/spark-pulse-e2e-backend.log 2>&1 &
  set backend_pid $last_pid
  set started_backend true

  set -l ready false
  for attempt in (seq 1 40)
    if curl -sf $base_url/health >/dev/null 2>&1
      set ready true
      break
    end
    sleep 0.5
  end
  if test $ready = false
    echo "❌ Backend did not become healthy at $base_url"
    tail -30 /tmp/spark-pulse-e2e-backend.log
    __e2e_stop_backend $backend_pid
    exit 1
  end
  echo "✅ Backend healthy at $base_url"
end

# ── Suite ───────────────────────────────────────────────────────────────────
echo ""
echo "🧪 Running E2E tests..."
echo ""

pushd web
if not test -d node_modules
  npm ci
end
# A spec that needs a profile fails, rather than skips, when it was asked for.
env E2E_BASE_URL=$base_url E2E_SIM_PROFILE=$sim_profile E2E_SIM_FLEET=$sim_fleet \
  npx playwright test $pw_args --config=tests/e2e/playwright.config.ts
set -l exit_code $status
popd

if test $started_backend = true
  __e2e_stop_backend $backend_pid
  rm -rf $e2e_home
end

echo ""
if test $exit_code -eq 0
  echo "✅ All E2E tests passed!"
else
  echo "❌ E2E tests failed (exit code: $exit_code)"
  echo ""
  echo "View report: cd web; and npx playwright show-report"
end

exit $exit_code
