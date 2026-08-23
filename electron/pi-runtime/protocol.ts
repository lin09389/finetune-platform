import { createHash } from "node:crypto";
import { NATIVE_TOOL_GATEWAY_NAMES } from "./native-tool-names";

/**
 * Strict wire DTO/decoder mirror for agent.pi.runtime.v1.
 *
 * decodeFrame and encodeFrame share validateRuntimeFrame so incomplete or
 * uncorrelated frames cannot round-trip. This module imports neither Electron
 * APIs nor networking code.
 */

export const SCHEMA_VERSION = "agent.pi.runtime.v1" as const;
export const MAX_CONTROL_FRAME_BYTES = 1_048_576;
export const MAX_INLINE_TEXT_BYTES = 65_536;
export const MAX_SAFE_WIRE_INTEGER = Number.MAX_SAFE_INTEGER;

/** Opaque JSON bags — correlation must not recurse into these. */
export const OPAQUE_CORRELATION_KEYS = new Set([
  "arguments",
  "output",
  "messages",
  "tools",
  "usage",
  "assistant_message",
  "restore_state",
  "session_state",
]);

export const FRAME_TYPES = [
  "runtime.start_turn",
  "runtime.cancel",
  "runtime.enqueue_steering",
  "runtime.enqueue_followup",
  "runtime.navigate_tree",
  "runtime.compact",
  "runtime.resolve_approval",
  "runtime.restore",
  "runtime.close_session",
  "model.grant",
  "model.delta",
  "model.completion",
  "model.error",
  "tool.result",
  "tool.error",
  "runtime.ack",
  "model.sample",
  "tool.invoke",
  "runtime.snapshot_candidate",
  "runtime.session_state",
  "runtime.heartbeat",
  "turn.started",
  "turn.completed",
  "turn.failed",
  "message.started",
  "message.completed",
  "assistant.text.delta",
  "assistant.message.completed",
  "tool.started",
  "tool.completed",
  "queue.accepted",
  "queue.consumed",
] as const;

export type FrameType = (typeof FRAME_TYPES)[number];

export type JsonPrimitive = string | number | boolean | null;
export type JsonValue = JsonPrimitive | JsonObject | JsonValue[] | readonly JsonValue[];
export type JsonObject = { readonly [key: string]: JsonValue };

function asJsonObject(value: Record<string, JsonValue>): JsonObject {
  return Object.freeze(value) as JsonObject;
}

export interface RuntimeFrame {
  readonly schema_version: typeof SCHEMA_VERSION;
  readonly frame_id: string;
  readonly correlation_id: string;
  readonly session_id: string;
  readonly operation_id: string;
  readonly sequence: number;
  readonly type: FrameType;
  readonly sent_at: string;
  readonly payload: JsonObject;
}

export class ProtocolError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "ProtocolError";
  }
}

/** Exact credential field names only — never substring-match "token". */
export const FORBIDDEN_SECRET_FIELD_NAMES = new Set([
  "api_key",
  "apikey",
  "authorization",
  "bearer",
  "credential",
  "password",
  "provider_secret",
  "runtime_token",
  "secret",
  "token",
]);

const ENVELOPE_KEYS = new Set([
  "schema_version",
  "frame_id",
  "correlation_id",
  "session_id",
  "operation_id",
  "sequence",
  "type",
  "sent_at",
  "payload",
]);

const utf8Decoder = new TextDecoder("utf-8", { fatal: true });

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function stableValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map((item) => stableValue(item));
  if (!isObject(value)) return value;
  return Object.fromEntries(
    Object.keys(value).sort().map((key) => [key, stableValue(value[key])]),
  );
}

function platformSessionStateDigest(value: JsonObject): string {
  return createHash("sha256")
    .update(JSON.stringify(stableValue(value)), "utf8")
    .digest("hex");
}

function assertNoForbiddenSecretFields(value: unknown, path: string): void {
  if (Array.isArray(value)) {
    value.forEach((item, index) => assertNoForbiddenSecretFields(item, `${path}[${index}]`));
    return;
  }
  if (!isObject(value)) {
    return;
  }
  for (const [key, nested] of Object.entries(value)) {
    const normalized = key.toLowerCase().replace(/-/g, "_");
    if (FORBIDDEN_SECRET_FIELD_NAMES.has(normalized)) {
      throw new ProtocolError(`secret-bearing field ${key} is forbidden at ${path}`);
    }
    assertNoForbiddenSecretFields(nested, `${path}.${key}`);
  }
}

function assertExactKeys(
  value: Record<string, unknown>,
  allowed: ReadonlySet<string>,
  path: string,
  required: ReadonlySet<string> = allowed,
): void {
  for (const key of Object.keys(value)) {
    if (!allowed.has(key)) {
      throw new ProtocolError(`unknown field ${key} at ${path}`);
    }
  }
  for (const key of required) {
    if (!(key in value)) {
      throw new ProtocolError(`missing required field ${key} at ${path}`);
    }
  }
}

function codePointLength(value: string): number {
  return Array.from(value).length;
}

function requireString(value: unknown, path: string, maxChars = 200): string {
  if (typeof value !== "string" || codePointLength(value) < 1 || codePointLength(value) > maxChars) {
    throw new ProtocolError(`${path} must be a non-empty string <= ${maxChars} chars`);
  }
  return value;
}

function requireOptionalString(value: unknown, path: string, maxChars = 200): string | null {
  if (value === null || value === undefined) {
    return null;
  }
  return requireString(value, path, maxChars);
}

function requireWireInteger(value: unknown, path: string, min: number): number {
  if (
    typeof value !== "number" ||
    !Number.isInteger(value) ||
    !Number.isSafeInteger(value) ||
    value < min ||
    value > MAX_SAFE_WIRE_INTEGER
  ) {
    throw new ProtocolError(`${path} must be an integer in ${min}..${MAX_SAFE_WIRE_INTEGER}`);
  }
  return value;
}

function requireSequence(value: unknown, path: string): number {
  return requireWireInteger(value, path, 0);
}

function requireAttempt(value: unknown, path: string): number {
  return requireWireInteger(value, path, 1);
}

function requireBoolean(value: unknown, path: string): boolean {
  if (typeof value !== "boolean") {
    throw new ProtocolError(`${path} must be a boolean`);
  }
  return value;
}

function requireUtcTimestamp(value: unknown, path: string): string {
  if (typeof value !== "string") {
    throw new ProtocolError(`${path} must be a UTC timestamp string`);
  }
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?(Z|[+]00:00)$/.exec(
    value,
  );
  if (!match) {
    throw new ProtocolError(`${path} must be RFC3339 UTC with Z or +00:00`);
  }
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const hour = Number(match[4]);
  const minute = Number(match[5]);
  const second = Number(match[6]);
  if (
    year < 1 ||
    year > 9999 ||
    month < 1 ||
    month > 12 ||
    day < 1 ||
    day > daysInMonth(year, month) ||
    hour > 23 ||
    minute > 59 ||
    second > 59
  ) {
    throw new ProtocolError(`${path} is not a valid RFC3339 calendar timestamp`);
  }
  const paddedFraction = match[7]?.padEnd(6, "0");
  const fraction = paddedFraction && !/^0+$/.test(paddedFraction) ? paddedFraction : "";
  return `${match[1]}-${match[2]}-${match[3]}T${match[4]}:${match[5]}:${match[6]}${fraction ? `.${fraction}` : ""}Z`;
}

