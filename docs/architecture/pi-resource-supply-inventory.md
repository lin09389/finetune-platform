# Pi Resource Supply Inventory — Phase E E0

This inventory records the resource supply boundary at the start of Phase E.
It is based on the current source at `cc9f14b`, not on the older Task 11 plan.

## Current facts

| Surface | Current behavior | Boundary |
| --- | --- | --- |
| Python selection | `SessionLifecycleService._pi_workspace_resource_declarations()` emits only a workspace-root `AGENTS.md` declaration when that file exists. | No hierarchy, skills, templates, append-prompt policy, or platform population is selected. |
| Python manifest | `build_trusted_resource_manifest()` reads selected files, canonicalizes references, hashes bytes, enforces 128-entry/8 KiB-per-entry/32 KiB-total budgets, rejects traversal, symlink escape, executable and credential-shaped resources, and sorts deterministically. | It validates declarations; it does not discover or populate missing declarations. |
| Python authority | `pi_adapter_facts.resources` is compiled during session lifecycle refresh and rebuilt by `PiRuntimeProvider` at turn/recovery boundaries. | Caller-supplied roots/digests are not trusted; platform roots are constructor authority only. |
| Node loader | `PlatformResourceLoader` revalidates the manifest, reads explicit paths, invokes Pi SDK `loadSkills`, `DefaultResourceLoader` template parsing, context-file override, and append-prompt assembly. | It does not discover Workspace/default directories; extensions/provider registrations/themes are empty; skills are prompt-only. |
| Digest/recovery | Manifest digest is persisted in private runtime/session state; recovery rebuilds the manifest and rejects a changed digest as manual review. | Resource bytes are not persisted in Node or public frames. |
| Durable/public hygiene | Durable marker/journal omits private roots; public Workbench receives bounded runtime facts only. | No full resource text, provider credential, secret, or absolute path may cross the public boundary. |

## E0 red tests

The Phase E population contract is intentionally red at this baseline. The
tests use real temporary files and the lifecycle/manifest seams; they do not
mock the Pi SDK or assert implementation text:

- a Workspace hierarchy includes the root and nested `AGENTS.md` files in
  deterministic precedence order;
- explicitly enabled declarative project skills are populated as `skill`
  resources while executable/extension directories remain undiscovered;
- explicitly configured platform context, template, and append-prompt policy
  resources are populated through the same manifest.

The first red reason is that the current lifecycle population method returns a
single root `AGENTS.md` declaration and has no controlled source for the other
resource kinds. E1 will make Python selection explicit and bounded before the
existing manifest/loader is extended further.

## Frozen E0 boundaries

Phase E does not change `agent.client.v2`, the private runtime transport, model
grants, the Gateway, the public projection, dependency or lock files, Phase D's
grep seam blocker, or Task 16D's `WAIVED / DEFERRED — NOT PASS` status. Memory
injection (Phase F) and headless hosting (Phase G) are out of scope.

## E1–E4 final facts

The Phase E implementation keeps Python as the only resource-selection and
ownership authority. It populates the existing `platform.resource-manifest.v1`
facts; it does not add a loader or transport:

| Kind | Workspace source | Platform source | Precedence |
| --- | --- | --- | --- |
| `context` | bounded `AGENTS.md` hierarchy | fixed `AGENTS.md`/`context/` files | workspace `0 + depth`, platform `100 + fixed offset` |
| `skill` | immediate `skills/*/SKILL.md` declarations | fixed platform `skills/*/SKILL.md` | `10000` / `10100` |
| `template` | immediate `prompts/` and `templates/` Markdown files | same fixed directories under the process-owned root | `20000` / `20100` |
| `append_prompt` | root `append.md`, `append-prompt.md`, `policy.md`, plus fixed append-policy directories | same fixed names under the process-owned root | `30000` / `30100` |

Selection is deterministic by precedence, trust origin, kind, and UTF-8
canonical reference. Discovery never follows symlink/reparse entries, skips
generated/hidden directories, and is bounded to 8 levels and 512 directories.
The manifest admits at most 128 entries, 8 KiB per resource, and 32 KiB total;
the deterministic admission estimate is `ceil(bytes / 4)` with 2,048 tokens per
resource and 8,192 tokens total. SHA-256 resource and aggregate digests are
computed from the canonical manifest payload; caller-supplied digests, sizes,
roots, secrets, executable resources, unknown fields, and unsupported versions
fail closed.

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
