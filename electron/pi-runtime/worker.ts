/**
 * Authenticated Pi utility worker.
 *
 * The worker owns the in-process Pi Agent loop, but not provider selection,
 * credentials, filesystem access, process execution, or authorization.  All
 * model sampling and tool execution remain RPCs to Python's durable boundary.
 */

import WebSocket from "ws";
import {
  decodeFrame,
  encodeFrame,
  FRAME_TYPES,
  MAX_CONTROL_FRAME_BYTES,
  ProtocolError,
  RuntimeFrame,
  SCHEMA_VERSION,
} from "./protocol";
import { CodingAgentHost } from "./coding-agent-host";
import { modelGrantFromPayload, type ModelGrant } from "./native-model-runtime";
import { PiTurnHost } from "./turn-host";

const HANDSHAKE_SCHEMA_VERSION = "agent.pi.runtime.handshake.v1" as const;
const PI_RUNTIME_VERSION = "0.83.0" as const;
const MAX_QUEUE_SIZE = 64;
const DEFAULT_HEARTBEAT_INTERVAL_MS = 5_000;
const DEFAULT_RECONNECT_INITIAL_MS = 250;
const DEFAULT_RECONNECT_MAX_MS = 5_000;
const CLOSE_NORMAL = 1000;
const CLOSE_PROTOCOL_ERROR = 4406;
const CLOSE_TOO_LARGE = 4409;
const CLOSE_BACKPRESSURE = 4429;
const PI_TO_PYTHON_TYPES = new Set([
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
]);
const PYTHON_TO_PI_TYPES = new Set([
  "runtime.start_turn",
  "runtime.cancel",
  "runtime.enqueue_steering",
  "runtime.enqueue_followup",
  "runtime.navigate_tree",
  "runtime.compact",
  "runtime.resolve_approval",
  "runtime.restore",
  "runtime.close_session",
  // Session-scoped provider credential push (Task 16F); transport-only.
  "model.grant",
  "model.delta",
  "model.completion",
  "model.error",
  "tool.result",
  "tool.error",
  "runtime.ack",
]);
const DIRECTED_FRAME_TYPES = new Set([...PI_TO_PYTHON_TYPES, ...PYTHON_TO_PI_TYPES]);
if (DIRECTED_FRAME_TYPES.size !== FRAME_TYPES.length
  || FRAME_TYPES.some((frameType) => !DIRECTED_FRAME_TYPES.has(frameType))) {
  throw new Error("agent.pi.runtime.v1 frame directions must be exhaustive and disjoint");
}
const ALLOWED_PI_RUNTIME_ENV_KEYS = new Set([
  "PI_RUNTIME_WS_URL",
  "PI_RUNTIME_TOKEN",
  "PI_RUNTIME_INSTANCE_ID",
  "PI_RUNTIME_PROCESS_BINDING_ID",
  "PI_RUNTIME_VERSION",
  "PI_RUNTIME_HEARTBEAT_INTERVAL_MS",
  "PI_RUNTIME_RECONNECT_INITIAL_MS",
  "PI_RUNTIME_RECONNECT_MAX_MS",
]);

type SessionHostName = "core" | "coding-agent";

type ParentPortLike = {
  on(event: "message", listener: (message: unknown) => void): void;
  postMessage(message: unknown): void;
};

type WorkerProcess = NodeJS.Process & { parentPort?: ParentPortLike };

const parentPort = (process as WorkerProcess).parentPort;
const runtimeProcess = process.env;

function integerEnv(name: string, fallback: number, minimum: number, maximum: number): number {
  const raw = runtimeProcess[name];
  if (raw === undefined || raw === "") return fallback;
  const value = Number(raw);
  if (!Number.isInteger(value) || value < minimum || value > maximum) {
    throw new Error("invalid worker timing configuration");
  }
  return value;
}

function requiredEnv(name: string): string {
  const value = runtimeProcess[name]?.trim();
  if (!value) throw new Error("worker configuration is incomplete");
  return value;
}

function sessionHostFromEnvironment(): SessionHostName {
  const value = (runtimeProcess.PI_SESSION_HOST || "coding-agent").trim().toLowerCase();
  if (value === "coding-agent") return value;
  throw Object.assign(new Error("Pi session host selection is invalid; only Coding Agent SDK is supported"), {
    code: "PI_SESSION_HOST_INVALID",
  });
}

