---
title: Architecture
description: The rule the code is built on, the path of a request, how simulation swaps the transport, and where each piece lives.
---

## One rule

**The control plane coordinates; agents execute.**

Anything that lives on a node is reached by naming that node and sending the operation to its agent: a container, an image, a GPU reading, a model snapshot, a process. That includes the machine the control plane is installed on. By default the control plane runs an agent for itself and reaches it over loopback, the way it reaches a peer. A [control-only](../guide/topologies.md) control plane has no machine of its own to act on.

`service_for(node)` has no local branch, so there is none to go untested. `tests/test_no_local_operations.py` reads the source of every module under `tools/` and fails when one reaches a machine without an agent. `./scripts/check-agent-only.sh` runs it and prints what is still excused, with a reason for each.

The rule runs one level down. The agent runs no shell text either. The pre-flight's and the doctor's node checks are typed operations the agent reads and judges itself (`CheckNode`, `Diagnose`), and what needs root goes through the agent to the [helper](../reference/helper.md).

## The request path

```mermaid
flowchart TD
  SPA["React app"] --> API["lib/api.ts"]
  API --> R["FastAPI routers<br/>/api/*"]
  MCPC["MCP client"] --> MCPE["/mcp"]
  MCPE -->|"in-process request"| R
  R --> T["tools/*<br/>business logic"]
  T --> NS["service_for(node)"]
  NS --> AG["that node's agent"]
  T --> DB[("database")]
```

Routers are thin: they call `tools.<module>.<fn>()` and raise `HTTPException`. The MCP endpoint makes each tool call as an in-process request against the app's own REST API, so MCP behavior is REST behavior and no port is assumed ([MCP](../reference/mcp.md)).

## Real and simulated

`spark_pulse/tools/__init__.py` reads `SIMULATION_MODE` once at import and re-exports either the real module or its twin in `spark_pulse/mock/`. Every consumer goes through the package, so the switch applies everywhere at once, and `tests/test_mock_contract.py` holds each twin to its original.

Simulation swaps the transport and keeps the logic. Each simulated node has its own in-memory Docker, so a call that reaches the wrong node answers with the wrong containers, loudly. The hardware a node reports comes from a profile in `spark_pulse/mock/profiles.py`. Every simulated node also has a connected agent, so the pages that read facts, the doctor and node stats show a healthy install. Simulation refuses to start on a PostgreSQL database. The end-to-end suite and the screenshots in these docs run against it ([Development](../development.md)).

## The pieces

| Where | What it does |
|---|---|
| `tools/intent`, `tools/backends/` | What a run is (`RunIntent`) and how a backend realizes it. `backends/docker/` starts one container per rank through each node's agent. `backends/kubernetes.py` renders manifests and runs nothing. |
| `tools/deploy_dispatch` | The one entry point for routers, MCP, the reconciler and startup recovery. |
| `tools/node_service` | Binds a service to one node. `service_for()` is the resolver. |
| `agent/` (Rust) | One static binary per node: runs commands, answers for the machine, installs and updates itself ([The node agent](agent.md)). |
| `helper/` (Rust) | The glibc helper: NVML, eBPF and the root actions, relayed by the agent. |
| `tools/reconciler`, `tools/run_state` | The loop that makes a recorded intent true, and the one reading of a run's phase ([Reconciliation](reconciliation.md)). |
| `tools/preflight` | The `ready`, `slow` or `blocked` verdict before a run, from each node's `CheckNode`. |
| `agent/doctor.py`, `agent/doctor_checks/` | The doctor: checks read through the agent, repairs through the helper or SSH. |
| `tools/leadership` | The leader lease in HA ([HA](control-plane-ha.md)). |
| `tools/node_stats`, `tools/usage_history`, `tools/host_signals`, `tools/node_events` | A node's live GPU, memory and disk; the history of its GPU and memory; its pressure series; its host events. |
| `tools/metric_history` | The points those two series and the engine metrics are kept in, for 30 days ([State](persistence.md#metric-history)). |
| `tools/models`, `tools/hub_cache` | The model cache, its manifests and its verdicts ([Model transfer](model-transfer.md)). |
| `engines/` | Engine specs, the index and the registry ([Engines](engines.md)). |
| `tools/oci_registry` | Recipe collections published as OCI artifacts. |

Which of these an agent calls on a node is in [what it uses](../guide/nodes.md#what-it-uses).

## The browser boundary

With sign-in off, the default, the API answers every caller, so the operator's browser is the boundary. Two rules hold it, enforced on the server:

- CORS uses an explicit list of origins, never `*`. Starlette reflects the caller's origin when the wildcard meets credentials, which would make every page you visit a client of your control plane.
- `CsrfMiddleware` refuses a state-changing request that carries a foreign `Origin`. A request with no `Origin` is not a browser (curl, MCP, the test client) and passes.

`tests/test_security_boundaries.py` is that contract. Sign-in adds a login and session cookies on top; the origin rules stay ([Authentication](../authentication.md)).
