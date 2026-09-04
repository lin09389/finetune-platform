/**
 * Frozen native→Gateway tool-name contract (Phase D golden).
 *
 * Zero-import data module: the private protocol validator and the
 * native-tool adapter share it without pulling SDK types or runtime
 * dependencies. Pinned cross-language by
 * server/tests/test_pi_native_tool_name_ownership.py,
 * scripts/check_pi_sdk_architecture.py, and the NATIVE_MODEL_FACING_TOOL_NAMES
 * mirror in server/agent_runtime/contracts.py. Editing it requires a
 * conscious version bump on every side.
 */

/** Versioned identity of the frozen native-name contract. */
export const NATIVE_TOOL_NAME_SCHEMA_VERSION = "platform.native-tool-names.v1" as const;

export type NativeToolFamily = "read" | "ls" | "find" | "write" | "edit" | "bash";

/**
 * Explicit, immutable, versioned native→Gateway mapping. This is a data
 * contract for NEW sessions — never a legacy-state alias. `grep` is absent:
 * its pinned-SDK operations seam cannot delegate the search (SDK operations
 * seam is incomplete). Grep is intentionally Python Gateway (see
 * grep-python-gateway-architecture-decision.md).
 */
export const NATIVE_TOOL_GATEWAY_NAMES: Readonly<Record<NativeToolFamily, string>> = Object.freeze({
  read: "workspace.read_file",
  ls: "workspace.ls",
  find: "workspace.glob",
  write: "workspace.write_file",
  edit: "workspace.edit_file",
  bash: "workspace.execute",
});
