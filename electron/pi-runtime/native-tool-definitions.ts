/**
 * Phase D narrow native-tool adapter.
 *
 * This is the ONLY production module allowed to reference the pinned SDK's
 * native tool factories (`@earendil-works/pi-coding-agent@0.83.0`). Every
 * operations method routes through the PlatformToolOperations Gateway
 * transport (agent.pi.runtime.v1 tool.invoke → Python PiToolBridge → the
 * Canonical Tool Gateway); nothing here touches node:fs, child_process, a
 * shell, rg, or fd. The factories own the model-facing name, schema,
 * description, truncation, and diff behavior; Python keeps Workspace
 * authorization, path validation, approval, the mutation ledger, audit, and
 * every real file/Git/command effect.
 *
 * The native grep factory is intentionally absent: its operations seam
 * cannot cover the search itself (see
 * docs/architecture/pi-native-tool-factory-contract.md — BLOCKED BY PINNED
 * SDK OPERATIONS SEAM), so `workspace.grep` stays projection-driven.
 */

import { AsyncLocalStorage } from "node:async_hooks";
import type { ToolDefinition } from "@earendil-works/pi-coding-agent";
import type { GatewayToolOutcome } from "./platform-tool-operations";
import {
  NATIVE_TOOL_GATEWAY_NAMES,
  type NativeToolFamily,
} from "./native-tool-names";
import { JsonObject } from "./protocol";

export {
  NATIVE_TOOL_GATEWAY_NAMES,
  NATIVE_TOOL_NAME_SCHEMA_VERSION,
} from "./native-tool-names";
export type { NativeToolFamily } from "./native-tool-names";

/**
 * Families actually migrated to native definitions, in D3 migration order.
 * Each family is enabled by its own reviewed commit; while this list is
 * empty the host behavior is byte-identical to the pre-Phase-D projection
 * path. grep is never a member (blocked by the pinned SDK operations seam).
 */
export const MIGRATED_NATIVE_FAMILIES: readonly NativeToolFamily[] = Object.freeze(["read", "ls", "find", "write", "edit", "bash"]);

/** Model-facing names of the legacy canonical tools for migrated families. */
export function migratedLegacyToolNames(): ReadonlySet<string> {
  return new Set(MIGRATED_NATIVE_FAMILIES.map((family) => NATIVE_TOOL_GATEWAY_NAMES[family]));
}

/** The model-facing name for a canonical tool, or undefined when unmigrated. */
export function nativeModelFacingName(canonicalName: string): string | undefined {
  if (!MIGRATED_NATIVE_FAMILIES.some((family) => NATIVE_TOOL_GATEWAY_NAMES[family] === canonicalName)) {
    return undefined;
  }
  return (Object.keys(NATIVE_TOOL_GATEWAY_NAMES) as NativeToolFamily[])
    .find((family) => NATIVE_TOOL_GATEWAY_NAMES[family] === canonicalName);
}

/** The virtual Workspace root the Pi session and the Gateway share. */
const VIRTUAL_WORKSPACE_ROOT = "/workspace";
const GATEWAY_WORKSPACE_PREFIX = "/workspace/";

/**
 * Convert one factory-resolved absolute virtual path into the strict
 * `/workspace/...` Gateway path form.
 *
 * The pinned SDK resolves virtual paths through node:path, so on Windows an
 * absolute virtual path arrives as `C:\workspace\...` (current drive +
 * backslashes). Only that exact decoration is accepted: Windows drive roots
 * outside the virtual root, UNC paths, traversal or dot segments, double
 * separators, and NUL bytes all fail closed before any Gateway call.
 */
export function toGatewayVirtualPath(absoluteVirtualPath: string): string {
  if (typeof absoluteVirtualPath !== "string" || absoluteVirtualPath.length === 0) {
    throw new Error("native tool path is empty");
  }
  if (absoluteVirtualPath.includes("\0")) {
    throw new Error("native tool path contains a NUL byte");
  }
  const withoutDrive = absoluteVirtualPath.replace(/^[A-Za-z]:/, "");
  const normalized = withoutDrive.replace(/\\/g, "/");
  if (normalized === VIRTUAL_WORKSPACE_ROOT) return GATEWAY_WORKSPACE_PREFIX;
  if (!normalized.startsWith(GATEWAY_WORKSPACE_PREFIX)) {
    throw new Error("native tool path escapes the virtual Workspace");
  }
  const segments = normalized.slice(GATEWAY_WORKSPACE_PREFIX.length).split("/");
  if (segments.some((segment) => segment === "" || segment === "." || segment === "..")) {
    throw new Error("native tool path contains an unsafe segment");
  }
  return normalized;
}