function providerCredentialKey(key: string): boolean {
  if (key.startsWith("PI_RUNTIME_")) return !ALLOWED_PI_RUNTIME_ENV_KEYS.has(key);
  return /^(?:OPENAI|ANTHROPIC|DEEPSEEK|GEMINI|MISTRAL|COHERE|GROQ|XAI|AZURE_|AWS_|GOOGLE_|HF_|HUGGINGFACE_|TOGETHER_|PERPLEXITY_)/i.test(key)
    || /(?:API[_-]?KEY|ACCESS[_-]?KEY|SECRET|PASSWORD|CREDENTIAL|AUTH[_-]?TOKEN|JWT_SECRET|INTERNAL_SERVICE|INFERENCE_INTERNAL)/i.test(key);
}

function assertMinimalEnvironment(): void {
  if (Object.keys(runtimeProcess).some(providerCredentialKey)) {
    throw Object.assign(new Error("worker environment contains a provider credential"), {
      code: "PI_RUNTIME_ENV_FORBIDDEN",
    });
  }
}

function status(value: Record<string, unknown>): void {
  const safe = JSON.stringify(value);
  if (parentPort) {
    parentPort.postMessage(value);
  } else {
    process.stdout.write(`${safe}\n`);
  }
}

function isLoopbackUrl(raw: string): boolean {
  try {
    const url = new URL(raw);
    if (url.protocol !== "ws:" && url.protocol !== "wss:") return false;
    if (url.username || url.password) return false;
    if (url.searchParams.has("token") || url.searchParams.has("runtime_token")) return false;
    return url.hostname === "127.0.0.1" || url.hostname === "[::1]" || url.hostname === "localhost";
  } catch (_error) {
    return false;
  }
}

function exactKeys(value: unknown, keys: readonly string[]): value is Record<string, unknown> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const actual = Object.keys(value);
  return actual.length === keys.length && actual.every((key) => keys.includes(key));
}

function isAcceptedHandshake(value: unknown, runtimeInstanceId: string, processBindingId: string): boolean {
  if (!exactKeys(value, [
    "type",
    "schema_version",
    "runtime_instance_id",
    "process_binding_id",
    "protocol_version",
    "capabilities",
  ])) return false;
  const message = value as Record<string, unknown>;
  if (message.type !== "runtime.handshake.accepted" || message.schema_version !== HANDSHAKE_SCHEMA_VERSION) return false;
  if (message.runtime_instance_id !== runtimeInstanceId || message.process_binding_id !== processBindingId) return false;
  if (message.protocol_version !== SCHEMA_VERSION) return false;
  const capabilities = message.capabilities;
  if (!exactKeys(capabilities, [
    "protocol_version",
    "tool_execution",
    "supports_steering",
    "supports_followup",
    "supports_approval_resume",
    "supports_snapshots",
  ])) return false;
  const negotiated = capabilities as Record<string, unknown>;
  return negotiated.protocol_version === SCHEMA_VERSION
    && negotiated.tool_execution === "sequential"
    && negotiated.supports_steering === true
    && negotiated.supports_followup === true
    && negotiated.supports_approval_resume === true
    && negotiated.supports_snapshots === true;
}

function handshakeMessage(runtimeInstanceId: string, processBindingId: string): string {
  return JSON.stringify({
    type: "runtime.handshake",
    schema_version: HANDSHAKE_SCHEMA_VERSION,
    runtime: {
      runtime_name: "pi",
      runtime_version: PI_RUNTIME_VERSION,
      instance_id: runtimeInstanceId,
      process_binding_id: processBindingId,
    },
    capabilities: {
      protocol_version: SCHEMA_VERSION,
      tool_execution: "sequential",
      supports_steering: true,
      supports_followup: true,
      supports_approval_resume: true,
      supports_snapshots: true,
    },
  });
}

function heartbeatFrame(runtimeInstanceId: string, sequence: number): RuntimeFrame {
  const sentAt = new Date().toISOString();
  return {
    schema_version: SCHEMA_VERSION,
    frame_id: `runtime-heartbeat-${runtimeInstanceId}-${sequence}`,
    correlation_id: `runtime-heartbeat-correlation-${runtimeInstanceId}-${sequence}`,
    session_id: `runtime-session-${runtimeInstanceId}`,
    operation_id: "runtime-heartbeat",
    sequence,
    type: "runtime.heartbeat",
    sent_at: sentAt,
    payload: {
      heartbeat: {
        contract_kind: "event",
        runtime_instance_id: runtimeInstanceId,
        sequence,
        sent_at: sentAt,
      },
    },
  };
}

