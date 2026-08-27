# Pi Resource Supply Inventory — Phase E correction

This inventory records the corrected Phase E resource supply boundary. It is
based on the current source after `ee5de30`, not on the older Task 11 plan or
the superseded first acceptance description.

## Current facts

| Surface | Current behavior | Boundary |
| --- | --- | --- |
| Python selection | `select_resource_declarations()` emits the Workspace-root `AGENTS.md` only, plus explicit `skills/*/SKILL.md`, `prompts/`/`templates/`, and `append-prompts/`/`policies/` Markdown. Platform resources use the same fixed directories under the process-owned root. | There is no authoritative nested task cwd in this path, so no descendant `AGENTS.md` scan occurs. Root `append.md`, `append-prompt.md`, and `policy.md` are ordinary files and are not promoted. |
| Python manifest | `build_trusted_resource_manifest()` reads selected files, canonicalizes references, hashes bytes, enforces 128-entry/8 KiB-per-entry/32 KiB-total byte budgets and 2,048-per-resource/8,192-total admission budgets, rejects traversal, symlink escape, executable and credential-shaped resources, and sorts deterministically. | It validates declarations; it does not discover or populate missing declarations. Admission charges the exact UTF-8 byte count as a provider-independent token upper bound. |
| Python authority | `pi_adapter_facts.resources` is compiled during session lifecycle refresh and rebuilt by `PiRuntimeProvider` at turn/recovery boundaries. | Caller-supplied roots/digests are not trusted; platform roots are constructor authority only. |
| Node loader | `PlatformResourceLoader` revalidates the manifest, reads explicit paths, invokes Pi SDK `loadSkills`, `DefaultResourceLoader` template parsing, context-file override, and append-prompt assembly. | It does not discover Workspace/default directories; extensions/provider registrations/themes are empty; skills are prompt-only. |
| Digest/recovery | Manifest digest is persisted in private runtime/session state; recovery rebuilds the manifest and rejects a changed digest as manual review. | Resource bytes are not persisted in Node or public frames. |
| Durable/public hygiene | Durable marker/journal omits private roots; public Workbench receives bounded runtime facts only. | No full resource text, provider credential, secret, or absolute path may cross the public boundary. |

## Initial E0 red tests

The original E0 population contract was intentionally red at the Phase E
baseline. The tests use real temporary files and the lifecycle/manifest seams;
they do not mock the Pi SDK or assert implementation text:

- a Workspace-root `AGENTS.md` is selected while nested `AGENTS.md` files are
  not selected without an authoritative nested task cwd;
- explicitly enabled declarative project skills are populated as `skill`
  resources while executable/extension directories remain undiscovered;
- explicitly configured append-policy directories are populated through the
  same manifest, while ordinary Workspace-root policy filenames are ignored.

The first red reason is that the current lifecycle population method returns a
single root `AGENTS.md` declaration and has no controlled source for the other
resource kinds. E1 made Python selection explicit and bounded before the
existing manifest/loader was extended further.

## Frozen E0 boundaries

Phase E does not change `agent.client.v2`, the private runtime transport, model
grants, the Gateway, the public projection, dependency or lock files, Phase D's
grep seam blocker, or Task 16D's `WAIVED / DEFERRED — NOT PASS` status. Memory
injection (Phase F) and headless hosting (Phase G) are out of scope.

## E1–E4 final facts and independent correction

The Phase E implementation keeps Python as the only resource-selection and
ownership authority. It populates the existing `platform.resource-manifest.v1`
facts; it does not add a loader or transport:

| Kind | Workspace source | Platform source | Precedence |
| --- | --- | --- | --- |
| `context` | Workspace-root `AGENTS.md` only | fixed `context/` files under the process-owned root | workspace `0`, platform `100 + fixed offset` |
| `skill` | immediate `skills/*/SKILL.md` declarations | fixed platform `skills/*/SKILL.md` | `10000` / `10100` |
| `template` | immediate `prompts/` and `templates/` Markdown files | same fixed directories under the process-owned root | `20000` / `20100` |
| `append_prompt` | fixed `append-prompts/` and `policies/` directories | fixed `append-prompts/` and `policies/` directories under the process-owned root | `30000` / `30100` |

Selection is deterministic by precedence, trust origin, kind, and UTF-8
canonical reference. Workspace selection does not recursively scan the tree;
only the root context file and the named direct resource directories are
enumerated. Explicit directory entries never follow symlink/reparse paths,
and hidden/credential/executable references fail closed. The manifest admits
at most 128 entries, 8 KiB per resource, and 32 KiB total; token admission
charges the exact UTF-8 byte count with 2,048 tokens per resource and 8,192
tokens total. SHA-256 resource and aggregate digests are computed from the
canonical manifest payload; caller-supplied digests, sizes, roots, secrets,
executable resources, unknown fields, and unsupported versions fail closed.

The independent review found three boundary errors in the first Phase E
implementation: recursive descendant `AGENTS.md` discovery without an
authoritative task cwd, `ceil(bytes / 4)` as an unsafe token estimate, and
automatic promotion of root `append.md`, `append-prompt.md`, and `policy.md`.
Commit `ee5de30` removes the recursive walk and root filename promotion, keeps
the product budgets at 2,048/8,192, and synchronizes Python/TypeScript
admission to the UTF-8 byte-count upper bound. The new red tests first failed
on all three behaviors (`55 passed, 1 skipped, 4 failed`); the focused Python
suite then passed `59 passed, 1 skipped`, and the Node resource suite passed
`9/9` after the correction.

Python resolves Workspace ownership, selects declarations, reads bytes,
resolves canonical paths, applies precedence and budgets, computes digests, and
owns durable recovery facts. Node consumes only the verified manifest and
re-reads the same bytes immediately before invoking Pi's public `loadSkills`,
`DefaultResourceLoader`, context override, native prompt assembly, and append
prompt path. The authenticated Worker frame carries the verified descriptors
and roots; the journal marker and diagnostic summary are aggregate-only. Node
does not scan a Workspace or grant extensions/providers.

An admitted turn and its retry/reconnect/worker restart reuse persisted
declarations and the same manifest digest; a changed byte or precedence image
fails recovery with manual review, including when a restarted provider tries
to rebuild an admitted turn. A new turn refreshes facts through the Python
lifecycle. The root consistency check rejects a `project_path` versus
`metadata.workspace.path` mismatch, and two Workspace roots produce distinct
digests without cross-scope private roots in safe projections. Snapshot/journal
restore correlation remains digest-bound; Python remains the durable writer.

The loader's bounded diagnostic summary exposes only resource count, kind
counts, aggregate bytes, and aggregate digest. Full resource text, absolute
paths, private roots/provenance, secrets, and runtime credentials remain out of
public frames, journal markers, and diagnostic summaries. Python-owned session
metadata retains bounded relative declarations as private recovery authority;
it is not projected to public frames or logs. Phase D remains
`PARTIAL` at the native grep seam; Task 16D remains `WAIVED / DEFERRED — NOT
PASS`; Phase F–I were not entered.