/** Gateway transport the native operations delegate through. */
export interface NativeGatewayDispatch {
  invoke(
    canonicalName: string,
    args: JsonObject,
    signal?: AbortSignal,
    options?: { readonly platformInternal?: boolean; readonly toolCallId?: string },
  ): Promise<GatewayToolOutcome>;
}

export interface NativeToolDefinitionsOptions {
  readonly dispatch: NativeGatewayDispatch;
  /** Canonical names projected for this session; unmapped families stay projection-driven. */
  readonly projectionTools: readonly string[];
}

/**
 * The SDK gives the model tool-call id only to ToolDefinition.execute().
 * Operations are deliberately a smaller, id-free SDK seam, so carry that
 * identity through the async call graph instead of a process-global mutable
 * field. AsyncLocalStorage keeps concurrent or nested tool executions
 * isolated, including while an operation awaits the Gateway.
 */
const nativeToolCallContext = new AsyncLocalStorage<string>();

function invokeGateway(
  dispatch: NativeGatewayDispatch,
  canonicalName: string,
  args: JsonObject,
  signal?: AbortSignal,
  options?: { readonly platformInternal?: boolean },
): Promise<GatewayToolOutcome> {
  const platformInternal = options?.platformInternal === true;
  const toolCallId = platformInternal ? undefined : nativeToolCallContext.getStore();
  return dispatch.invoke(canonicalName, args, signal, {
    ...(platformInternal ? { platformInternal: true } : {}),
    ...(toolCallId === undefined ? {} : { toolCallId }),
  });
}

function bindToolCallContext(definition: ToolDefinition): ToolDefinition {
  return {
    ...definition,
    execute: (toolCallId, params, signal, onUpdate, context) =>
      nativeToolCallContext.run(toolCallId, () => definition.execute(toolCallId, params, signal, onUpdate, context)),
  } as ToolDefinition;
}

function asRecord(value: unknown): Record<string, unknown> | undefined {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? value as Record<string, unknown>
    : undefined;
}

function gatewayError(code: string, message: string): Error {
  return new Error(`${code}: ${message}`);
}

/**
 * Read one Workspace file through `workspace.read_file`.
 *
 * The Gateway answers with the first 100,000 lines (its hard limit); when
 * even that exceeds the 64KB inline transport budget it falls back to a
 * managed result_ref, which is paged back through `workspace.read_result`
 * and reassembled into the exact stored envelope. Any other shape fails
 * closed instead of fabricating content.
 */
async function readWorkspaceFile(
  dispatch: NativeGatewayDispatch,
  gatewayPath: string,
  signal?: AbortSignal,
): Promise<Buffer> {
  const outcome = await invokeGateway(
    dispatch,
    "workspace.read_file",
    { file_path: gatewayPath, offset: 0, limit: 100_000 },
    signal,
  );
  if (outcome.status === "error") throw gatewayError(outcome.code, outcome.message);
  const output = asRecord(outcome.output);
  if (typeof output?.content === "string") return Buffer.from(output.content, "utf8");
  const ref = asRecord(outcome.resultRef) ?? asRecord(asRecord(outcome.output)?.result_ref);
  const refId = typeof ref?.ref_id === "string" ? ref.ref_id : undefined;
  if (!refId) throw new Error("the Workspace read returned neither content nor a managed result");
  let stored = "";
  let offset = 0;
  // Byte-page the managed artifact exactly like the platform reader. The
  // reader is adapter-internal platform machinery (platformInternal): it
  // reassembles what the Gateway already returned by reference and must not
  // depend on the turn's projection listing the reader.
  for (;;) {
    const page = await invokeGateway(
      dispatch,
      "workspace.read_result",
      { ref_id: refId, offset, limit: 32_000 },
      signal,
      { platformInternal: true },
    );
    if (page.status === "error") throw gatewayError(page.code, page.message);
    const pageOutput = asRecord(page.output);
    const chunk = typeof pageOutput?.content === "string" ? pageOutput.content : "";
    stored += chunk;
    if (pageOutput?.eof === true || chunk === "") break;
    const next = typeof pageOutput?.next_offset === "number" ? pageOutput.next_offset : offset + chunk.length;
    if (next <= offset) break;
    offset = next;
  }
  try {
    const envelope = asRecord(JSON.parse(stored));
    if (typeof envelope?.content === "string") return Buffer.from(envelope.content, "utf8");
  } catch (_error) {
    // fall through to the fail-closed error below
  }
  throw new Error("the Workspace managed result could not be reassembled");
}