function daysInMonth(year: number, month: number): number {
  if (month === 2) {
    const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
    return leap ? 29 : 28;
  }
  return [4, 6, 9, 11].includes(month) ? 30 : 31;
}

function utf8ByteLength(value: string): number {
  return Buffer.byteLength(value, "utf8");
}

function requireInlineText(value: unknown, path: string): string {
  const text = requireString(value, path, Number.MAX_SAFE_INTEGER);
  const size = utf8ByteLength(text);
  if (size > MAX_INLINE_TEXT_BYTES) {
    throw new ProtocolError(`${path} exceeds ${MAX_INLINE_TEXT_BYTES} UTF-8 bytes (${size})`);
  }
  return text;
}

function requireOptionalInlineText(value: unknown, path: string): string | null {
  if (value === null || value === undefined) {
    return null;
  }
  return requireInlineText(value, path);
}

function jsonUtf8ByteLength(value: JsonValue): number {
  return Buffer.byteLength(JSON.stringify(sortKeysDeep(value)), "utf8");
}

function requireJsonObject(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertSafeJsonNumbers(value, path);
  assertNoForbiddenSecretFields(value, path);
  const size = jsonUtf8ByteLength(value as JsonObject);
  if (size > MAX_INLINE_TEXT_BYTES) {
    throw new ProtocolError(`${path} exceeds inline bound; use result_ref`);
  }
  return freezeJson(value as JsonObject) as JsonObject;
}

function assertSafeJsonNumbers(value: unknown, path: string): void {
  if (Array.isArray(value)) {
    value.forEach((item, index) => assertSafeJsonNumbers(item, `${path}[${index}]`));
    return;
  }
  if (isObject(value)) {
    for (const [key, nested] of Object.entries(value)) {
      assertSafeJsonNumbers(nested, `${path}.${key}`);
    }
    return;
  }
  if (typeof value === "number") {
    if (!Number.isFinite(value)) {
      throw new ProtocolError(`${path} contains a non-standard JSON number`);
    }
    if (Number.isInteger(value) && !Number.isSafeInteger(value)) {
      throw new ProtocolError(`${path} integer exceeds Number.MAX_SAFE_INTEGER`);
    }
  }
}

function requireOptionalJsonObject(value: unknown, path: string): JsonObject | null {
  if (value === null || value === undefined) {
    return null;
  }
  return requireJsonObject(value, path);
}

function requireHexDigest(value: unknown, path: string): string | null {
  if (value === null || value === undefined) {
    return null;
  }
  const digest = requireString(value, path, 64);
  if (digest.length !== 64 || !/^[0-9a-f]+$/.test(digest)) {
    throw new ProtocolError(`${path} must be lowercase hex sha256`);
  }
  return digest;
}

function freezeJson(value: JsonValue): JsonValue {
  if (Array.isArray(value)) {
    const items: JsonValue[] = value.map((item) => freezeJson(item));
    Object.freeze(items);
    return items;
  }
  if (isObject(value)) {
    const out: Record<string, JsonValue> = {};
    for (const [key, nested] of Object.entries(value)) {
      out[key] = freezeJson(nested as JsonValue);
    }
    Object.freeze(out);
    return out;
  }
  if (typeof value === "number" && !Number.isFinite(value)) {
    throw new ProtocolError("non-standard JSON number rejected");
  }
  return value;
}

function sortKeysDeep(value: JsonValue): JsonValue {
  if (Array.isArray(value)) {
    return value.map((item) => sortKeysDeep(item));
  }
  if (isObject(value)) {
    const out: Record<string, JsonValue> = {};
    for (const key of Object.keys(value).sort()) {
      out[key] = sortKeysDeep(value[key] as JsonValue);
    }
    return out;
  }
  return value;
}

function requireResultRef(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set(["ref_id", "artifact_kind", "byte_length", "content_type", "digest_sha256"]),
    path,
    new Set(["ref_id", "artifact_kind", "byte_length", "content_type"]),
  );
  const artifactKind = requireString(value.artifact_kind, `${path}.artifact_kind`);
  if (!["tool_output", "model_output", "snapshot"].includes(artifactKind)) {
    throw new ProtocolError(`${path}.artifact_kind is invalid`);
  }
  return asJsonObject({
    ref_id: requireString(value.ref_id, `${path}.ref_id`),
    artifact_kind: artifactKind,
    byte_length: requireWireInteger(value.byte_length, `${path}.byte_length`, 0),
    content_type: requireString(value.content_type, `${path}.content_type`),
    digest_sha256: requireHexDigest(value.digest_sha256, `${path}.digest_sha256`),
  });
}

function requireOptionalResultRef(value: unknown, path: string): JsonObject | null {
  if (value === null || value === undefined) {
    return null;
  }
  return requireResultRef(value, path);
}

function requireTurn(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set([
      "contract_kind",
      "operation_id",
      "turn_id",
      "session_id",
      "prompt_text",
      "idempotency_key",
      "sequence",
      "attempt",
      "requested_at",
      "model_ref",
      "system_prompt",
      "tools",
    ]),
    path,
    new Set([
      "contract_kind",
      "operation_id",
      "turn_id",
      "session_id",
      "prompt_text",
      "idempotency_key",
      "sequence",
      "requested_at",
    ]),
  );
  if (value.contract_kind !== "command") {
    throw new ProtocolError(`${path}.contract_kind must be command`);
  }
  return asJsonObject({
    contract_kind: "command",
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    turn_id: requireString(value.turn_id, `${path}.turn_id`),
    session_id: requireString(value.session_id, `${path}.session_id`),
    prompt_text: requireInlineText(value.prompt_text, `${path}.prompt_text`),
    idempotency_key: requireString(value.idempotency_key, `${path}.idempotency_key`),
    sequence: requireSequence(value.sequence, `${path}.sequence`),
    attempt: value.attempt === undefined ? 1 : requireAttempt(value.attempt, `${path}.attempt`),
    requested_at: requireUtcTimestamp(value.requested_at, `${path}.requested_at`),
    model_ref: value.model_ref === undefined
      ? "server-authoritative-model"
      : requireString(value.model_ref, `${path}.model_ref`),
    system_prompt: requireOptionalInlineText(value.system_prompt, `${path}.system_prompt`),
    tools: value.tools === undefined
      ? []
      : Array.isArray(value.tools)
        ? value.tools.map((item, index) => requireJsonObject(item, `${path}.tools[${index}]`))
        : (() => { throw new ProtocolError(`${path}.tools must be an array`); })(),
  });
}