class PiTransportWorker {
  private readonly websocketUrl: string;
  private readonly token: string;
  private readonly runtimeInstanceId: string;
  private readonly processBindingId: string;
  private readonly heartbeatIntervalMs: number;
  private readonly reconnectInitialMs: number;
  private readonly reconnectMaxMs: number;
  private socket: WebSocket | null = null;
  private heartbeatTimer: NodeJS.Timeout | null = null;
  private reconnectTimer: NodeJS.Timeout | null = null;
  private readonly outboundQueue: Buffer[] = [];
  private readonly inboundQueue: Buffer[] = [];
  private processingInbound = false;
  private sendingOutbound = false;
  private handshakeAccepted = false;
  private heartbeatSequence = 0;
  private reconnectAttempt = 0;
  private connectionAttempt = 0;
  private closing = false;
  private fatal = false;
  private exited = false;
  private activeTurnHost: PiTurnHost | null = null;
  private readonly codingHosts = new Map<string, CodingAgentHost>();
  private activeCodingSessionId: string | null = null;
  private readonly modelGrants = new Map<string, ModelGrant>();
  private codingHostTeardown: Promise<void> | null = null;
  private readonly sessionHost: SessionHostName;
  private activeRestoreReady: Promise<void> | null = null;

  constructor() {
    assertMinimalEnvironment();
    this.sessionHost = sessionHostFromEnvironment();
    this.websocketUrl = requiredEnv("PI_RUNTIME_WS_URL");
    this.token = requiredEnv("PI_RUNTIME_TOKEN");
    delete runtimeProcess.PI_RUNTIME_TOKEN;
    this.runtimeInstanceId = requiredEnv("PI_RUNTIME_INSTANCE_ID");
    this.processBindingId = requiredEnv("PI_RUNTIME_PROCESS_BINDING_ID");
    if (runtimeProcess.PI_RUNTIME_VERSION && runtimeProcess.PI_RUNTIME_VERSION !== PI_RUNTIME_VERSION) {
      throw new Error("unsupported Pi runtime version");
    }
    if (!isLoopbackUrl(this.websocketUrl)) {
      throw new Error("Pi runtime WebSocket must use a loopback URL");
    }
    this.heartbeatIntervalMs = integerEnv(
      "PI_RUNTIME_HEARTBEAT_INTERVAL_MS",
      DEFAULT_HEARTBEAT_INTERVAL_MS,
      10,
      300_000,
    );
    this.reconnectInitialMs = integerEnv(
      "PI_RUNTIME_RECONNECT_INITIAL_MS",
      DEFAULT_RECONNECT_INITIAL_MS,
      10,
      60_000,
    );
    this.reconnectMaxMs = integerEnv(
      "PI_RUNTIME_RECONNECT_MAX_MS",
      DEFAULT_RECONNECT_MAX_MS,
      this.reconnectInitialMs,
      300_000,
    );
  }

  start(): void {
    this.connect();
  }

  close(): void {
    if (this.closing) return;
    this.closing = true;
    this.closeActiveTurnHost();
    this.activeTurnHost = null;
    const codingTeardown = this.closeAllCodingHosts();
    this.activeRestoreReady = null;
    this.clearReconnectTimer();
    this.clearHeartbeatTimer();
    if (!this.socket || this.socket.readyState === WebSocket.CLOSED) {
      void codingTeardown.then(() => this.finish(0));
      return;
    }
    this.socket.close(CLOSE_NORMAL, "runtime worker closing");
  }

  sendFrame(value: unknown): void {
    if (this.closing || this.fatal) return;
    let encoded: Buffer;
    let frame: RuntimeFrame;
    try {
      encoded = encodeFrame(value as RuntimeFrame);
      frame = decodeFrame(encoded);
    } catch (error) {
      this.safeProtocolFailure(error, "outbound");
      return;
    }
    if (!PI_TO_PYTHON_TYPES.has(frame.type)) {
      this.safeProtocolFailure(new ProtocolError(`runtime frame direction is invalid: ${frame.type}`), "outbound");
      return;
    }
    if (this.outboundQueue.length >= MAX_QUEUE_SIZE) {
      this.rejectBackpressure();
      return;
    }
    this.outboundQueue.push(encoded);
    this.flushOutbound();
  }

