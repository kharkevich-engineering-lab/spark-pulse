# Architecture

## One rule

**The control plane coordinates; agents execute.**

Anything that lives on a node — a container, an image, a GPU reading, a model snapshot, a process — is reached by naming that node and sending the operation to its agent. Including when the node is the machine the control plane is installed on: by default this process runs an agent for itself and reaches it over loopback. A control plane run [control-only](../guide/topologies.md) has no machine of its own to act on.

That last part is not a detail. The previous boundary had a host argument that defaulted to empty meaning "local", and the contract test written to catch drift hardcoded a remote address — so the local branch was never exercised, and thirteen call sites queried the control node while claiming to reach a worker. There is no local branch left to go untested.

`tests/test_no_local_operations.py` is the ratchet, and it reads the source, because the property is *which module a call goes to*. `./scripts/check-agent-only.sh` runs it and prints what is still excused, with a reason for each.

The same rule runs one level down: the agent does not run shell text either. The pre-flight's and the doctor's node checks are typed operations the agent reads and judges itself (`CheckNode`, `Diagnose`); what needs root goes to the [helper](../reference/helper.md) through the agent.

## The request path

```mermaid
flowchart TD
  SPA["React SPA<br/>web/src"] --> API["lib/api.ts<br/>one fetch wrapper"]
  API --> R["FastAPI routers<br/>/api/*"]
  MCPC["MCP client"] --> MCPE["/mcp JSON-RPC"]
  MCPE -->|"in-process ASGI request"| R
  R --> T["tools/*<br/>the business logic"]
  T --> NS["node_service.service_for(node)"]
  NS --> AG["that node's agent"]
  T --> DB[("SQLAlchemy<br/>deployments · nodes · sessions")]
```

Routers are thin: they call `tools.<module>.<fn>()` and raise `HTTPException`. The MCP endpoint implements every tool as an in-process ASGI request against this app's own REST API, so MCP behaviour *is* REST behaviour rather than a second implementation that drifts, and no port is assumed.

## Real and simulated

`spark_pulse/tools/__init__.py` reads `SIMULATION_MODE` once at import and re-exports either the real module or its twin in `spark_pulse/mock/`. Every consumer goes through the package, so the switch applies everywhere at once.

Simulation is not a stub layer: each simulated node has *its own* in-memory Docker, so a peer that answers for the wrong node answers with the wrong containers, loudly. The whole e2e suite and every screenshot in these docs run against it.

## The pieces

| | |
|---|---|
| `tools/intent`, `tools/backends/` | What a run *is* (`RunIntent`) and how a backend realises it. `backends/docker/` runs it, one container per rank through each node's agent; `backends/kubernetes.py` only renders manifests. `tools/native_runtime` re-exports the Docker backend's names. |
| `tools/deploy_dispatch` | The one entry point routers, MCP, the reconciler and startup recovery call. |
| `tools/node_service` | Binds a service to one node. `service_for()` is the resolver, and has no local branch. |
| `agent/` (Rust) | One static binary per node. Executes commands, answers for the machine, installs and updates itself. |
| `helper/` (Rust) | The glibc helper: NVML, eBPF and the root actions, relayed by the agent. |
| `tools/reconciler`, `tools/run_state` | The thread that makes a recorded intent true, and the one reading of a run's phase. |
| `tools/preflight` | The three-way verdict before a deploy, from each node's `CheckNode`. |
| `agent/doctor.py`, `agent/doctor_checks/` | The doctor: a catalogue of checks read through the agent, repairs through the helper or SSH. |
| `tools/leadership` | The leader lease, in HA. |
| `tools/node_stats`, `tools/usage_history`, `tools/host_signals`, `tools/node_events` | Every node's live GPU, memory, disk and GPU processes; the last hour of its GPU and memory; its pressure series; its host events (Xid, stalls). |
| `tools/models`, `tools/hub_cache` | The model cache, its manifests and its verdicts. |
| `engines/` | Engine specs, the index and the registry. |
| `tools/oci_registry` | Recipe collections published as OCI artifacts. |

## The browser boundary

With `auth_enabled` false — the default — this API answers every caller, so the operator's own browser is the boundary. Two rules hold it, both enforced server-side:

- CORS uses an explicit origin list, never `*`. Starlette *reflects* the caller's origin when the wildcard is combined with credentials, which would make every page you visit a client of your control plane.
- A state-changing request carrying a foreign `Origin` is refused. A request with no `Origin` is a non-browser client — curl, MCP, the test client — and passes.

`tests/test_security_boundaries.py` is that contract.

Turning on OIDC adds a login and session cookies over the top; the origin rules stay.