function requireCancel(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set([
      "contract_kind",
      "operation_id",
      "session_id",
      "target_operation_id",
      "reason",
      "idempotency_key",
      "requested_at",
    ]),
    path,
  );
  if (value.contract_kind !== "command") {
    throw new ProtocolError(`${path}.contract_kind must be command`);
  }
  const reason = requireString(value.reason, `${path}.reason`);
  if (!["user", "system", "timeout", "superseded"].includes(reason)) {
    throw new ProtocolError(`${path}.reason is invalid`);
  }
  return asJsonObject({
    contract_kind: "command",
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    session_id: requireString(value.session_id, `${path}.session_id`),
    target_operation_id: requireString(value.target_operation_id, `${path}.target_operation_id`),
    reason,
    idempotency_key: requireString(value.idempotency_key, `${path}.idempotency_key`),
    requested_at: requireUtcTimestamp(value.requested_at, `${path}.requested_at`),
  });
}

function requireQueuedCommand(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set([
      "contract_kind",
      "command_id",
      "operation_id",
      "session_id",
      "text",
      "idempotency_key",
      "sequence",
      "queued_at",
      "queue_entry_id",
      "turn_id",
    ]),
    path,
    new Set([
      "contract_kind",
      "command_id",
      "operation_id",
      "session_id",
      "text",
      "idempotency_key",
      "sequence",
      "queued_at",
    ]),
  );
  if (value.contract_kind !== "command") {
    throw new ProtocolError(`${path}.contract_kind must be command`);
  }
  return asJsonObject({
    contract_kind: "command",
    command_id: requireString(value.command_id, `${path}.command_id`),
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    session_id: requireString(value.session_id, `${path}.session_id`),
    text: requireInlineText(value.text, `${path}.text`),
    idempotency_key: requireString(value.idempotency_key, `${path}.idempotency_key`),
    sequence: requireSequence(value.sequence, `${path}.sequence`),
    queued_at: requireUtcTimestamp(value.queued_at, `${path}.queued_at`),
    queue_entry_id: requireOptionalString(value.queue_entry_id, `${path}.queue_entry_id`),
    turn_id: requireOptionalString(value.turn_id, `${path}.turn_id`),
  });
}

function requireNavigateTree(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set([
      "contract_kind",
      "command_id",
      "operation_id",
      "session_id",
      "target_id",
      "summarize",
      "custom_instructions",
      "idempotency_key",
      "requested_at",
    ]),
    path,
    new Set([
      "contract_kind",
      "command_id",
      "operation_id",
      "session_id",
      "target_id",
      "idempotency_key",
      "requested_at",
    ]),
  );
  if (value.contract_kind !== "command") {
    throw new ProtocolError(`${path}.contract_kind must be command`);
  }
  return asJsonObject({
    contract_kind: "command",
    command_id: requireString(value.command_id, `${path}.command_id`),
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    session_id: requireString(value.session_id, `${path}.session_id`),
    target_id: requireString(value.target_id, `${path}.target_id`),
    summarize: value.summarize === undefined ? false : requireBoolean(value.summarize, `${path}.summarize`),
    custom_instructions: requireOptionalInlineText(value.custom_instructions, `${path}.custom_instructions`),
    idempotency_key: requireString(value.idempotency_key, `${path}.idempotency_key`),
    requested_at: requireUtcTimestamp(value.requested_at, `${path}.requested_at`),
  });
}

function requireCompact(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set([
      "contract_kind",
      "command_id",
      "operation_id",
      "session_id",
      "custom_instructions",
      "idempotency_key",
      "requested_at",
    ]),
    path,
    new Set([
      "contract_kind",
      "command_id",
      "operation_id",
      "session_id",
      "idempotency_key",
      "requested_at",
    ]),
  );
  if (value.contract_kind !== "command") {
    throw new ProtocolError(`${path}.contract_kind must be command`);
  }
  return asJsonObject({
    contract_kind: "command",
    command_id: requireString(value.command_id, `${path}.command_id`),
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    session_id: requireString(value.session_id, `${path}.session_id`),
    custom_instructions: requireOptionalInlineText(value.custom_instructions, `${path}.custom_instructions`),
    idempotency_key: requireString(value.idempotency_key, `${path}.idempotency_key`),
    requested_at: requireUtcTimestamp(value.requested_at, `${path}.requested_at`),
  });
}

function requireResolution(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set([
      "contract_kind",
      "approval_id",
      "invocation_id",
      "tool_call_id",
      "operation_id",
      "session_id",
      "decision",
      "idempotency_key",
      "resolved_at",
    ]),
    path,
  );
  if (value.contract_kind !== "command") {
    throw new ProtocolError(`${path}.contract_kind must be command`);
  }
  const decision = requireString(value.decision, `${path}.decision`);
  if (!["approve", "reject"].includes(decision)) {
    throw new ProtocolError(`${path}.decision is invalid`);
  }
  return asJsonObject({
    contract_kind: "command",
    approval_id: requireString(value.approval_id, `${path}.approval_id`),
    invocation_id: requireString(value.invocation_id, `${path}.invocation_id`),
    tool_call_id: requireString(value.tool_call_id, `${path}.tool_call_id`),
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    session_id: requireString(value.session_id, `${path}.session_id`),
    decision,
    idempotency_key: requireString(value.idempotency_key, `${path}.idempotency_key`),
    resolved_at: requireUtcTimestamp(value.resolved_at, `${path}.resolved_at`),
  });
}

function requireRestoreState(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set(["system_prompt", "model_ref", "messages", "tools", "pending_invocation"]),
    path,
    new Set(["model_ref", "messages", "pending_invocation"]),
  );
  if (!Array.isArray(value.messages) || value.messages.length < 2) {
    throw new ProtocolError(`${path}.messages must contain user and assistant messages`);
  }
  const messages = value.messages.map((item, index) =>
    requireJsonObject(item, `${path}.messages[${index}]`));
  const tools = value.tools === undefined
    ? []
    : Array.isArray(value.tools)
      ? value.tools.map((item, index) => requireJsonObject(item, `${path}.tools[${index}]`))
      : (() => { throw new ProtocolError(`${path}.tools must be an array`); })();
  const invocation = requireInvocation(value.pending_invocation, `${path}.pending_invocation`);
  const finalMessage = messages[messages.length - 1];
  if (finalMessage.role !== "assistant" || !Array.isArray(finalMessage.content)) {
    throw new ProtocolError(`${path}.messages must end with an assistant tool-call message`);
  }
  // Phase D: a migrated family's persisted assistant tool call carries the
  // model-facing native name while the invocation keeps the Gateway canonical
  // name. Both ends of this private protocol accept exactly the canonical
  // name or the frozen native name that maps to it — nothing else.
  const canonicalToolName = invocation.canonical_tool_name as string;
  const acceptedToolNames = new Set<string>([canonicalToolName]);
  for (const [nativeName, canonicalName] of Object.entries(NATIVE_TOOL_GATEWAY_NAMES)) {
    if (canonicalName === canonicalToolName) acceptedToolNames.add(nativeName);
  }
  const hasToolCall = finalMessage.content.some((item) => {
    if (!isObject(item)) return false;
    return item.type === "toolCall"
      && item.id === invocation.tool_call_id
      && typeof item.name === "string"
      && acceptedToolNames.has(item.name);
  });
  if (!hasToolCall) {
    throw new ProtocolError(`${path} is missing the pending canonical tool call`);
  }
  return asJsonObject({
    system_prompt: requireOptionalInlineText(value.system_prompt, `${path}.system_prompt`),
    model_ref: requireString(value.model_ref, `${path}.model_ref`),
    messages,
    tools,
    pending_invocation: invocation,
  });
}

