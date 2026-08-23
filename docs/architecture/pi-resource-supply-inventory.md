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
