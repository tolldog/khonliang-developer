# khonliang ecosystem — true-north charter

Decisional artifact: what the platform is, what it isn't, how it grows, and how new feature requests are triaged against scope.

Reassess after every 2-3 shipped milestones, or when a new FR surfaces a question this charter doesn't answer.

## Charter (one paragraph)

The khonliang ecosystem is a small, personally-maintained, local-first LLM engineering platform. It optimizes for **token economy** — every skill is designed so Claude-driven workflows fit inside subscription quota with headroom; **cross-vendor review** — no LLM-authored change lands without review by a *different* LLM, because same-model self-review doesn't count; **local-first inference** — Ollama on the primary host is the hot path, external APIs are reserved for benchmarks and reference ceilings; **elegant correctness** — "elegantly correct" is the target, not "fastest to ship." It explicitly is **not**: a productized LLM platform, a team tool, a general-purpose agent framework, or a data-pipeline host. Feature growth comes from two legitimate channels, equally weighted — user roadmap direction, and dogfooding-friction-driven primitives (the "LLM suggests unmapped primitives; evaluator promotes accepted ones" pattern). Scope is defended by a lightweight rubric at FR intake and by a three-tier architecture that keeps reference consumers out of platform code.

## Three architecture tiers

### Tier 1 — Core platform

- **Fabric — `khonliang-bus`**: service registry, routing, request/reply, pub/sub, sessions, agent process lifecycle, and MCP adapter. May forward artifact payloads and references; does not own or retain artifact rows.
- **Storage — `khonliang-store`** (`store-primary`): sole authority for all artifacts and documents, including transient outputs. Owns their lifecycle (including retention, TTL sweeping, and cleanup), viewer, and storage self-optimization based on usage and resource constraints. Bus artifact storage predates Store and is a migration path, not a second backend.
- **Inference runtime — `khonliang-dispatcher`** (`dispatcher-primary`): model execution and in-process scheduling. `khonliang-scheduler` is archived Go prior art, not part of the live runtime.
- **Workflow agents**: `khonliang-reviewer` (cross-vendor review), `khonliang-developer` (development lifecycle), `khonliang-researcher` (source ingestion and distillation), `khonliang-librarian` (federated discovery, taxonomy, classification, and promotion of investigations into the library).
- **Libraries**: `ollama-khonliang` (core `khonliang` package), `khonliang-bus-lib` (agent and fabric contracts), `khonliang-dispatcher-lib` (deadline-aware inference client), `khonliang-reviewer-lib` (shared review contracts and primitives), `khonliang-researcher-lib` (shared research primitives), and `khonliang-librarian-lib` (transport-free owner-side index-card contracts and catalogs).

Platform code. Changes here ripple everywhere. Maximum-scrutiny review.

Ownership provenance: user decision, 2026-11-27; audits XC-01, RT-01, and
FAB-05. See [Functional Boundaries](../docs/ecosystem-functional-boundaries.md)
for the repository map and migration boundary.

### Tier 2 — Extensions

Same ecosystem, same contracts, new capability fitting an existing agent's charter or a clearly-scoped new agent. Must share platform contracts (Skill dataclass, bus transport, library types) — never fork them.

- **`khonliang-benchmark`**: bus-native evaluation tooling for inference quality and speed across engines; owns the benchmark result envelope, not production inference routing.
- **`khonliang-deploy`**: standalone, manifest-driven operator tooling for agent deployment and fleet bootstrap; not a bus agent.

Example patterns:

- New skills on existing agents (a topic-in-context brief generator, a severity-floor filter).
- A future sibling agent with a distinct role, such as calibration.

### Tier 3 — Reference consumers

Private sibling apps built **on** the platform. They depend on platform primitives; their domain logic never migrates up.

**Rule**: must not back-contaminate platform APIs with consumer-specific shapes. These are dogfooding targets — friction they surface is captured as *platform-generic* FRs, not consumer-specific ones. The tier boundary is the firewall.

## Capability map

The live registry is the source of truth for agent and skill counts. On the
target bus, use `bus_services` for registered agents and their status and
`bus_skills` (optionally filtered by `agent_id`) for skill inventory. Counts
describe that deployment, not the charter
(`khonliang-bus/bus/mcp_adapter.py:292–304,812–827`; audit XC-02).