  private connect(): void {
    if (this.closing || this.fatal) return;
    this.connectionAttempt += 1;
    status({ type: "connecting", connection_attempt: this.connectionAttempt });
    let socket: WebSocket;
    try {
      socket = new WebSocket(this.websocketUrl, {
        headers: { Authorization: `Bearer ${this.token}` },
        maxPayload: MAX_CONTROL_FRAME_BYTES,
      });
    } catch (_error) {
      this.scheduleReconnect();
      return;
    }
    this.socket = socket;
    this.handshakeAccepted = false;
    socket.on("open", () => {
      socket.send(handshakeMessage(this.runtimeInstanceId, this.processBindingId));
    });
    socket.on("message", (raw) => {
      const bytes = this.rawBytes(raw);
      if (bytes.byteLength > MAX_CONTROL_FRAME_BYTES) {
        this.closeWithCode(CLOSE_TOO_LARGE);
        return;
      }
      if (!this.handshakeAccepted) {
        let parsed: unknown;
        try {
          parsed = JSON.parse(bytes.toString("utf8"));
        } catch (_error) {
          this.closeWithCode(CLOSE_PROTOCOL_ERROR);
          return;
        }
        if (!isAcceptedHandshake(parsed, this.runtimeInstanceId, this.processBindingId)) {
          this.closeWithCode(CLOSE_PROTOCOL_ERROR);
          return;
        }
        this.handshakeAccepted = true;
        this.reconnectAttempt = 0;
        status({ type: "ready", connection_attempt: this.connectionAttempt });
        this.startHeartbeat();
        this.flushOutbound();
        return;
      }
      if (this.inboundQueue.length >= MAX_QUEUE_SIZE) {
        status({ type: "backpressure", code: "RUNTIME_BACKPRESSURE", retryable: true });
        this.closeWithCode(CLOSE_BACKPRESSURE);
        return;
      }
      this.inboundQueue.push(bytes);
      this.drainInbound();
    });
    socket.on("error", () => {
      // The close event owns reconnect. Error text is intentionally discarded.
    });
    socket.on("close", (code) => {
      if (this.socket === socket) this.socket = null;
      this.handshakeAccepted = false;
      this.sendingOutbound = false;
      this.clearHeartbeatTimer();
      if (this.closing || this.fatal) {
        void this.closeAllCodingHosts().then(() => this.finish(this.fatal ? 1 : 0));
        return;
      }
      this.closeActiveTurnHost();
      this.activeTurnHost = null;
      void this.closeAllCodingHosts();
      this.activeRestoreReady = null;
      status({ type: "disconnected", close_code: code });
      this.scheduleReconnect();
    });
  }

  private rawBytes(raw: WebSocket.RawData): Buffer {
    if (Buffer.isBuffer(raw)) return raw;
    if (Array.isArray(raw)) return Buffer.concat(raw);
    if (raw instanceof ArrayBuffer) return Buffer.from(raw);
    return Buffer.from(raw as Uint8Array);
  }

  private drainInbound(): void {
    if (this.processingInbound) return;
    this.processingInbound = true;
    try {
      while (this.inboundQueue.length > 0 && !this.fatal) {
        const raw = this.inboundQueue.shift();
        if (!raw) continue;
        try {
          const frame = decodeFrame(raw);
          if (!PYTHON_TO_PI_TYPES.has(frame.type)) {
            this.safeProtocolFailure(new ProtocolError(`runtime frame direction is invalid: ${frame.type}`), "inbound");
            return;
          }
          this.handleInboundFrame(frame);
        } catch (error) {
          this.safeProtocolFailure(error, "inbound");
          return;
        }
      }
    } finally {
      this.processingInbound = false;
    }
  }