function requirePlatformSessionState(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set([
      "contract_kind",
      "schema_version",
      "session_id",
      "operation_id",
      "turn_id",
      "leaf_id",
      "entries",
      "branch",
      "tree",
      "model",
      "thinking_level",
      "resource_manifest_digest",
      "tools",
      "workspace_id",
      "approval_policy_version",
    ]),
    path,
    new Set([
      "session_id",
      "operation_id",
      "entries",
      "branch",
      "tree",
      "resource_manifest_digest",
    ]),
  );
  if (
    (value.contract_kind !== undefined && value.contract_kind !== "event")
    || (value.schema_version !== undefined && value.schema_version !== "platform.session-state.v1")
  ) {
    throw new ProtocolError(`${path} is not a platform session-state event`);
  }
  const digest = requireHexDigest(value.resource_manifest_digest, `${path}.resource_manifest_digest`);
  if (digest === null) throw new ProtocolError(`${path}.resource_manifest_digest is required`);
  const entries = Array.isArray(value.entries)
    ? value.entries.map((item, index) => requireJsonObject(item, `${path}.entries[${index}]`))
    : (() => { throw new ProtocolError(`${path}.entries must be an array`); })();
  const branch = Array.isArray(value.branch)
    ? value.branch.map((item, index) => requireJsonObject(item, `${path}.branch[${index}]`))
    : (() => { throw new ProtocolError(`${path}.branch must be an array`); })();
  const tree = Array.isArray(value.tree)
    ? value.tree.map((item, index) => requireJsonObject(item, `${path}.tree[${index}]`))
    : (() => { throw new ProtocolError(`${path}.tree must be an array`); })();
  const tools = value.tools === undefined
    ? []
    : Array.isArray(value.tools)
      ? value.tools.map((item, index) => requireJsonObject(item, `${path}.tools[${index}]`))
      : (() => { throw new ProtocolError(`${path}.tools must be an array`); })();
  return asJsonObject({
    contract_kind: "event",
    schema_version: "platform.session-state.v1",
    session_id: requireString(value.session_id, `${path}.session_id`),
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    turn_id: requireOptionalString(value.turn_id, `${path}.turn_id`),
    leaf_id: requireOptionalString(value.leaf_id, `${path}.leaf_id`),
    entries,
    branch,
    tree,
    model: value.model === undefined || value.model === null
      ? null
      : requireJsonObject(value.model, `${path}.model`),
    thinking_level: requireOptionalString(value.thinking_level, `${path}.thinking_level`),
    resource_manifest_digest: digest,
    tools,
    workspace_id: requireOptionalString(value.workspace_id, `${path}.workspace_id`),
    approval_policy_version: requireOptionalString(value.approval_policy_version, `${path}.approval_policy_version`),
  });
}

function requirePlatformSessionStateEvent(value: unknown, path: string): JsonObject {
  if (!isObject(value)) throw new ProtocolError(`${path} must be an object`);
  assertExactKeys(
    value,
    new Set(["contract_kind", "session_id", "operation_id", "phase", "native_event", "state_digest", "state"]),
    path,
  );
  if (value.contract_kind !== "event") throw new ProtocolError(`${path}.contract_kind must be event`);
  const phase = requireString(value.phase, `${path}.phase`);
  if (!["journal", "before_compaction", "compacted", "compaction_aborted", "retrying", "retry_succeeded", "retry_exhausted", "tree_changed", "restored"].includes(phase)) {
    throw new ProtocolError(`${path}.phase is invalid`);
  }
  const nativeEvent = requireString(value.native_event, `${path}.native_event`);
  if (!["entry_appended", "compaction_start", "compaction_end", "auto_retry_start", "auto_retry_end", "branch", "restore"].includes(nativeEvent)) {
    throw new ProtocolError(`${path}.native_event is invalid`);
  }
  const digest = requireHexDigest(value.state_digest, `${path}.state_digest`);
  if (digest === null) throw new ProtocolError(`${path}.state_digest is required`);
  const state = requirePlatformSessionState(value.state, `${path}.state`);
  if (platformSessionStateDigest(state) !== digest) {
    throw new ProtocolError(`${path}.state_digest does not match state`);
  }
  return asJsonObject({
    contract_kind: "event",
    session_id: requireString(value.session_id, `${path}.session_id`),
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    phase,
    native_event: nativeEvent,
    state_digest: digest,
    state,
  });
}

function requireModelRequest(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set([
      "contract_kind",
      "request_id",
      "operation_id",
      "session_id",
      "turn_id",
      "model_ref",
      "messages",
      "tools",
      "idempotency_key",
      "sequence",
      "attempt",
      "requested_at",
    ]),
    path,
    new Set([
      "contract_kind",
      "request_id",
      "operation_id",
      "session_id",
      "turn_id",
      "model_ref",
      "messages",
      "idempotency_key",
      "sequence",
      "requested_at",
    ]),
  );
  if (value.contract_kind !== "request") {
    throw new ProtocolError(`${path}.contract_kind must be request`);
  }
  if (!Array.isArray(value.messages)) {
    throw new ProtocolError(`${path}.messages must be an array`);
  }
  const messages = value.messages.map((item, index) => requireJsonObject(item, `${path}.messages[${index}]`));
  const tools = Array.isArray(value.tools)
    ? value.tools.map((item, index) => requireJsonObject(item, `${path}.tools[${index}]`))
    : [];
  return asJsonObject({
    contract_kind: "request",
    request_id: requireString(value.request_id, `${path}.request_id`),
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    session_id: requireString(value.session_id, `${path}.session_id`),
    turn_id: requireString(value.turn_id, `${path}.turn_id`),
    model_ref: requireString(value.model_ref, `${path}.model_ref`),
    messages,
    tools,
    idempotency_key: requireString(value.idempotency_key, `${path}.idempotency_key`),
    sequence: requireSequence(value.sequence, `${path}.sequence`),
    attempt: value.attempt === undefined ? 1 : requireAttempt(value.attempt, `${path}.attempt`),
    requested_at: requireUtcTimestamp(value.requested_at, `${path}.requested_at`),
  }) as JsonObject;
}

