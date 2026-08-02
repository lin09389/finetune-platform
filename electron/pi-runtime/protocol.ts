/**
 * Wire DTO/decoder mirror for agent.pi.runtime.v1.
 *
 * This module intentionally imports neither Electron APIs nor networking code.
 * It only validates and round-trips control frames.
 */

export const SCHEMA_VERSION = "agent.pi.runtime.v1" as const;
export const MAX_CONTROL_FRAME_BYTES = 1_048_576;
export const MAX_INLINE_TEXT_BYTES = 65_536;

export const FRAME_TYPES = [
  "runtime.start_turn",
  "runtime.cancel",
  "runtime.enqueue_steering",
  "runtime.enqueue_followup",
  "runtime.resolve_approval",
  "runtime.restore",
  "runtime.close_session",
  "model.delta",
  "model.completion",
  "model.error",
  "tool.result",
  "tool.error",
  "runtime.ack",
  "model.sample",
  "tool.invoke",
  "runtime.snapshot_candidate",
  "runtime.heartbeat",
  "turn.started",
  "turn.completed",
  "turn.failed",
  "message.started",
  "message.completed",
  "tool.started",
  "tool.completed",
  "queue.accepted",
  "queue.consumed",
] as const;

export type FrameType = (typeof FRAME_TYPES)[number];

export type JsonPrimitive = string | number | boolean | null;
export type JsonValue = JsonPrimitive | JsonObject | JsonValue[];
export type JsonObject = { readonly [key: string]: JsonValue };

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