  private handleInboundFrame(frame: RuntimeFrame): void {
    if (this.sessionHost === "coding-agent") {
      this.handleCodingAgentFrame(frame);
      return;
    }
    if (frame.type === "runtime.start_turn") {
      if (this.activeTurnHost) {
        status({ type: "rejected", code: "PI_RUNTIME_TURN_BUSY", retryable: false });
        return;
      }
      const host = this.createCoreTurnHost(() => {
        if (this.activeTurnHost === host) {
          this.activeTurnHost = null;
          this.activeRestoreReady = null;
        }
      });
      this.activeTurnHost = host;
      void host.start(frame).catch(() => {
        status({ type: "rejected", code: this.sessionHost === "coding-agent" ? "PI_RUNTIME_CODING_AGENT_FAILED" : "PI_RUNTIME_TURN_FAILED", retryable: false });
        if (this.activeTurnHost === host) this.activeTurnHost = null;
      });
      return;
    }
    if (frame.type === "runtime.restore") {
      if (this.activeTurnHost) {
        status({ type: "rejected", code: "PI_RUNTIME_TURN_BUSY", retryable: false });
        return;
      }
      const host = this.createCoreTurnHost(() => {
        if (this.activeTurnHost === host) {
          this.activeTurnHost = null;
          this.activeRestoreReady = null;
        }
      });
      this.activeTurnHost = host;
      const restoreReady = host.restore(frame);
      this.activeRestoreReady = restoreReady;
      void restoreReady.catch(() => {
        status({ type: "rejected", code: this.sessionHost === "coding-agent" ? "PI_RUNTIME_CODING_AGENT_RESTORE_FAILED" : "PI_RUNTIME_RESTORE_FAILED", retryable: false });
        if (this.activeTurnHost === host) {
          this.activeTurnHost = null;
          this.activeRestoreReady = null;
        }
      });
      return;
    }
    if (frame.type === "runtime.cancel") {
      if (!this.activeTurnHost) {
        status({ type: "rejected", code: "PI_RUNTIME_TURN_NOT_ACTIVE", retryable: false });
      } else {
        try {
          this.activeTurnHost.cancel(frame);
        } catch (_error) {
          status({ type: "rejected", code: "PI_RUNTIME_CANCELLATION_REJECTED", retryable: false });
        }
      }
      return;
    }
    if (frame.type === "runtime.close_session") {
      if (this.activeTurnHost) this.closeActiveTurnHost();
      else status({ type: "rejected", code: "PI_RUNTIME_TURN_NOT_ACTIVE", retryable: false });
      return;
    }
    if (frame.type === "runtime.resolve_approval") {
      status({
        type: "frame",
        frame_type: frame.type,
        frame_id: frame.frame_id,
        session_id: frame.session_id,
        operation_id: frame.operation_id,
      });
      return;
    }
    if (frame.type === "runtime.enqueue_steering" || frame.type === "runtime.enqueue_followup") {
      const host = this.activeTurnHost;
      if (!host) {
        status({ type: "rejected", code: "PI_RUNTIME_TURN_NOT_ACTIVE", retryable: false });
        return;
      }
      const ready = this.activeRestoreReady || Promise.resolve();
      void ready.then(async () => { await host.enqueue(frame); }).catch(() => {
        status({ type: "rejected", code: "PI_RUNTIME_INTERVENTION_REJECTED", retryable: false });
      });
      return;
    }
    if (frame.type === "runtime.navigate_tree" || frame.type === "runtime.compact") {
      // Session-tree maintenance is native to the coding-agent host only.
      status({ type: "rejected", code: "PI_RUNTIME_SESSION_HOST_UNSUPPORTED", retryable: false });
      return;
    }
    if (
      frame.type === "model.delta"
      || frame.type === "model.completion"
      || frame.type === "model.error"
      || frame.type === "tool.result"
      || frame.type === "tool.error"
    ) {
      const host = this.activeTurnHost;
      if (host) {
        const ready = this.activeRestoreReady || Promise.resolve();
        void ready.then(async () => { await host.handleFrame(frame); }).catch(() => host.cancel());
      }
      return;
    }
    status({
      type: "frame",
      frame_type: frame.type,
      frame_id: frame.frame_id,
      session_id: frame.session_id,
      operation_id: frame.operation_id,
    });
  }