function requireModelDelta(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set([
      "contract_kind",
      "request_id",
      "operation_id",
      "session_id",
      "sequence",
      "kind",
      "text",
      "tool_call_id",
      "canonical_tool_name",
      "arguments_text",
      "usage",
      "occurred_at",
    ]),
    path,
    new Set(["contract_kind", "request_id", "operation_id", "session_id", "sequence", "kind", "occurred_at"]),
  );
  if (value.contract_kind !== "event") {
    throw new ProtocolError(`${path}.contract_kind must be event`);
  }
  const kind = requireString(value.kind, `${path}.kind`);
  if (!["text", "tool_call_start", "tool_call_delta", "tool_call_end", "usage"].includes(kind)) {
    throw new ProtocolError(`${path}.kind is invalid`);
  }
  const text = requireOptionalInlineText(value.text, `${path}.text`);
  const usage = requireOptionalJsonObject(value.usage, `${path}.usage`);
  if (kind === "text" && text === null) {
    throw new ProtocolError(`${path}.text is required for text deltas`);
  }
  if ((kind === "tool_call_start" || kind === "tool_call_delta" || kind === "tool_call_end") && value.tool_call_id == null) {
    throw new ProtocolError(`${path}.tool_call_id is required for tool-call deltas`);
  }
  if (kind === "usage" && usage === null) {
    throw new ProtocolError(`${path}.usage is required for usage deltas`);
  }
  return asJsonObject({
    contract_kind: "event",
    request_id: requireString(value.request_id, `${path}.request_id`),
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    session_id: requireString(value.session_id, `${path}.session_id`),
    sequence: requireSequence(value.sequence, `${path}.sequence`),
    kind,
    text,
    tool_call_id: requireOptionalString(value.tool_call_id, `${path}.tool_call_id`),
    canonical_tool_name: requireOptionalString(value.canonical_tool_name, `${path}.canonical_tool_name`),
    arguments_text: requireOptionalInlineText(value.arguments_text, `${path}.arguments_text`),
    usage,
    occurred_at: requireUtcTimestamp(value.occurred_at, `${path}.occurred_at`),
  });
}

function requireModelCompletion(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set([
      "contract_kind",
      "request_id",
      "operation_id",
      "session_id",
      "stop_reason",
      "assistant_message",
      "usage",
      "result_ref",
      "completed_at",
    ]),
    path,
    new Set(["contract_kind", "request_id", "operation_id", "session_id", "stop_reason", "assistant_message", "completed_at"]),
  );
  if (value.contract_kind !== "result") {
    throw new ProtocolError(`${path}.contract_kind must be result`);
  }
  return asJsonObject({
    contract_kind: "result",
    request_id: requireString(value.request_id, `${path}.request_id`),
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    session_id: requireString(value.session_id, `${path}.session_id`),
    stop_reason: requireString(value.stop_reason, `${path}.stop_reason`, 100),
    assistant_message: requireJsonObject(value.assistant_message, `${path}.assistant_message`),
    usage: requireOptionalJsonObject(value.usage, `${path}.usage`),
    result_ref: requireOptionalResultRef(value.result_ref, `${path}.result_ref`),
    completed_at: requireUtcTimestamp(value.completed_at, `${path}.completed_at`),
  });
}

function requireModelError(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set(["contract_kind", "request_id", "operation_id", "session_id", "code", "message", "retryable", "occurred_at"]),
    path,
    new Set(["contract_kind", "request_id", "operation_id", "session_id", "code", "message", "occurred_at"]),
  );
  if (value.contract_kind !== "result") {
    throw new ProtocolError(`${path}.contract_kind must be result`);
  }
  return asJsonObject({
    contract_kind: "result",
    request_id: requireString(value.request_id, `${path}.request_id`),
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    session_id: requireString(value.session_id, `${path}.session_id`),
    code: requireString(value.code, `${path}.code`),
    message: requireString(value.message, `${path}.message`, 10_000),
    retryable: value.retryable === undefined ? false : requireBoolean(value.retryable, `${path}.retryable`),
    occurred_at: requireUtcTimestamp(value.occurred_at, `${path}.occurred_at`),
  });
}

function requireInvocation(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set([
      "contract_kind",
      "invocation_id",
      "tool_call_id",
      "operation_id",
      "session_id",
      "turn_id",
      "canonical_tool_name",
      "arguments",
      "idempotency_key",
      "sequence",
      "attempt",
      "requested_at",
    ]),
    path,
    new Set([
      "contract_kind",
      "invocation_id",
      "tool_call_id",
      "operation_id",
      "session_id",
      "turn_id",
      "canonical_tool_name",
      "idempotency_key",
      "sequence",
      "requested_at",
    ]),
  );
  if (value.contract_kind !== "request") {
    throw new ProtocolError(`${path}.contract_kind must be request`);
  }
  return asJsonObject({
    contract_kind: "request",
    invocation_id: requireString(value.invocation_id, `${path}.invocation_id`),
    tool_call_id: requireString(value.tool_call_id, `${path}.tool_call_id`),
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    session_id: requireString(value.session_id, `${path}.session_id`),
    turn_id: requireString(value.turn_id, `${path}.turn_id`),
    canonical_tool_name: requireString(value.canonical_tool_name, `${path}.canonical_tool_name`),
    arguments: value.arguments === undefined ? Object.freeze({}) : requireJsonObject(value.arguments, `${path}.arguments`),
    idempotency_key: requireString(value.idempotency_key, `${path}.idempotency_key`),
    sequence: requireSequence(value.sequence, `${path}.sequence`),
    attempt: value.attempt === undefined ? 1 : requireAttempt(value.attempt, `${path}.attempt`),
    requested_at: requireUtcTimestamp(value.requested_at, `${path}.requested_at`),
  });
}

function requireToolResult(value: unknown, path: string, requireErrorStatus: boolean): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set([
      "contract_kind",
      "invocation_id",
      "tool_call_id",
      "operation_id",
      "session_id",
      "status",
      "inline_text",
      "output",
      "result_ref",
      "error_code",
      "error_message",
      "completed_at",
    ]),
    path,
    new Set(["contract_kind", "invocation_id", "tool_call_id", "operation_id", "session_id", "status", "completed_at"]),
  );
  if (value.contract_kind !== "result") {
    throw new ProtocolError(`${path}.contract_kind must be result`);
  }
  const status = requireString(value.status, `${path}.status`);
  if (!["success", "error", "cancelled"].includes(status)) {
    throw new ProtocolError(`${path}.status is invalid`);
  }
  if (requireErrorStatus && status === "success") {
    throw new ProtocolError("tool.error frames require a non-success result");
  }
  const inlineText = requireOptionalInlineText(value.inline_text, `${path}.inline_text`);
  const output = requireOptionalJsonObject(value.output, `${path}.output`);
  const resultRef = requireOptionalResultRef(value.result_ref, `${path}.result_ref`);
  const errorCode = requireOptionalString(value.error_code, `${path}.error_code`);
  const errorMessage = requireOptionalString(value.error_message, `${path}.error_message`, 10_000);
  if (status === "success") {
    if (errorCode !== null || errorMessage !== null) {
      throw new ProtocolError(`${path} successful results cannot include error fields`);
    }
    if (inlineText === null && output === null && resultRef === null) {
      throw new ProtocolError(`${path} successful results require inline_text, output, or result_ref`);
    }
  } else if (errorCode === null || errorMessage === null) {
    throw new ProtocolError(`${path} non-successful results require error_code and error_message`);
  }
  return asJsonObject({
    contract_kind: "result",
    invocation_id: requireString(value.invocation_id, `${path}.invocation_id`),
    tool_call_id: requireString(value.tool_call_id, `${path}.tool_call_id`),
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    session_id: requireString(value.session_id, `${path}.session_id`),
    status,
    inline_text: inlineText,
    output,
    result_ref: resultRef,
    error_code: errorCode,
    error_message: errorMessage,
    completed_at: requireUtcTimestamp(value.completed_at, `${path}.completed_at`),
  });
}