const FORBIDDEN_SECRET_KEYS = new Set([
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

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function assertNoSecretKeys(value: unknown, path: string): void {
  if (Array.isArray(value)) {
    value.forEach((item, index) => assertNoSecretKeys(item, `${path}[${index}]`));
    return;
  }
  if (!isObject(value)) {
    return;
  }
  for (const [key, nested] of Object.entries(value)) {
    const normalized = key.toLowerCase().replace(/-/g, "_");
    if (
      FORBIDDEN_SECRET_KEYS.has(normalized) ||
      normalized.includes("api_key") ||
      normalized.includes("token") ||
      normalized.includes("secret") ||
      normalized.includes("password") ||
      normalized.includes("credential")
    ) {
      throw new ProtocolError(`secret-bearing field ${key} is forbidden at ${path}`);
    }
    assertNoSecretKeys(nested, `${path}.${key}`);
  }
}

function assertExactKeys(value: Record<string, unknown>, allowed: ReadonlySet<string>, path: string): void {
  for (const key of Object.keys(value)) {
    if (!allowed.has(key)) {
      throw new ProtocolError(`unknown field ${key} at ${path}`);
    }
  }
}

function requireString(value: unknown, path: string): string {
  if (typeof value !== "string" || value.length < 1 || value.length > 200) {
    throw new ProtocolError(`${path} must be a non-empty string <= 200 chars`);
  }
  return value;
}

function requireSequence(value: unknown, path: string): number {
  if (typeof value !== "number" || !Number.isInteger(value) || value < 0) {
    throw new ProtocolError(`${path} must be a non-negative integer`);
  }
  return value;
}

function requireUtcTimestamp(value: unknown, path: string): string {
  if (typeof value !== "string") {
    throw new ProtocolError(`${path} must be a UTC timestamp string`);
  }
  if (!/(Z|[+]00:00)$/.test(value)) {
    throw new ProtocolError(`${path} must be UTC`);
  }
  const parsed = Date.parse(value);
  if (Number.isNaN(parsed)) {
    throw new ProtocolError(`${path} is not a valid timestamp`);
  }
  return value.endsWith("+00:00") ? `${value.slice(0, -6)}Z` : value;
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
  return value;
}

function decodePayload(type: FrameType, payload: unknown): JsonObject {
  if (!isObject(payload)) {
    throw new ProtocolError("payload must be an object");
  }
  assertNoSecretKeys(payload, "payload");

  switch (type) {
    case "runtime.start_turn":
      assertExactKeys(payload, new Set(["turn"]), "payload");
      break;
    case "runtime.cancel":
      assertExactKeys(payload, new Set(["cancel"]), "payload");
      break;
    case "runtime.enqueue_steering":
      assertExactKeys(payload, new Set(["steering"]), "payload");
      break;
    case "runtime.enqueue_followup":
      assertExactKeys(payload, new Set(["followup"]), "payload");
      break;
    case "runtime.resolve_approval":
      assertExactKeys(payload, new Set(["resolution"]), "payload");
      break;
    case "runtime.restore":
      assertExactKeys(payload, new Set(["restore_sequence", "snapshot_ref", "pending_invocation_id"]), "payload");
      if (typeof payload.restore_sequence !== "number" || !Number.isInteger(payload.restore_sequence) || payload.restore_sequence < 0) {
        throw new ProtocolError("payload.restore_sequence must be a non-negative integer");
      }
      break;
    case "runtime.close_session":
      assertExactKeys(payload, new Set(["reason"]), "payload");
      requireString(payload.reason, "payload.reason");
      break;
    case "model.delta":
      assertExactKeys(payload, new Set(["delta"]), "payload");
      break;
    case "model.completion":
      assertExactKeys(payload, new Set(["completion"]), "payload");
      break;
    case "model.error":
      assertExactKeys(payload, new Set(["error"]), "payload");
      break;
    case "tool.result":
    case "tool.error":
      assertExactKeys(payload, new Set(["result"]), "payload");
      if (!isObject(payload.result)) {
        throw new ProtocolError("payload.result must be an object");
      }
      if (typeof payload.result.inline_text === "string") {
        const bytes = Buffer.byteLength(payload.result.inline_text, "utf8");
        if (bytes > MAX_INLINE_TEXT_BYTES) {
          throw new ProtocolError("inline tool result exceeds bound; use result_ref");
        }
      }
      if (type === "tool.error" && payload.result.status === "success") {
        throw new ProtocolError("tool.error frames require a non-success result");
      }
      break;
    case "runtime.ack":
      assertExactKeys(payload, new Set(["ack"]), "payload");
      break;
    case "model.sample":
      assertExactKeys(payload, new Set(["request"]), "payload");
      break;
    case "tool.invoke":
      assertExactKeys(payload, new Set(["invocation"]), "payload");
      break;
    case "runtime.snapshot_candidate":
      assertExactKeys(payload, new Set(["snapshot"]), "payload");
      break;
    case "runtime.heartbeat":
      assertExactKeys(payload, new Set(["heartbeat"]), "payload");
      break;
    case "turn.started":
    case "turn.completed":
    case "turn.failed":
    case "message.started":
    case "message.completed":
    case "tool.started":
    case "tool.completed":
    case "queue.accepted":
    case "queue.consumed":
      assertExactKeys(
        payload,
        new Set(["turn_id", "message_id", "tool_call_id", "queue_entry_id", "detail"]),
        "payload",
      );
      break;
    default: {
      const _exhaustive: never = type;
      throw new ProtocolError(`unknown frame type: ${_exhaustive}`);
    }
  }

  return freezeJson(payload as JsonObject) as JsonObject;
}

export function isFrameType(value: unknown): value is FrameType {
  return typeof value === "string" && (FRAME_TYPES as readonly string[]).includes(value);
}

export function decodeFrame(raw: Uint8Array | Buffer | string): RuntimeFrame {
  let bytes: Buffer;
  if (typeof raw === "string") {
    bytes = Buffer.from(raw, "utf8");
  } else if (Buffer.isBuffer(raw)) {
    bytes = raw;
  } else {
    bytes = Buffer.from(raw);
  }

  if (bytes.byteLength > MAX_CONTROL_FRAME_BYTES) {
    throw new ProtocolError("control frame exceeds 1 MiB before JSON decode");
  }

  let text: string;
  try {
    text = bytes.toString("utf8");
  } catch {
    throw new ProtocolError("control frame is not valid UTF-8");
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    throw new ProtocolError("control frame is not valid JSON");
  }

  if (!isObject(parsed)) {
    throw new ProtocolError("control frame must be a JSON object");
  }
  assertExactKeys(parsed, ENVELOPE_KEYS, "envelope");
  assertNoSecretKeys(parsed, "envelope");

  if (parsed.schema_version !== SCHEMA_VERSION) {
    throw new ProtocolError(`unknown schema_version: ${String(parsed.schema_version)}`);
  }
  if (!isFrameType(parsed.type)) {
    throw new ProtocolError(`unknown frame type: ${String(parsed.type)}`);
  }

  const frame: RuntimeFrame = Object.freeze({
    schema_version: SCHEMA_VERSION,
    frame_id: requireString(parsed.frame_id, "frame_id"),
    correlation_id: requireString(parsed.correlation_id, "correlation_id"),
    session_id: requireString(parsed.session_id, "session_id"),
    operation_id: requireString(parsed.operation_id, "operation_id"),
    sequence: requireSequence(parsed.sequence, "sequence"),
    type: parsed.type,
    sent_at: requireUtcTimestamp(parsed.sent_at, "sent_at"),
    payload: decodePayload(parsed.type, parsed.payload),
  });
  return frame;
}

export function encodeFrame(frame: RuntimeFrame): Buffer {
  const normalized = sortKeysDeep({
    schema_version: frame.schema_version,
    frame_id: frame.frame_id,
    correlation_id: frame.correlation_id,
    session_id: frame.session_id,
    operation_id: frame.operation_id,
    sequence: frame.sequence,
    type: frame.type,
    sent_at: frame.sent_at.endsWith("+00:00") ? `${frame.sent_at.slice(0, -6)}Z` : frame.sent_at,
    payload: frame.payload,
  });
  const encoded = Buffer.from(JSON.stringify(normalized), "utf8");
  if (encoded.byteLength > MAX_CONTROL_FRAME_BYTES) {
    throw new ProtocolError("encoded control frame exceeds 1 MiB");
  }
  const lowered = encoded.toString("utf8").toLowerCase();
  for (const needle of ["runtime_token", "api_key", "authorization", "bearer ", "provider_secret"]) {
    if (lowered.includes(needle)) {
      throw new ProtocolError("encoded frame must not contain secret fields");
    }
  }
  return encoded;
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

export function publicEnvelopeKeys(): readonly string[] {
  return Object.freeze([...ENVELOPE_KEYS]);
}