  private handleCodingAgentFrame(frame: RuntimeFrame): void {
    if (this.codingHostTeardown) {
      status({ type: "rejected", code: "PI_RUNTIME_SESSION_TEARDOWN", retryable: false });
      return;
    }
    if (frame.type === "model.grant") {
      // In-memory only. The validated grant is stored per session and never
      // echoed, logged, or journaled; the host consumes it through getGrant.
      this.modelGrants.set(frame.session_id, modelGrantFromPayload(frame.payload.grant));
      status({
        type: "frame",
        frame_type: frame.type,
        frame_id: frame.frame_id,
        session_id: frame.session_id,
        operation_id: frame.operation_id,
      });
      return;
    }
    if (frame.type === "runtime.start_turn") {
      if (this.activeCodingSessionId) {
        status({ type: "rejected", code: "PI_RUNTIME_TURN_BUSY", retryable: false });
        return;
      }
      let host = this.codingHosts.get(frame.session_id);
      if (!host) {
        host = this.createCodingHost(frame.session_id);
      }
      this.activeCodingSessionId = frame.session_id;
      void host.start(frame).catch(() => {
        status({ type: "rejected", code: "PI_RUNTIME_CODING_AGENT_FAILED", retryable: false });
        if (this.activeCodingSessionId === frame.session_id) {
          this.activeCodingSessionId = null;
          this.activeRestoreReady = null;
        }
        this.removeCodingHost(frame.session_id, host);
      });
      return;
    }
    if (frame.type === "runtime.restore") {
      if (this.activeCodingSessionId || this.codingHosts.has(frame.session_id)) {
        status({ type: "rejected", code: "PI_RUNTIME_TURN_BUSY", retryable: false });
        return;
      }
      const host = this.createCodingHost(frame.session_id);
      this.activeCodingSessionId = frame.session_id;
      const restoreReady = host.restore(frame);
      this.activeRestoreReady = restoreReady;
      void restoreReady.catch(() => {
        status({ type: "rejected", code: "PI_RUNTIME_CODING_AGENT_RESTORE_FAILED", retryable: false });
        if (this.activeCodingSessionId === frame.session_id) {
          this.activeCodingSessionId = null;
          this.activeRestoreReady = null;
        }
        this.removeCodingHost(frame.session_id, host);
      });
      return;
    }
    if (frame.type === "runtime.cancel") {
      const host = this.activeCodingHost(frame);
      if (!host) return;
      try {
        host.cancel(frame);
      } catch (_error) {
        status({ type: "rejected", code: "PI_RUNTIME_CANCELLATION_REJECTED", retryable: false });
      }
      return;
    }
    if (frame.type === "runtime.close_session") {
      const host = this.codingHosts.get(frame.session_id);
      // A close is session-scoped. A turn correlation, an old session
      // correlation, or a close for an unknown session must not tear down a
      // different live host.
      if (!host || frame.correlation_id !== frame.session_id) {
        status({ type: "rejected", code: "PI_RUNTIME_CLOSE_REJECTED", retryable: false });
        return;
      }
      this.modelGrants.delete(frame.session_id);
      void host.close().then(() => this.removeCodingHost(frame.session_id, host));
      return;
    }
    if (frame.type === "runtime.resolve_approval") {
      const host = this.activeCodingHost(frame);
      if (!host) return;
      const ready = this.activeRestoreReady || Promise.resolve();
      void ready.then(async () => {
        if (!host.handleFrame(frame)) status({ type: "rejected", code: "PI_RUNTIME_APPROVAL_REJECTED", retryable: false });
      }).catch(() => {
        try { host.cancel(); } catch (_error) { /* the original rejection is already terminal */ }
      });
      return;
    }
    if (frame.type === "runtime.enqueue_steering" || frame.type === "runtime.enqueue_followup") {
      const host = this.activeCodingHost(frame);
      if (!host) return;
      const ready = this.activeRestoreReady || Promise.resolve();
      void ready.then(async () => { await host.enqueue(frame); }).catch(() => {
        status({ type: "rejected", code: "PI_RUNTIME_INTERVENTION_REJECTED", retryable: false });
      });
      return;
    }
    if (frame.type === "runtime.navigate_tree" || frame.type === "runtime.compact") {
      // Session-scoped maintenance: the host must be live and no turn may be
      // in flight (the Python provider gates this first; stay fail-closed here).
      if (this.activeCodingSessionId === frame.session_id) {
        status({ type: "rejected", code: "PI_RUNTIME_TURN_BUSY", retryable: false });
        return;
      }
      const host = this.codingHosts.get(frame.session_id);
      if (!host) {
        status({ type: "rejected", code: "PI_RUNTIME_SESSION_NOT_ACTIVE", retryable: false });
        return;
      }
      void host.applySessionMaintenance(frame).catch(() => {
        status({ type: "rejected", code: "PI_RUNTIME_SESSION_MAINTENANCE_REJECTED", retryable: false });
      });
      return;
    }
    if (
      frame.type === "model.delta"
      || frame.type === "model.completion"
      || frame.type === "model.error"
      || frame.type === "tool.result"
      || frame.type === "tool.error"
    ) {
      // Model and tool frames are session-scoped: they must reach the live
      // host both during an active turn and after the turn settles, while
      // session maintenance (compact / summarized navigation) still drives
      // the rebuilt model runner. A frame for any other session stays
      // rejected fail-closed.
      const host = this.activeCodingSessionId === null || this.activeCodingSessionId === frame.session_id
        ? this.codingHosts.get(frame.session_id) ?? null
        : null;
      if (!host) {
        status({ type: "rejected", code: "PI_RUNTIME_SESSION_FRAME_REJECTED", retryable: false });
        return;
      }
      const ready = this.activeRestoreReady || Promise.resolve();
      void ready.then(async () => {
        if (!host.handleFrame(frame)) status({ type: "rejected", code: "PI_RUNTIME_SESSION_FRAME_REJECTED", retryable: false });
      }).catch(() => {
        try { host.cancel(); } catch (_error) { /* the original rejection is already terminal */ }
      });
      return;
    }
    status({
      type: "frame",
      frame_type: frame.type,
      frame_id: frame.frame_id,
      session_id: frame.session_id,
      operation_id: frame.operation_id,
    });
  }

