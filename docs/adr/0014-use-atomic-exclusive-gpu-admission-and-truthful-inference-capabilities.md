# ADR-0014: Use Atomic Exclusive GPU Admission and Truthful Inference Capabilities

- Status: Accepted
- Date: 2026-08-01

## Context

The local desktop runtime coordinates training and inference across separate processes. A JSON lease currently expresses mutual exclusion, but claim is a read-then-replace sequence and therefore is not an atomic inter-process decision. Separately, the inference service advertises universal batch support even though batch generation is optional and several backends deliberately raise `NotImplementedError`.

The target user is an independent developer on a consumer GPU, commonly with 4–8 GB VRAM. Operational simplicity and failure clarity matter more than maximizing concurrent GPU occupancy.

## Decision

1. Training and inference remain mutually exclusive on each logical consumer GPU by default.
2. Lease claim, renewal, and release become atomic cross-process transactions.
3. Lease records are versioned and include device plus memory-admission facts when known. These facts are diagnostic and future-facing; they do not enable concurrent workloads.
4. Unknown global VRAM never relaxes admission. Per-process CUDA allocation is not treated as global free capacity.
5. Inference capabilities are explicit backend facts. Optional methods or `hasattr` do not prove support.
6. Non-stream inference receives a configured whole-request deadline and stable timeout response. Streaming retains bounded idle/read semantics.
7. Model reference release does not unload a cached model; LRU, explicit unload, and shutdown retain that responsibility.

## Alternatives considered

### Keep the JSON lease unchanged

Rejected because atomic file replacement protects writes, not the read-check-write decision. Two processes can both observe an empty lease and both proceed.

### Add concurrent VRAM budgeting now

Rejected for this phase. Reliable global budgeting needs device-wide measurements, backend-specific reservation estimates, fragmentation headroom, and preemption semantics. On low-memory cards, incorrect sharing is worse than conservative exclusivity.

### Infer batch support from method presence

Rejected because the base class exposes batch methods that intentionally raise `NotImplementedError`.

## Consequences

- Consumer GPU utilization may be conservative, but OOM behavior becomes predictable and diagnosable.
- A future multi-GPU or fractional scheduler can replace the admission adapter without changing training/inference call semantics.
- Capability clients can rely on reported batch support.
- Timeout failures become bounded and references are released deterministically.
