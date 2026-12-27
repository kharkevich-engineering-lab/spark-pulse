# Reconciliation

## Why a request stopped doing the work

A delete used to tear every rank down on the request's own thread: head first, one node at a time, and on a node that had stopped answering, for as long as the transport waits. The decision was made the moment the request arrived — what the browser held a spinner over was somebody else's timeout.

So the request records the **intent** and returns; a background thread makes it true.

## Two states, kept apart

Every deployment record carries both:

| | |
|---|---|
| `status` | The **lifecycle**: pending, pulling, starting, running, stopped, error. *What is this deployment.* |
| `sync` | **Convergence**: `in_sync`, `in_progress`, `deleting`, `unknown`. *Has what you asked for happened yet.* |

An operator reads both. *Running · deleting* is a real situation, and collapsing it into one word is how a page comes to say "stopped" about a container still holding 90 GB of VRAM.

`unknown` is the third state this codebase keeps insisting on. A node that cannot be asked has not said no: the record is left alone, `sync_reason` says what it is waiting for, and nothing is inferred from silence.

```mermaid
stateDiagram-v2
  [*] --> in_sync
  in_sync --> in_progress: stop requested
  in_sync --> deleting: removal requested
  in_progress --> in_sync: nodes agree
  in_progress --> unknown: a node could not be asked
  in_progress --> in_progress: still waiting on a node
  deleting --> [*]: gone from every node
  deleting --> deleting: a rank not confirmed gone
  unknown --> in_sync: it answered
```

## Stop is not remove

`DELETE /api/deployments/{id}` carries two intents, asked for by name, and `sync_intent` is what keeps them apart now that the work happens later:

- Plain, it is a *stop* — `in_progress` with intent `stop`. The containers go; the record stays, because a finished run is history somebody reads. Asked of a run that has already ended it changes nothing (`noop`), so a retry of a stop that landed cannot clear what it left.
- With `?remove=true` it is a *removal* — `deleting`, on a run in any state. The record itself is what is being cleared, once every rank is confirmed gone.

It used to choose by the run's state, so repeating a stop deleted the history it had just made.

## The loop

The reconciler sweeps every five seconds and is **nudged** by the router, so a delete on one healthy node still looks instant: waiting a full interval to start work already asked for would make the asynchronous version feel slower than the synchronous one it replaced, which is how a good change gets reverted.

Three properties it holds:

- It **discovers its subjects on every sweep** rather than being told about them, so nothing has to remember to register a deployment when it is created or unregister it when it is deleted.
- It **survives a sweep that raises** — a thread that dies on one bad record stops converging every other one.
- It **never drops a record whose ranks could not be confirmed gone.** Dropping it would free that node's ports on inference while a container still holds them, and a redeploy would land on top of the container it thought it had removed.

Records written before `sync` existed carry no value and are settled by definition: whatever was last done to them finished on the request's own thread.

## One phase, decided on the server

Which combination of the two means what is decided once. `tools/run_state.py`'s pure `phase_of` turns `status`, `sync` and `sync_intent` into one `phase` — `queued` · `pulling` · `starting` · `running` · `stopping` · `stopped` · `deleting` · `error` · `unknown` — and `deploy_dispatch` adds it to every record on the way out with `phase_verified` (false while a node could not be asked: the phase is then the last reading, never *stopped*) and `phase_reason`. It is never stored.

**Every write goes through the state machine.** `deployment_records` asks `run_state.check_transition` whether the phase a write produces may follow the stored one, against the `TRANSITIONS` table (staying put, `unknown` either way and a removal are always allowed). Under the tests (`SPARK_PULSE_STRICT_TRANSITIONS=1`) an illegal one raises and nothing is written; on a running control plane it is logged as an error and written, because a record that cannot be written is a record lying about its containers.

**`running` means readiness was observed.** A record stays `starting` until `ready_at` is written where readiness is seen, because the engine is an `exec` in a keepalive container and a container being up says nothing about it.

## Liveness

Readiness is observed once, so a second loop asks every `running` run whether its engine is still there, every 15 seconds (`ProbeServeProcess`, one process-table read per rank, a few runs at a time, a pass capped at 20 seconds). *No such process* moves the run to `error`; *could not ask* keeps the phase and sets `sync` to `unknown` with the reason. Unknown is not dead.

## Abandoned starts

A `pulling` or `starting` record carries `progress_at`, stamped by each start phase. One with no progress for 120 seconds (plus any memory-gate wait) was abandoned by whoever was starting it — a crashed process or a deposed leader — and only the leader settles it as an error.

## In the UI

`StatusBadge` renders the phase, and `isSettling(sync, phase)` shuts the actions that would only ask again while it is `stopping` or `deleting`. The Runs page re-reads the list on a `deployment_sync` event rather than waiting out the ten-second poll — which is what made a delete look like nothing had happened. `status` and `sync` stay in the API, and are what a page reads from a server older than `phase`.

## Startup reconciliation

Separately, at startup, the control plane rebuilds its view from what the containers still know (`native_runtime.list_deployments`, through every node's agent). Each managed container carries the deployment it belongs to, which attempt (generation) created it, which rank it is and how many ranks the gang has — so a restart loses nothing, and a control plane coming back up does not report a running deployment as gone.