  private activeCodingHost(frame: RuntimeFrame): CodingAgentHost | null {
    if (this.activeCodingSessionId !== frame.session_id) {
      status({ type: "rejected", code: "PI_RUNTIME_SESSION_FRAME_REJECTED", retryable: false });
      return null;
    }
    const host = this.codingHosts.get(frame.session_id);
    if (!host) {
      status({ type: "rejected", code: "PI_RUNTIME_TURN_NOT_ACTIVE", retryable: false });
      return null;
    }
    return host;
  }

  private createCodingHost(sessionId: string): CodingAgentHost {
    if (this.codingHosts.has(sessionId)) throw new Error("coding-agent session host already exists");
    let host: CodingAgentHost;
    host = new CodingAgentHost(this.sendFrame.bind(this), () => {
      if (this.activeCodingSessionId === sessionId && this.codingHosts.get(sessionId) === host) {
        this.activeCodingSessionId = null;
        this.activeRestoreReady = null;
      }
    }, {
      // Session-scoped provider credential issued by Python over this
      // private transport. Kept in memory only; never logged or persisted.
      getGrant: () => this.modelGrants.get(sessionId) ?? null,
    });
    this.codingHosts.set(sessionId, host);
    return host;
  }

  private removeCodingHost(sessionId: string, host: CodingAgentHost): void {
    if (this.codingHosts.get(sessionId) !== host) return;
    this.codingHosts.delete(sessionId);
    // The grant is session-scoped and issued for this host's lifetime: once
    // the authoritative host identity is gone, the credential must go with
    // it. A replacement host requires a fresh Python-issued model.grant.
    this.modelGrants.delete(sessionId);
    if (this.activeCodingSessionId === sessionId) {
      this.activeCodingSessionId = null;
      this.activeRestoreReady = null;
    }
    void host.close();
  }

  private closeAllCodingHosts(): Promise<void> {
    if (this.codingHostTeardown) return this.codingHostTeardown;
    const hosts = [...this.codingHosts.entries()];
    this.codingHosts.clear();
    // Release every grant before awaiting host shutdown so a disconnect,
    // fatal failure, or worker close can never leave a usable credential in
    // memory across a reconnect.
    this.modelGrants.clear();
    this.activeCodingSessionId = null;
    this.activeRestoreReady = null;
    const teardown = Promise.all(hosts.map(async ([, host]) => {
      try { await host.close(); } catch (_error) { /* teardown remains fail-closed */ }
    })).then(() => undefined, () => undefined);
    this.codingHostTeardown = teardown;
    void teardown.then(() => {
      if (this.codingHostTeardown === teardown) this.codingHostTeardown = null;
    });
    return teardown;
  }

  private createCoreTurnHost(onFinished: () => void): PiTurnHost {
    return new PiTurnHost(this.sendFrame.bind(this), onFinished);
  }

  private closeActiveTurnHost(): void {
    const host = this.activeTurnHost;
    if (!host) return;
    try {
      host.cancel();
    } catch (_error) {
      // Worker shutdown/disconnect is already authoritative in Python.
    }
    this.activeTurnHost = null;
    this.activeRestoreReady = null;
  }

  private flushOutbound(): void {
    if (!this.socket || this.socket.readyState !== WebSocket.OPEN
      || !this.handshakeAccepted || this.sendingOutbound) return;
    const value = this.outboundQueue.shift();
    if (!value) return;
    this.sendingOutbound = true;
    const socket = this.socket;
    socket.send(value, (error?: Error) => {
      if (this.socket !== socket) return;
      this.sendingOutbound = false;
      if (error) {
        socket.close(CLOSE_PROTOCOL_ERROR, "runtime transport send failed");
        return;
      }
      this.flushOutbound();
    });
  }