function requireAck(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set(["contract_kind", "operation_id", "session_id", "accepted", "ack_for_type", "detail", "acknowledged_at"]),
    path,
    new Set(["contract_kind", "operation_id", "session_id", "accepted", "ack_for_type", "acknowledged_at"]),
  );
  if (value.contract_kind !== "acknowledgement") {
    throw new ProtocolError(`${path}.contract_kind must be acknowledgement`);
  }
  return asJsonObject({
    contract_kind: "acknowledgement",
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    session_id: requireString(value.session_id, `${path}.session_id`),
    accepted: requireBoolean(value.accepted, `${path}.accepted`),
    ack_for_type: requireString(value.ack_for_type, `${path}.ack_for_type`, 100),
    detail: requireOptionalString(value.detail, `${path}.detail`, 10_000),
    acknowledged_at: requireUtcTimestamp(value.acknowledged_at, `${path}.acknowledged_at`),
  });
}

function requireSnapshot(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set([
      "contract_kind",
      "snapshot_id",
      "operation_id",
      "session_id",
      "sequence",
      "state_digest",
      "result_ref",
      "created_at",
    ]),
    path,
    new Set(["contract_kind", "snapshot_id", "operation_id", "session_id", "sequence", "state_digest", "created_at"]),
  );
  if (value.contract_kind !== "request") {
    throw new ProtocolError(`${path}.contract_kind must be request`);
  }
  const digest = requireHexDigest(value.state_digest, `${path}.state_digest`);
  if (digest === null) {
    throw new ProtocolError(`${path}.state_digest is required`);
  }
  return asJsonObject({
    contract_kind: "request",
    snapshot_id: requireString(value.snapshot_id, `${path}.snapshot_id`),
    operation_id: requireString(value.operation_id, `${path}.operation_id`),
    session_id: requireString(value.session_id, `${path}.session_id`),
    sequence: requireSequence(value.sequence, `${path}.sequence`),
    state_digest: digest,
    result_ref: requireOptionalResultRef(value.result_ref, `${path}.result_ref`),
    created_at: requireUtcTimestamp(value.created_at, `${path}.created_at`),
  });
}

function requireHeartbeat(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set(["contract_kind", "runtime_instance_id", "session_id", "sequence", "sent_at"]),
    path,
    new Set(["contract_kind", "runtime_instance_id", "sequence", "sent_at"]),
  );
  if (value.contract_kind !== "event") {
    throw new ProtocolError(`${path}.contract_kind must be event`);
  }
  return asJsonObject({
    contract_kind: "event",
    runtime_instance_id: requireString(value.runtime_instance_id, `${path}.runtime_instance_id`),
    session_id: requireOptionalString(value.session_id, `${path}.session_id`),
    sequence: requireSequence(value.sequence, `${path}.sequence`),
    sent_at: requireUtcTimestamp(value.sent_at, `${path}.sent_at`),
  });
}

function requireLifecycle(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(
    value,
    new Set([
      "turn_id",
      "message_id",
      "tool_call_id",
      "queue_entry_id",
      "command_id",
      "idempotency_key",
      "kind",
      "state",
      "detail",
      "final_message_id",
    ]),
    path,
    new Set(),
  );
  const turnId = requireOptionalString(value.turn_id, `${path}.turn_id`);
  const messageId = requireOptionalString(value.message_id, `${path}.message_id`);
  const toolCallId = requireOptionalString(value.tool_call_id, `${path}.tool_call_id`);
  const queueEntryId = requireOptionalString(value.queue_entry_id, `${path}.queue_entry_id`);
  const commandId = requireOptionalString(value.command_id, `${path}.command_id`);
  const idempotencyKey = requireOptionalString(value.idempotency_key, `${path}.idempotency_key`);
  const kind = requireOptionalString(value.kind, `${path}.kind`);
  const state = requireOptionalString(value.state, `${path}.state`);
  const finalMessageId = requireOptionalString(value.final_message_id, `${path}.final_message_id`);
  if (kind !== null && !["steering", "followup"].includes(kind)) {
    throw new ProtocolError(`${path}.kind is invalid`);
  }
  if (state !== null && !["accepted", "consumed", "cancelled"].includes(state)) {
    throw new ProtocolError(`${path}.state is invalid`);
  }
  if (!turnId && !messageId && !toolCallId && !queueEntryId) {
    throw new ProtocolError(`${path} requires turn_id, message_id, tool_call_id, or queue_entry_id`);
  }
  return asJsonObject({
    turn_id: turnId,
    message_id: messageId,
    tool_call_id: toolCallId,
    queue_entry_id: queueEntryId,
    command_id: commandId,
    idempotency_key: idempotencyKey,
    kind,
    state,
    detail: requireOptionalString(value.detail, `${path}.detail`, 10_000),
    final_message_id: finalMessageId,
  });
}

function requireAssistantTextDelta(value: unknown, path: string): JsonObject {
  if (!isObject(value)) throw new ProtocolError(`${path} must be an object`);
  assertExactKeys(value, new Set(["turn_id", "message_id", "chunk_index", "text"]), path);
  return asJsonObject({
    turn_id: requireString(value.turn_id, `${path}.turn_id`),
    message_id: requireString(value.message_id, `${path}.message_id`),
    chunk_index: requireSequence(value.chunk_index, `${path}.chunk_index`),
    text: requireString(value.text, `${path}.text`, 10_000),
  });
}

function requireAssistantMessageCompleted(value: unknown, path: string): JsonObject {
  if (!isObject(value)) throw new ProtocolError(`${path} must be an object`);
  assertExactKeys(value, new Set(["turn_id", "message_id", "chunk_count"]), path);
  return asJsonObject({
    turn_id: requireString(value.turn_id, `${path}.turn_id`),
    message_id: requireString(value.message_id, `${path}.message_id`),
    chunk_count: requireSequence(value.chunk_count, `${path}.chunk_count`),
  });
}

const MODEL_GRANT_APIS = new Set(["openai-completions", "anthropic-messages"]);

const MODEL_GRANT_KEYS = new Set([
  "session_id",
  "provider_id",
  "model_id",
  "api",
  "base_url",
  "api_key",
  "name",
  "reasoning",
  "input",
  "context_window",
  "max_tokens",
]);