/** Probe readability (native `access`) with a one-line Gateway read. */
async function probeReadable(dispatch: NativeGatewayDispatch, gatewayPath: string): Promise<void> {
  const outcome = await invokeGateway(
    dispatch,
    "workspace.read_file",
    { file_path: gatewayPath, offset: 0, limit: 1 },
  );
  if (outcome.status === "error") throw gatewayError(outcome.code, outcome.message);
}

async function listDirectory(dispatch: NativeGatewayDispatch, gatewayPath: string): Promise<string[]> {
  const outcome = await invokeGateway(dispatch, "workspace.ls", { path: gatewayPath });
  if (outcome.status === "error") throw gatewayError(outcome.code, outcome.message);
  const entries = asRecord(outcome.output)?.entries;
  return Array.isArray(entries) ? entries.map((item) => String(item)) : [];
}

function createReadOperations(dispatch: NativeGatewayDispatch) {
  return {
    access: (absolutePath: string) => probeReadable(dispatch, toGatewayVirtualPath(absolutePath)),
    readFile: (absolutePath: string) => readWorkspaceFile(dispatch, toGatewayVirtualPath(absolutePath)),
  };
}

function createLsOperations(dispatch: NativeGatewayDispatch) {
  return {
    exists: async (absolutePath: string): Promise<boolean> => {
      // Path validation happens before the try so an escape attempt
      // propagates its fail-closed error instead of looking like a missing
      // path.
      const gatewayPath = toGatewayVirtualPath(absolutePath);
      try {
        await listDirectory(dispatch, gatewayPath);
        return true;
      } catch (_error) {
        return false;
      }
    },
    stat: async (absolutePath: string): Promise<{ isDirectory: () => boolean }> => {
      const gatewayPath = toGatewayVirtualPath(absolutePath);
      if (gatewayPath === GATEWAY_WORKSPACE_PREFIX) {
        return { isDirectory: () => true };
      }
      // The Gateway ls returns bare names, so file-ness is detected through
      // the glob handler's files-only semantics (matches are
      // workspace-root-relative): anything that is not a file is presented
      // as a directory. One bounded probe per stat call — the native entry
      // cap bounds the worst case.
      const relative = gatewayPath.slice(GATEWAY_WORKSPACE_PREFIX.length);
      const slash = relative.lastIndexOf("/");
      const parent = slash < 0 ? GATEWAY_WORKSPACE_PREFIX : `${GATEWAY_WORKSPACE_PREFIX}${relative.slice(0, slash)}/`;
      const basename = slash < 0 ? relative : relative.slice(slash + 1);
      const outcome = await invokeGateway(dispatch, "workspace.glob", { pattern: basename, path: parent });
      if (outcome.status === "error") throw gatewayError(outcome.code, outcome.message);
      const matches = asRecord(outcome.output)?.matches;
      const isFile = Array.isArray(matches) && matches.some((item) => String(item) === relative);
      return { isDirectory: () => !isFile };
    },
    readdir: (absolutePath: string) => listDirectory(dispatch, toGatewayVirtualPath(absolutePath)),
  };
}

function createFindOperations(dispatch: NativeGatewayDispatch) {
  return {
    exists: async (absolutePath: string): Promise<boolean> => {
      // Validate before the try so path escapes propagate fail-closed.
      const gatewayPath = toGatewayVirtualPath(absolutePath);
      try {
        await listDirectory(dispatch, gatewayPath);
        return true;
      } catch (_error) {
        return false;
      }
    },
    glob: async (
      pattern: string,
      searchPath: string,
      options: { ignore: string[]; limit: number },
    ): Promise<string[]> => {
      const gatewayPath = toGatewayVirtualPath(searchPath);
      const outcome = await invokeGateway(dispatch, "workspace.glob", { pattern, path: gatewayPath });
      if (outcome.status === "error") throw gatewayError(outcome.code, outcome.message);
      const matches = asRecord(outcome.output)?.matches;
      const listed = Array.isArray(matches) ? matches.map((item) => String(item)) : [];
      const baseRelative = gatewayPath === GATEWAY_WORKSPACE_PREFIX
        ? ""
        : gatewayPath.slice(GATEWAY_WORKSPACE_PREFIX.length);
      const separator = searchPath.includes("\\") ? "\\" : "/";
      return listed
        // Mirror the native ignore contract in presentation; the Gateway
        // glob has no ignore parameter of its own.
        .filter((match) => {
          const parts = match.split("/");
          return !parts.includes("node_modules") && !parts.includes(".git");
        })
        .slice(0, Math.max(1, options.limit))
        // Hand back paths in the same absolute virtual form the factory
        // passed in so its own relativization reproduces root-relative paths.
        .map((match) => {
          const underBase = baseRelative && match.startsWith(`${baseRelative}/`)
            ? match.slice(baseRelative.length + 1)
            : match;
          return `${searchPath.endsWith(separator) ? searchPath.slice(0, -1) : searchPath}${separator}${underBase}`;
        });
    },
  };
}