  private startHeartbeat(): void {
    this.clearHeartbeatTimer();
    this.heartbeatTimer = setInterval(() => {
      if (!this.socket || this.socket.readyState !== WebSocket.OPEN) return;
      this.sendFrame(heartbeatFrame(this.runtimeInstanceId, this.heartbeatSequence));
      this.heartbeatSequence += 1;
    }, this.heartbeatIntervalMs);
    this.heartbeatTimer.unref?.();
  }

  private scheduleReconnect(): void {
    if (this.closing || this.fatal || this.reconnectTimer) return;
    this.reconnectAttempt += 1;
    const delay = Math.min(
      this.reconnectMaxMs,
      this.reconnectInitialMs * (2 ** Math.min(this.reconnectAttempt - 1, 10)),
    );
    status({ type: "reconnecting", attempt: this.reconnectAttempt, delay_ms: delay });
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, delay);
    this.reconnectTimer.unref?.();
  }

  private rejectBackpressure(): void {
    this.fatal = true;
    status({ type: "backpressure", code: "RUNTIME_BACKPRESSURE", retryable: true });
    this.closeWithCode(CLOSE_BACKPRESSURE);
  }

  private safeProtocolFailure(error: unknown, source: "inbound" | "outbound" = "inbound"): void {
    const code = error instanceof ProtocolError && /1 MiB|too large/i.test(error.message)
      ? CLOSE_TOO_LARGE
      : CLOSE_PROTOCOL_ERROR;
    const directionType = error instanceof ProtocolError
      ? /direction is invalid:\s*([a-z.]+)/i.exec(error.message)?.[1]
      : undefined;
    const reason = error instanceof ProtocolError
      ? directionType
        ? `direction.${directionType}`
        : /direction is invalid/i.test(error.message)
          ? "direction"
        : /unknown field/i.test(error.message)
          ? "schema.unknown_field"
          : /missing required/i.test(error.message)
            ? "schema.missing_field"
            : "schema.invalid"
      : "runtime";
    this.fatal = true;
    status({ type: "rejected", code: "PI_WORKER_PROTOCOL_ERROR", reason: `${source}.${reason}`, retryable: false });
    this.closeWithCode(code);
  }

  private closeWithCode(code: number): void {
    this.clearHeartbeatTimer();
    if (this.socket && this.socket.readyState !== WebSocket.CLOSED) {
      this.socket.close(code, "runtime transport rejected");
      return;
    }
    this.finish(1);
  }

  private clearHeartbeatTimer(): void {
    if (this.heartbeatTimer) clearInterval(this.heartbeatTimer);
    this.heartbeatTimer = null;
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
  }

  private finish(code: number): void {
    if (this.exited) return;
    this.exited = true;
    status({ type: code === 0 ? "stopped" : "failed", code: code === 0 ? undefined : "PI_RUNTIME_TRANSPORT_FAILED" });
    setImmediate(() => process.exit(code));
  }
}

function dispatchParentMessage(worker: PiTransportWorker, value: unknown): void {
  if (!value || typeof value !== "object" || Array.isArray(value)) return;
  const message = value as Record<string, unknown>;
  if (message.type === "close" || message.type === "shutdown") {
    worker.close();
    return;
  }
  if (message.type === "send-frame" || message.type === "frame") {
    worker.sendFrame(message.frame);
  }
}

let worker: PiTransportWorker;
try {
  worker = new PiTransportWorker();
  parentPort?.on("message", (message) => dispatchParentMessage(worker, message));
  process.stdin.on("data", (chunk) => {
    for (const line of String(chunk).split(/\r?\n/)) {
      if (!line.trim()) continue;
      try {
        dispatchParentMessage(worker, JSON.parse(line));
      } catch (_error) {
        status({ type: "rejected", code: "PI_WORKER_PROTOCOL_ERROR", retryable: false });
      }
    }
  });
  process.once("SIGTERM", () => worker.close());
  process.once("SIGINT", () => worker.close());
  worker.start();
} catch (error) {
  const code = error && typeof error === "object" && "code" in error
    ? String((error as { code?: unknown }).code)
    : "PI_RUNTIME_START_FAILED";
  status({ type: "failed", code });
  process.exitCode = 1;
}