function requireModelGrant(value: unknown, path: string): JsonObject {
  if (!isObject(value)) {
    throw new ProtocolError(`${path} must be an object`);
  }
  assertExactKeys(value, MODEL_GRANT_KEYS, path);
  const api = requireString(value.api, `${path}.api`, 64);
  if (!MODEL_GRANT_APIS.has(api)) {
    throw new ProtocolError(`${path}.api is unsupported`);
  }
  // base_url is optional: a provider id known to the SDK's builtin catalog
  // falls back to its canonical endpoint; custom providers must send one.
  const baseUrl = value.base_url === null || value.base_url === undefined
    ? null
    : requireString(value.base_url, `${path}.base_url`, 2048);
  if (baseUrl !== null && !/^https?:\/\//u.test(baseUrl)) {
    throw new ProtocolError(`${path}.base_url must be an http(s) URL`);
  }
  if (
    !Array.isArray(value.input)
    || value.input.length === 0
    || value.input.some((item) => item !== "text" && item !== "image")
  ) {
    throw new ProtocolError(`${path}.input is invalid`);
  }
  if (typeof value.reasoning !== "boolean") {
    throw new ProtocolError(`${path}.reasoning must be a boolean`);
  }
  const contextWindow = requireWireInteger(value.context_window, `${path}.context_window`, 1);
  const maxTokens = requireWireInteger(value.max_tokens, `${path}.max_tokens`, 1);
  if (maxTokens > contextWindow) {
    throw new ProtocolError(`${path}.max_tokens must fit within ${path}.context_window`);
  }
  return {
    session_id: requireString(value.session_id, `${path}.session_id`, 100),
    provider_id: requireString(value.provider_id, `${path}.provider_id`),
    model_id: requireString(value.model_id, `${path}.model_id`),
    api,
    base_url: baseUrl,
    // The only credential field legal anywhere on the runtime wire.
    api_key: requireString(value.api_key, `${path}.api_key`, 4096),
    name: requireString(value.name, `${path}.name`),
    reasoning: value.reasoning,
    input: [...value.input],
    context_window: contextWindow,
    max_tokens: maxTokens,
  };
}

function validatePayload(type: FrameType, payload: unknown): JsonObject {
  if (!isObject(payload)) {
    throw new ProtocolError("payload must be an object");
  }
  if (type !== "model.grant") {
    assertNoForbiddenSecretFields(payload, "payload");
  }

  switch (type) {
    case "model.grant":
      assertExactKeys(payload, new Set(["grant"]), "payload");
      return asJsonObject({ grant: requireModelGrant(payload.grant, "payload.grant") });
    case "runtime.start_turn":
      assertExactKeys(payload, new Set(["turn"]), "payload");
      return asJsonObject({ turn: requireTurn(payload.turn, "payload.turn") });
    case "runtime.cancel":
      assertExactKeys(payload, new Set(["cancel"]), "payload");
      return asJsonObject({ cancel: requireCancel(payload.cancel, "payload.cancel") });
    case "runtime.enqueue_steering":
      assertExactKeys(payload, new Set(["steering"]), "payload");
      return asJsonObject({ steering: requireQueuedCommand(payload.steering, "payload.steering") });
    case "runtime.enqueue_followup":
      assertExactKeys(payload, new Set(["followup"]), "payload");
      return asJsonObject({ followup: requireQueuedCommand(payload.followup, "payload.followup") });
    case "runtime.navigate_tree":
      assertExactKeys(payload, new Set(["navigate"]), "payload");
      return asJsonObject({ navigate: requireNavigateTree(payload.navigate, "payload.navigate") });
    case "runtime.compact":
      assertExactKeys(payload, new Set(["compact"]), "payload");
      return asJsonObject({ compact: requireCompact(payload.compact, "payload.compact") });
    case "runtime.resolve_approval":
      assertExactKeys(payload, new Set(["resolution"]), "payload");
      return asJsonObject({ resolution: requireResolution(payload.resolution, "payload.resolution") });
    case "runtime.restore":
      assertExactKeys(
        payload,
        new Set(["restore_sequence", "snapshot_ref", "pending_invocation_id", "restore_state", "session_state", "source_operation_id", "adapter_facts"]),
        "payload",
        new Set(["restore_sequence"]),
      );
      const restoreState = payload.restore_state === undefined || payload.restore_state === null
        ? null
        : requireRestoreState(payload.restore_state, "payload.restore_state");
      const pendingInvocationId = requireOptionalString(payload.pending_invocation_id, "payload.pending_invocation_id");
      const restoredInvocation = restoreState && isObject(restoreState.pending_invocation)
        ? restoreState.pending_invocation
        : null;
      if (restoredInvocation && pendingInvocationId !== restoredInvocation.invocation_id) {
        throw new ProtocolError("payload restore pending invocation correlation mismatch");
      }
      return asJsonObject({
        restore_sequence: requireSequence(payload.restore_sequence, "payload.restore_sequence"),
        snapshot_ref: requireOptionalResultRef(payload.snapshot_ref, "payload.snapshot_ref"),
        pending_invocation_id: pendingInvocationId,
        restore_state: restoreState,
        session_state: payload.session_state === undefined || payload.session_state === null
          ? null
          : requirePlatformSessionState(payload.session_state, "payload.session_state"),
        source_operation_id: requireOptionalString(payload.source_operation_id, "payload.source_operation_id"),
        adapter_facts: payload.adapter_facts === undefined || payload.adapter_facts === null
          ? null
          : requireJsonObject(payload.adapter_facts, "payload.adapter_facts"),
      });
    case "runtime.close_session":
      assertExactKeys(payload, new Set(["reason"]), "payload");
      return asJsonObject({ reason: requireString(payload.reason, "payload.reason") });
    case "model.delta":
      assertExactKeys(payload, new Set(["delta"]), "payload");
      return asJsonObject({ delta: requireModelDelta(payload.delta, "payload.delta") });
    case "model.completion":
      assertExactKeys(payload, new Set(["completion"]), "payload");
      return asJsonObject({ completion: requireModelCompletion(payload.completion, "payload.completion") });
    case "model.error":
      assertExactKeys(payload, new Set(["error"]), "payload");
      return asJsonObject({ error: requireModelError(payload.error, "payload.error") });
    case "tool.result":
      assertExactKeys(payload, new Set(["result"]), "payload");
      return asJsonObject({ result: requireToolResult(payload.result, "payload.result", false) });
    case "tool.error":
      assertExactKeys(payload, new Set(["result"]), "payload");
      return asJsonObject({ result: requireToolResult(payload.result, "payload.result", true) });
    case "runtime.ack":
      assertExactKeys(payload, new Set(["ack"]), "payload");
      return asJsonObject({ ack: requireAck(payload.ack, "payload.ack") });
    case "model.sample":
      assertExactKeys(payload, new Set(["request"]), "payload");
      return asJsonObject({ request: requireModelRequest(payload.request, "payload.request") });
    case "tool.invoke":
      assertExactKeys(payload, new Set(["invocation"]), "payload");
      return asJsonObject({ invocation: requireInvocation(payload.invocation, "payload.invocation") });
    case "runtime.snapshot_candidate":
      assertExactKeys(payload, new Set(["snapshot"]), "payload");
      return asJsonObject({ snapshot: requireSnapshot(payload.snapshot, "payload.snapshot") });
    case "runtime.session_state":
      assertExactKeys(payload, new Set(["session_state"]), "payload");
      return asJsonObject({ session_state: requirePlatformSessionStateEvent(payload.session_state, "payload.session_state") });
    case "runtime.heartbeat":
      assertExactKeys(payload, new Set(["heartbeat"]), "payload");
      return asJsonObject({ heartbeat: requireHeartbeat(payload.heartbeat, "payload.heartbeat") });
    case "turn.started":
    case "turn.completed":
    case "turn.failed":
    case "message.started":
    case "message.completed":
    case "tool.started":
    case "tool.completed":
    case "queue.accepted":
    case "queue.consumed":
      return requireLifecycle(payload, "payload");
    case "assistant.text.delta":
      return requireAssistantTextDelta(payload, "payload");
    case "assistant.message.completed":
      return requireAssistantMessageCompleted(payload, "payload");
    default: {
      const _exhaustive: never = type;
      throw new ProtocolError(`unknown frame type: ${_exhaustive}`);
    }
  }
}