function createWriteOperations(dispatch: NativeGatewayDispatch) {
  return {
    mkdir: (dir: string): Promise<void> => {
      // Parent-directory creation is owned by the Gateway write handler
      // (`_atomic_write` creates parents). The seam still validates the
      // virtual path so an escaping directory request fails closed here.
      toGatewayVirtualPath(dir);
      return Promise.resolve();
    },
    writeFile: (absolutePath: string, content: string): Promise<void> => {
      const outcomePromise = invokeGateway(dispatch, "workspace.write_file", {
        file_path: toGatewayVirtualPath(absolutePath),
        content,
      });
      return outcomePromise.then((outcome) => {
        if (outcome.status === "error") throw gatewayError(outcome.code, outcome.message);
      });
    },
  };
}

function createEditOperations(dispatch: NativeGatewayDispatch) {
  return {
    access: (absolutePath: string) => probeReadable(dispatch, toGatewayVirtualPath(absolutePath)),
    readFile: (absolutePath: string) => readWorkspaceFile(dispatch, toGatewayVirtualPath(absolutePath)),
    // The native edit computes the complete new file content locally (pure
    // diff computation, no I/O) and the mutation lands as one whole-file
    // Gateway write: approval and the mutation ledger stay on the Python
    // side, and no old/new text has to survive the Gateway read's line
    // normalization.
    writeFile: (absolutePath: string, content: string): Promise<void> => {
      const outcomePromise = invokeGateway(dispatch, "workspace.write_file", {
        file_path: toGatewayVirtualPath(absolutePath),
        content,
      });
      return outcomePromise.then((outcome) => {
        if (outcome.status === "error") throw gatewayError(outcome.code, outcome.message);
      });
    },
  };
}

// The pinned SDK's bash output truncation budget (truncate.js constants).
// Output is pre-bounded BEFORE it reaches the SDK accumulator so the
// accumulator never truncates: a native truncation would persist the full
// output to a local temp file and embed that absolute host path in the
// model-visible result.
const NATIVE_BASH_MAX_LINES = 2_000;
const NATIVE_BASH_MAX_BYTES = 50 * 1024;
const NATIVE_BASH_BOUND_HEADER = "[pi-bash: gateway output pre-bounded to the native truncation budget]";

function preBoundBashOutput(text: string): string {
  if (text === "") return text;
  const margin = 1_024;
  const lineCount = text.split("\n").length;
  if (lineCount <= NATIVE_BASH_MAX_LINES && Buffer.byteLength(text, "utf8") <= NATIVE_BASH_MAX_BYTES - margin) {
    return text;
  }
  let lines = text.split("\n").slice(-NATIVE_BASH_MAX_LINES);
  let bounded = lines.join("\n");
  const budget = NATIVE_BASH_MAX_BYTES - margin - Buffer.byteLength(NATIVE_BASH_BOUND_HEADER, "utf8") - 1;
  if (Buffer.byteLength(bounded, "utf8") > budget) {
    const bytes = Buffer.from(bounded, "utf8");
    // Keep the tail; drop whole leading bytes without splitting a character.
    let start = bytes.length - budget;
    while (start > 0 && start < bytes.length && (bytes[start] & 0xc0) === 0x80) start += 1;
    if (start > 0 && start < bytes.length) start += 1; // drop the partial leading line
    bounded = bytes.subarray(start).toString("utf8");
    lines = bounded.split("\n");
    bounded = lines.slice(1).join("\n");
  }
  return `${NATIVE_BASH_BOUND_HEADER}\n${bounded}`;
}