### Overlaps + gaps

**Intentional overlaps** — acceptable:

- `health_check` per agent (agent-hygiene tier).
- Per-agent guide skills (each agent explains its own conventions).

**Concerning overlaps** — worth a cleanup FR when they next drift:

- `coding_guide` (researcher) vs `developer_guide` (developer) — two "how to code in this ecosystem" sources of truth. Cache-invalidation problem.
- `synergize` deprecated on researcher — remove in a future cleanup FR once no callers remain.

**Gaps** — candidate FRs when each need concretizes:

- No cross-agent skill-discovery / capability-negotiation API.
- No streaming / progress-event mechanism for long skills (related to the MCP timeout work but separate concern).
- No persistent cross-agent memory surface (memory is Claude-side; agents have independent SQLite stores).

## Parallelism axis (concurrency, not role)

Distinct from the agent-role axis. Mechanisms in use:

- **Multi-agent bus** — registered agents run concurrently; use the live registry for the active set.
- **Git worktrees** per branch — `git worktree add` for concurrent branches in one repo; not stash+switch.
- **Multi-repo** — ecosystem repositories are independent checkout surfaces.
- **Split-iTerm / parallel-Claude** — two Claude sessions, one per repo, sharing state only via memory + bus.
- **Subagent dispatch** — the primary Claude session coordinates multiple parallel implementation agents.

What "defined cleanly at the start" requires:

- **FR boundaries**: two in-flight FRs mustn't touch the same files. Extend the "single-concern PR" rule to "single-concern FR sets."
- **Repo boundaries**: platform-vs-consumer AND agent-vs-agent splits are already enforced by the repo layout.
- **Worktree boundaries**: orthogonal work in one repo goes to its own worktree.
- **Bus-routed state vs session state**: anything two sessions need to coordinate on flows through bus / memory / FR store — never through conversation context.

## Provenance channels (both valid)

1. **User-driven** — roadmap direction, explicit asks, milestone sequencing.
2. **Dogfooding-friction-driven** — Claude hits a friction point in daily use, surfaces a proposal, human evaluates, accepted proposals land as FRs.

Don't reflexively de-prioritize channel 2. Several load-bearing primitives (usage tracking, health-check adoption, version helpers) came from friction provenance. The rubric treats both channels equally; only the evaluation step differs — friction FRs benefit from a "could this be expressed as composition of existing skills?" sanity-check.

## Hardware-fit axis

Model-selection routing has to respect host VRAM. Practical tiers on the primary host:

| Tier | Model size | Fits VRAM | Practical |
|---|---|---|---|
| Fast | 7-8B | yes | yes — hot path |
| Mid | 12-16B | yes | yes — quality tier |
| Large | 31-32B+ | no (CPU offload) | escalation only |

Rule-table routing must separate "model is good" from "model is practical on this host." Hardware upgrades should unlock new tiers via config edits, not refactors — wire the fit axis in from the start.

## FR triage rubric (5 yes/no questions at intake)

Apply to every FR before it lands in the live store:

1. **Does it fit an existing agent's charter?** (Yes → proceed. No → new role — red flag. New roles need explicit architectural buy-in.)
2. **Is it platform-generic or consumer-specific?** (Platform-generic → proceed. Consumer-specific → redirect to the consumer repo, not the platform.)
3. **Is it expressible as a composition of two existing skills?** (Yes → document the composition pattern instead of adding surface. No → proceed.)
4. **Does it pay for itself in token economy?** (Yes → proceed. No → justify why it's still worth the surface; default is rejection.)
5. **Is provenance recorded?** (User-driven or dogfooding-friction — both fine; what matters is that it's tagged. Unrecorded provenance = amend before promote.)

**FRs that fail more than one question go to a `proposals/` holding area** (this directory), not `promote_fr`. They can mature there until they either pass or get dropped.

## When to consult this

- Before filing a new FR: apply the rubric.
- Before creating a new repo or a new agent: check against the tier rules.
- Before promoting a dogfooding-friction observation: confirm channel 2 provenance is recorded.
- When a new hardware-tier comes online: update the hardware-fit table.
- When a consumer-specific pattern keeps almost-but-not-quite fitting the platform: don't bend the platform — the tier boundary is working as designed.
