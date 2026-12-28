---
title: Reconciliation
description: How a request becomes work done in the background, the two states every run carries, and the one phase the app shows.
---

A request that stops or removes a run records the **intent** and returns. A background loop, the reconciler, makes it true. What the browser waits on is never a node's timeout.

## Two states, kept apart

Every run record carries both:

| | |
|---|---|
| `status` | The lifecycle: `pending`, `pulling`, `starting`, `running`, `stopped`, `error`. What this run is. |
| `sync` | Convergence: `in_sync`, `in_progress`, `deleting`, `unknown`. Whether what you asked for has happened yet. |

*Running, deleting* is a real situation, and one word for it would say "stopped" about a container still holding 90 GB of VRAM.

`unknown` is the third state the code keeps. A node that cannot be asked has not said no. The record is left alone, `sync_reason` says what it is waiting for, and nothing is inferred from silence.

```mermaid
stateDiagram-v2
  [*] --> in_sync
  in_sync --> in_progress: stop
  in_sync --> deleting: remove
  in_progress --> in_sync: nodes agree
  in_progress --> unknown: node not asked
  unknown --> in_sync: it answered
  deleting --> [*]: gone everywhere
```

## Stop is not remove

`DELETE /api/deployments/{id}` carries two intents, kept apart by `sync_intent`:

- Plain, it is a **stop**: `in_progress` with intent `stop`. The containers go and the record stays, because a finished run is history. A stop of a run that has already ended changes nothing (`noop`).
- With `?remove=true` it is a **removal**: `deleting`, from any state. The record is cleared once every rank is confirmed gone.

## The loop

`tools/reconciler.py` sweeps every 5 seconds, and the router nudges it, so a delete on a healthy node still looks instant. It holds three properties:

- It finds its subjects on every sweep, so nothing registers a run when it is created or unregisters it when it is deleted.
- A sweep that raises does not stop the loop.
- It never drops a record whose ranks could not be confirmed gone. Doing so would free the ports on paper while a container still holds them.

A record with no `sync` value is settled by definition.

## One phase, decided on the server

`run_state.phase_of` turns `status`, `sync` and `sync_intent` into one `phase`: `queued`, `pulling`, `starting`, `running`, `stopping`, `stopped`, `deleting`, `error` or `unknown`. `deploy_dispatch` adds it to every record on the way out, with `phase_verified` (false while a node could not be asked, so the phase is the last reading and never *stopped*) and `phase_reason`. It is never stored.

**Every write goes through the state machine.** The record store asks `run_state.check_transition` whether the phase a write produces may follow the stored one, against the `TRANSITIONS` table. Staying put, `unknown` either way and a removal are always allowed. Under pytest an illegal write raises and nothing is stored. On a running control plane it is logged as an error and written, because a record that cannot be written is a record lying about its containers.

**`running` means readiness was observed.** A record stays `starting` until `ready_at` is written where readiness is seen. The engine is an `exec` in a keepalive container, so a container being up says nothing about it.

## Liveness

Readiness is observed once, so a second loop asks every `running` run every 15 seconds whether its engine is still there. It sends `ProbeServeProcess`, one process-table read per rank, a few runs at a time, a pass capped at 20 seconds. *No such process* moves the run to `error`. *Could not ask* keeps the phase and sets `sync` to `unknown` with the reason.

## Abandoned starts

A `pulling` or `starting` record carries `progress_at`, stamped by each start phase. One with no progress for 120 seconds, plus any memory-gate wait, was abandoned by whoever was starting it, such as a crashed process or a replaced leader. Only the leader settles it as an error.

## In the app

`StatusBadge` shows the phase. `isSettling(sync, phase)` disables the actions that would only ask again while a run is `stopping` or `deleting`. The Runs page re-reads on a `deployment_sync` event instead of waiting for its poll.

## Startup

At startup the control plane rebuilds its view of the runs from the containers, through every node's agent (`native_runtime.list_deployments`). Each managed container carries the run it belongs to, the attempt (generation) that created it, its rank and the size of the gang, so a restart loses nothing and a running run is not reported gone.