function createBashOperations(dispatch: NativeGatewayDispatch) {
  return {
    exec: (
      command: string,
      _cwd: string,
      options: {
        onData: (data: Buffer) => void;
        signal?: AbortSignal;
        timeout?: number;
        env?: NodeJS.ProcessEnv;
      },
    ): Promise<{ exitCode: number | null }> => {
      // `env` is deliberately ignored: the Python managed command boundary
      // owns environment policy; the worker process never forwards its own
      // environment to a Workspace command.
      void options.env;
      if (options.signal?.aborted) return Promise.reject(new Error("aborted"));
      const timeout = typeof options.timeout === "number" && Number.isFinite(options.timeout)
        ? Math.min(3_600, Math.max(1, Math.floor(options.timeout)))
        : undefined;
      const args: JsonObject = timeout === undefined
        ? { command }
        : { command, timeout };
      return invokeGateway(dispatch, "workspace.execute", args, options.signal).then((outcome) => {
        if (outcome.status === "error") {
          throw new Error(outcome.code === "cancelled" ? "aborted" : `${outcome.code}: ${outcome.message}`);
        }
        const output = asRecord(outcome.output);
        const text = typeof output?.output === "string" ? output.output : "";
        const exitCode = typeof output?.exit_code === "number" ? output.exit_code : 0;
        const bounded = preBoundBashOutput(text);
        if (bounded !== "") options.onData(Buffer.from(bounded, "utf8"));
        return { exitCode };
      });
    },
  };
}

type PiCodingAgentModule = typeof import("@earendil-works/pi-coding-agent");

let factoriesPromise: Promise<Pick<PiCodingAgentModule,
  "createReadToolDefinition"
  | "createLsToolDefinition"
  | "createFindToolDefinition"
  | "createWriteToolDefinition"
  | "createEditToolDefinition"
  | "createBashToolDefinition"
>> | undefined;

function nativeImport<T>(specifier: string): Promise<T> {
  const loader = new Function("moduleName", "return import(moduleName);") as (moduleName: string) => Promise<T>;
  return loader(specifier);
}

function loadNativeFactories() {
  factoriesPromise ??= nativeImport<PiCodingAgentModule>("@earendil-works/pi-coding-agent");
  return factoriesPromise;
}

/**
 * Build the native definitions for every migrated family that is projected
 * for this session. The dispatch closure routes to the CURRENT turn's
 * PlatformToolOperations, so one stable definition set serves the whole
 * session while operation/turn identity stays per-invocation.
 */
export async function createNativeToolDefinitions(
  options: NativeToolDefinitionsOptions,
): Promise<ReadonlyMap<string, ToolDefinition>> {
  const byCanonical = new Map<string, ToolDefinition>();
  if (MIGRATED_NATIVE_FAMILIES.length === 0) return byCanonical;
  const factories = await loadNativeFactories();
  const projected = new Set(options.projectionTools);
  const dispatch = options.dispatch;
  for (const family of MIGRATED_NATIVE_FAMILIES) {
    const canonical = NATIVE_TOOL_GATEWAY_NAMES[family];
    if (!projected.has(canonical)) continue;
    let definition: ToolDefinition;
    switch (family) {
      case "read":
        definition = factories.createReadToolDefinition(VIRTUAL_WORKSPACE_ROOT, {
          operations: createReadOperations(dispatch),
        }) as unknown as ToolDefinition;
        break;
      case "ls":
        definition = factories.createLsToolDefinition(VIRTUAL_WORKSPACE_ROOT, {
          operations: createLsOperations(dispatch),
        }) as unknown as ToolDefinition;
        break;
      case "find":
        definition = factories.createFindToolDefinition(VIRTUAL_WORKSPACE_ROOT, {
          operations: createFindOperations(dispatch),
        }) as unknown as ToolDefinition;
        break;
      case "write":
        definition = factories.createWriteToolDefinition(VIRTUAL_WORKSPACE_ROOT, {
          operations: createWriteOperations(dispatch),
        }) as unknown as ToolDefinition;
        break;
      case "edit":
        definition = factories.createEditToolDefinition(VIRTUAL_WORKSPACE_ROOT, {
          operations: createEditOperations(dispatch),
        }) as unknown as ToolDefinition;
        break;
      case "bash":
        definition = factories.createBashToolDefinition(VIRTUAL_WORKSPACE_ROOT, {
          exposeSessionEnvironment: false,
          operations: createBashOperations(dispatch),
        }) as unknown as ToolDefinition;
        break;
    }
    byCanonical.set(canonical, bindToolCallContext(definition));
  }
  return byCanonical;
}
