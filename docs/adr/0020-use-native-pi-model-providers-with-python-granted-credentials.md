# ADR-0020: Use native Pi model providers with Python-granted credentials

Status: Accepted (Task 16F, 2026-08-16)
Supersedes: the model-broker clauses of ADR-0017 (provider/model sampling
through the Python Model Broker; provider credentials never crossing into
the Pi worker). ADR-0017's session/journal authority and transport decisions
stand unchanged. ADR-0019's model-frame clauses are narrowed to the dormant
broker path.

## Context

ADR-0017 routed every Pi model sample through the Python Model Broker
(`model.sample` → Python executes the provider call → `model.delta` /
`model.completion` frames back) so provider credentials never entered the
Electron utility process. That decision carried real costs, paid repeatedly:
the post-settle maintenance seam defects fixed in Task 16C, the per-command
operation-id staleness fixed during its review, and a standing requirement
that every product acceptance fake the entire broker frame protocol.

The Pi SDK's public seam (`createAgentSessionFromServices({ services:
{ modelRuntime } })`) accepts any `ModelRuntime`, and
`ModelRuntime.registerProvider(id, config)` is a data-only configuration form
(baseUrl + apiKey + api + model catalog) that is entirely distinct from the
executable provider loaders (`.pi/extensions` JS calling
`pi.registerProvider`) the architecture forbids.

## Decision

1. The coding-agent host builds a **native `ModelRuntime`** from a
   session-scoped **model grant**: `ModelRuntime.create({ credentials:
   in-memory store, modelsPath: null, allowModelNetwork: false })` plus a
   data-form `registerProvider`. Model calls execute in the utility process
   through the published provider implementations.
2. Python stays the **credential authority** (model center / inference
   service settings). It grants one credential per session over the private
   authenticated loopback WebSocket as a new `model.grant` frame, sent before
   `runtime.start_turn` / `runtime.restore` and re-sent on reconnect. The
   frame is the single narrow exemption to the secret-free wire invariant:
   both protocol layers validate its exact shape so the `api_key` can exist
   in exactly one position.
3. The grant lives in **memory only**. The worker never writes it to disk,
   never reads `auth.json` / `models.json`, never reads credential
   environment variables (`PI_RUNTIME_ENV_FORBIDDEN` stays), and never logs
   it. The renderer still never sees any credential (PI004 unchanged).
4. Local models register as native openai-completions providers pointed at
   the platform inference service (`{inference_service_url}/v1`, internal key
   granted), preserving training/inference GPU lease coordination. Local
   execution requires `inference_execution_mode=service`; other modes fail
   closed.
5. `model.sample` / `model.delta` / `model.completion` and the Python
   ModelBroker stay **dormant**, not deleted: the rollback path exists until
   a later task removes them.
6. Context hygiene (host-path sanitization and the frozen inline byte
   budget) is preserved by wrapping both `stream` and `streamSimple` dispatch
   entries of the native runtime; failures set `modelBoundaryError` so the
   turn still fails closed.

## Consequences

- Positive: model traffic follows the SDK's own provider path (the reason
  this ADR exists); the 16C maintenance-seam defect class is structurally
  eliminated (no runner round-trip); product tests exercise real HTTP
  provider calls against a local OpenAI-compatible endpoint instead of
  faking broker frames; usage reaches the journal from provider responses.
- Negative: the provider API key enters the utility process memory
  (accepted trade — bounded to one session grant, in-memory, never logged);
  crash recovery loses per-request `model.requested` journal rows and relies
  on session-state snapshots plus turn terminal replay; outbound provider
  HTTP may need proxy configuration that the scrubbed worker environment
  does not yet carry (follow-up if required).
- Guardrails: PI007 now forbids provider registration outside
  `native-model-runtime.ts`, and enforces stricter hygiene on that module
  (no filesystem, no logging, no persistence). The executable-loader,
  local-operations, JSONL-authority, and auth/models-file clauses are
  unchanged. The secret-free frame invariant is enforced for every frame
  type except the strictly validated `model.grant`.