function correlateEnvelope(frame: RuntimeFrame): void {
  const walk = (value: JsonValue, path: string): void => {
    if (Array.isArray(value)) {
      value.forEach((item, index) => walk(item, `${path}[${index}]`));
      return;
    }
    if (!isObject(value)) {
      return;
    }
    if ("session_id" in value && value.session_id !== null && value.session_id !== frame.session_id) {
      throw new ProtocolError(`${path}.session_id does not match envelope.session_id`);
    }
    if ("operation_id" in value && value.operation_id !== null && value.operation_id !== frame.operation_id) {
      throw new ProtocolError(`${path}.operation_id does not match envelope.operation_id`);
    }
    for (const [key, nested] of Object.entries(value)) {
      if (OPAQUE_CORRELATION_KEYS.has(key)) {
        continue;
      }
      walk(nested as JsonValue, `${path}.${key}`);
    }
  };
  walk(frame.payload, "payload");
}

export function isFrameType(value: unknown): value is FrameType {
  return typeof value === "string" && (FRAME_TYPES as readonly string[]).includes(value);
}

/** Shared strict validator used by decodeFrame and encodeFrame. */
export function validateRuntimeFrame(value: unknown): RuntimeFrame {
  if (!isObject(value)) {
    throw new ProtocolError("control frame must be a JSON object");
  }
  assertSafeJsonNumbers(value, "envelope");
  assertExactKeys(value, ENVELOPE_KEYS, "envelope");
  // model.grant is the single narrow exemption to the secret-free frame
  // invariant: it is the only frame allowed to carry one api_key, and only
  // inside the strictly validated payload.grant envelope below.
  if (value.type !== "model.grant") {
    assertNoForbiddenSecretFields(value, "envelope");
  }
  if (value.schema_version !== SCHEMA_VERSION) {
    throw new ProtocolError(`unknown schema_version: ${String(value.schema_version)}`);
  }
  if (!isFrameType(value.type)) {
    throw new ProtocolError(`unknown frame type: ${String(value.type)}`);
  }
  const frame: RuntimeFrame = Object.freeze({
    schema_version: SCHEMA_VERSION,
    frame_id: requireString(value.frame_id, "frame_id"),
    correlation_id: requireString(value.correlation_id, "correlation_id"),
    session_id: requireString(value.session_id, "session_id"),
    operation_id: requireString(value.operation_id, "operation_id"),
    sequence: requireSequence(value.sequence, "sequence"),
    type: value.type,
    sent_at: requireUtcTimestamp(value.sent_at, "sent_at"),
    payload: validatePayload(value.type, value.payload),
  });
  if (frame.type === "runtime.restore") {
    const state = isObject(frame.payload.restore_state) ? frame.payload.restore_state : null;
    const invocation = state && isObject(state.pending_invocation) ? state.pending_invocation : null;
    if (invocation && invocation.session_id !== frame.session_id) {
      throw new ProtocolError("restore session correlation mismatch");
    }
    const sessionState = isObject(frame.payload.session_state) ? frame.payload.session_state : null;
    if (
      sessionState
      && sessionState.session_id !== frame.session_id
    ) {
      throw new ProtocolError("restore session-state correlation mismatch");
    }
    if (sessionState && sessionState.operation_id !== frame.operation_id) {
      const sourceOperationId = typeof frame.payload.source_operation_id === "string"
        ? frame.payload.source_operation_id
        : null;
      if (sourceOperationId === null || sourceOperationId !== sessionState.operation_id) {
        throw new ProtocolError("restore session-state operation correlation mismatch");
      }
    }
  }
  if (frame.type === "runtime.session_state") {
    const sessionState = isObject(frame.payload.session_state) ? frame.payload.session_state : null;
    if (
      !sessionState
      || sessionState.session_id !== frame.session_id
      || sessionState.operation_id !== frame.operation_id
    ) {
      throw new ProtocolError("session-state correlation mismatch");
    }
  }
  correlateEnvelope(frame);
  return frame;
}

export function decodeFrame(raw: Uint8Array | Buffer | string): RuntimeFrame {
  let bytes: Uint8Array;
  if (typeof raw === "string") {
    bytes = Buffer.from(raw, "utf8");
  } else if (Buffer.isBuffer(raw)) {
    bytes = raw;
  } else {
    bytes = raw;
  }

  if (bytes.byteLength > MAX_CONTROL_FRAME_BYTES) {
    throw new ProtocolError("control frame exceeds 1 MiB before JSON decode");
  }

  let text: string;
  try {
    text = utf8Decoder.decode(bytes);
  } catch {
    throw new ProtocolError("control frame is not valid UTF-8");
  }

  let parsed: unknown;
  try {
    // JSON.parse already rejects bare NaN/Infinity constants. Do not regex-scan
    // the raw text — legitimate prompts may mention "NaN" or "Infinity".
    parsed = JSON.parse(text);
  } catch {
    throw new ProtocolError("control frame is not valid JSON");
  }

  return validateRuntimeFrame(parsed);
}

export function encodeFrame(frame: RuntimeFrame | Record<string, unknown>): Buffer {
  const validated = validateRuntimeFrame(frame);
  const normalized = sortKeysDeep({
    schema_version: validated.schema_version,
    frame_id: validated.frame_id,
    correlation_id: validated.correlation_id,
    session_id: validated.session_id,
    operation_id: validated.operation_id,
    sequence: validated.sequence,
    type: validated.type,
    sent_at: validated.sent_at,
    payload: validated.payload,
  });
  // Keep the model.grant exemption symmetric for encode/decode.  The grant is
  // validated above and is the only private frame permitted to carry api_key.
  if (validated.type !== "model.grant") {
    assertNoForbiddenSecretFields(normalized, "envelope");
  }
  const encoded = Buffer.from(JSON.stringify(normalized), "utf8");
  if (encoded.byteLength > MAX_CONTROL_FRAME_BYTES) {
    throw new ProtocolError("encoded control frame exceeds 1 MiB");
  }
  return encoded;
}

export function publicEnvelopeKeys(): readonly string[] {
  return Object.freeze([...ENVELOPE_KEYS]);
}
