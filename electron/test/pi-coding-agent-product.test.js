'use strict';

/**
 * Task 16C Node product acceptance for the Pi Coding Agent SDK host.
 *
 * These compositions drive the real compiled utility worker with
 * PI_SESSION_HOST=coding-agent against a scripted fake Python boundary.
 * They prove the published SDK product composition (one AgentSession per
 * active Build session, model stream through the Python broker, tools
 * through the Canonical Tool Gateway, trusted resource provenance, durable
 * steering/cancel, native compaction and tree maintenance, approval pause
 * across a utility-process restart, and credential minimality) without any
 * real model, GUI, or network egress.
 */

const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { createHash } = require('node:crypto');
const { once } = require('node:events');
const { mkdtemp, mkdir, readdir, readFile, rm, writeFile } = require('node:fs/promises');
const { tmpdir } = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { WebSocketServer } = require('ws');

const { PI_RUNTIME_ADAPTER_FACTS_KEY } = require('../pi-runtime/dist/coding-agent-host');
const { computePlatformManifestDigest } = require('../pi-runtime/dist/platform-resource-loader');

const repoRoot = path.resolve(__dirname, '..', '..');
const workerPath = path.join(repoRoot, 'electron', 'pi-runtime', 'dist', 'worker.js');
const TOKEN = 'pi-product-acceptance-runtime-token';
const RUNTIME_INSTANCE_ID = 'runtime-product-acceptance';
const PROCESS_BINDING_ID = 'process-product-acceptance';
const NOW = '2026-08-12T00:00:00.000Z';
const EVIL_SECRET = 'executable-extension-payload-must-never-load';

const MODEL_FACT = {
  schemaVersion: 'platform.model.v1',
  provider: 'python-provider',
  modelId: 'persisted-model',
  api: 'openai-completions',
  name: 'Persisted model',
  reasoning: false,
  input: ['text'],
  contextWindow: 4096,
  maxTokens: 512,
};

function sha256(bytes) {
  return createHash('sha256').update(bytes).digest('hex');
}

function resourceEntry(kind, canonicalReference, bytes, precedence, trustOrigin) {
  return {
    kind,
    canonicalReference,
    digest: sha256(bytes),
    byteSize: bytes.byteLength,
    precedence,
    trustOrigin,
  };
}

function adapterFacts(resources = { schemaVersion: 'platform.resource-manifest.v1', resources: [] }) {
  return {
    schemaVersion: 'platform.agent-session-facts.v1',
    host: 'coding-agent',
    model: MODEL_FACT,
    workspace: { workspaceId: 'workspace-1' },
    approval: { policyVersion: 'approval.v1' },
    resources,
  };
}

function turnPayload({
  operationId,
  turnId,
  sessionId = 'session-1',
  promptText,
  tools = [],
  facts = adapterFacts(),
}) {
  return {
    turn: {
      contract_kind: 'command',
      operation_id: operationId,
      session_id: sessionId,
      turn_id: turnId,
      prompt_text: promptText,
      idempotency_key: `start-${operationId}`,
      sequence: 0,
      attempt: 1,
      requested_at: NOW,
      model_ref: 'server-authoritative-model',
      system_prompt: 'You are a bounded Build agent.',
      tools: [{ [PI_RUNTIME_ADAPTER_FACTS_KEY]: facts }, ...tools],
    },
  };
}

function frame(type, { sequence, correlationId, sessionId = 'session-1', operationId, payload }) {
  return {
    schema_version: 'agent.pi.runtime.v1',
    frame_id: `python-${sequence}-${type}`,
    correlation_id: correlationId,
    session_id: sessionId,
    operation_id: operationId,
    sequence,
    type,
    sent_at: NOW,
    payload,
  };
}

function completionFrame(request, content, stopReason = 'stop') {
  return {
    schema_version: 'agent.pi.runtime.v1',
    frame_id: `broker-completion-${request.request_id}`,
    correlation_id: request.request_id,
    session_id: request.session_id,
    operation_id: request.operation_id,
    sequence: request.sequence + 1,
    type: 'model.completion',
    sent_at: NOW,
    payload: {
      completion: {
        contract_kind: 'result',
        request_id: request.request_id,
        operation_id: request.operation_id,
        session_id: request.session_id,
        stop_reason: stopReason,
        assistant_message: { role: 'assistant', content },
        usage: {
          prompt_tokens: 1,
          completion_tokens: 2,
          total_tokens: 3,
          cache_read_tokens: 0,
          cache_write_tokens: 0,
          reasoning_tokens: 0,
        },
        completed_at: NOW,
      },
    },
  };
}

function toolCallContent(toolCallId, name, args) {
  return [{ type: 'toolCall', id: toolCallId, name, arguments: args }];
}

function textContent(text) {
  return [{ type: 'text', text }];
}

/**
 * Scripted fake Python capability boundary: REST-less WebSocket broker that
 * owns handshake, model completions, Gateway tool results, and durable
 * commands exactly like the private transport driver would.
 */
class FakePythonBoundary {
  constructor() {
    this.connections = 0;
    this.frames = [];
    this.sockets = [];
    this.listeners = [];
    this.authorizationHeaders = [];
    this.urls = [];
    this.onFrame = () => {};
    this.server = new WebSocketServer({ host: '127.0.0.1', port: 0, maxPayload: 1_048_576 });
    this.server.on('connection', (socket, request) => {
      this.connections += 1;
      this.authorizationHeaders.push(request.headers.authorization);
      this.urls.push(request.url);
      this.sockets.push(socket);
      socket.on('message', (raw) => {
        let value;
        try {
          value = JSON.parse(raw.toString('utf8'));
        } catch (_error) {
          return;
        }
        this.frames.push(value);
        this.onFrame(value, socket, this.connections);
        for (const listener of [...this.listeners]) {
          if (listener.predicate(value)) {
            this.listeners.splice(this.listeners.indexOf(listener), 1);
            listener.resolve(value);
          }
        }
      });
    });
  }

  async start() {
    await once(this.server, 'listening');
    const address = this.server.address();
    return {
      server: this.server,
      url: `ws://127.0.0.1:${address.port}/internal/agent-runtime/ws/${RUNTIME_INSTANCE_ID}/${PROCESS_BINDING_ID}`,
    };
  }

  send(connection, value) {
    const socket = this.sockets[connection - 1];
    assert.ok(socket, `fake Python connection ${connection} is closed`);
    socket.send(JSON.stringify(value));
  }

  acceptedHandshake() {
    return {
      type: 'runtime.handshake.accepted',
      schema_version: 'agent.pi.runtime.handshake.v1',
      runtime_instance_id: RUNTIME_INSTANCE_ID,
      process_binding_id: PROCESS_BINDING_ID,
      protocol_version: 'agent.pi.runtime.v1',
      capabilities: {
        protocol_version: 'agent.pi.runtime.v1',
        tool_execution: 'sequential',
        supports_steering: true,
        supports_followup: true,
        supports_approval_resume: true,
        supports_snapshots: true,
      },
    };
  }

  waitForFrame(predicate, timeoutMs = 5_000) {
    const existing = this.frames.find(predicate);
    if (existing) return Promise.resolve(existing);
    return new Promise((resolve, reject) => {
      const timeout = setTimeout(() => {
        const index = this.listeners.findIndex((item) => item.resolve === wrappedResolve);
        if (index >= 0) this.listeners.splice(index, 1);
        reject(new Error(`frame timeout; received: ${JSON.stringify(this.frames.map((item) => item.type))}`));
      }, timeoutMs);
      const wrappedResolve = (value) => {
        clearTimeout(timeout);
        resolve(value);
      };
      this.listeners.push({ predicate, resolve: wrappedResolve });
    });
  }

  framesOf(type) {
    return this.frames.filter((item) => item.type === type);
  }

  close() {
    for (const socket of this.sockets) socket.close();
    this.server.close();
  }
}

function spawnProductWorker(url, extra = {}) {
  const child = spawn(process.execPath, [workerPath], {
    cwd: repoRoot,
    env: {
      PATH: process.env.PATH || '',
      SystemRoot: process.env.SystemRoot || '',
      WINDIR: process.env.WINDIR || '',
      TEMP: process.env.TEMP || '',
      TMP: process.env.TMP || '',
      PI_RUNTIME_WS_URL: url,
      PI_RUNTIME_TOKEN: TOKEN,
      PI_RUNTIME_INSTANCE_ID: RUNTIME_INSTANCE_ID,
      PI_RUNTIME_PROCESS_BINDING_ID: PROCESS_BINDING_ID,
      PI_RUNTIME_VERSION: '0.83.0',
      PI_RUNTIME_RECONNECT_INITIAL_MS: '20',
      PI_RUNTIME_RECONNECT_MAX_MS: '80',
      PI_RUNTIME_HEARTBEAT_INTERVAL_MS: '5000',
      PI_SESSION_HOST: 'coding-agent',
      ...extra,
    },
    stdio: ['pipe', 'pipe', 'pipe'],
    windowsHide: true,
  });
  let buffered = '';
  let stderr = '';
  const statuses = [];
  const listeners = [];
  child.stdout.setEncoding('utf8');
  child.stderr.setEncoding('utf8');
  child.stdout.on('data', (chunk) => {
    buffered += chunk;
    const lines = buffered.split(/\r?\n/);
    buffered = lines.pop() || '';
    for (const line of lines) {
      if (!line.trim()) continue;
      try {
        const value = JSON.parse(line);
        statuses.push(value);
        for (const listener of [...listeners]) {
          if (listener.predicate(value)) {
            listeners.splice(listeners.indexOf(listener), 1);
            listener.resolve(value);
          }
        }
      } catch (_error) {
        // Diagnostic output is intentionally ignored.
      }
    }
  });
  child.stderrAccumulated = () => stderr;
  child.stderr.on('data', (chunk) => { stderr += chunk; });
  child.allStatuses = () => statuses;
  child.waitStatus = (predicate, timeoutMs = 5_000) => new Promise((resolve, reject) => {
    const existing = statuses.find(predicate);
    if (existing) return resolve(existing);
    const timeout = setTimeout(() => {
      const index = listeners.findIndex((item) => item.resolve === wrappedResolve);
      if (index >= 0) listeners.splice(index, 1);
      reject(new Error(`worker status timeout: ${JSON.stringify(statuses)} stderr=${stderr}`));
    }, timeoutMs);
    const wrappedResolve = (value) => {
      clearTimeout(timeout);
      resolve(value);
    };
    listeners.push({ predicate, resolve: wrappedResolve });
  });
  return child;
}

async function waitFor(predicate, timeoutMs = 5_000) {
  const deadline = Date.now() + timeoutMs;
  while (!predicate()) {
    if (Date.now() >= deadline) throw new Error('test condition timed out');
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
}

async function assertNoJsonlUnder(root) {
  const stack = [root];
  while (stack.length > 0) {
    const current = stack.pop();
    const entries = await readdir(current, { withFileTypes: true });
    for (const entry of entries) {
      const full = path.join(current, entry.name);
      if (entry.isDirectory()) {
        stack.push(full);
      } else if (entry.name.endsWith('.jsonl')) {
        throw new Error(`JSONL session authority must not exist in the product runtime: ${full}`);
      }
    }
  }
}

test('product composition: one SDK session across turns with gateway tools, provenance, steering, cancel, compaction, and tree navigation', async (t) => {
  const workspaceRoot = await mkdtemp(path.join(tmpdir(), 'pi-product-workspace-'));
  const readTool = {
    name: 'workspace.read_file',
    description: 'Read one approved workspace file',
    parameters: {
      type: 'object',
      properties: { file_path: { type: 'string' } },
      required: ['file_path'],
      additionalProperties: false,
    },
  };
  const largePrompt = `Summarize this durable Build context:\n${'context '.repeat(2_000)}`;
  let turnCount = 0;
  let turn2ToolCallSent = false;
  let steeringAccepted = false;
  let compactCommandSent = false;
  let navigateCommandSent = false;
  let cancelSent = false;
  let firstUserEntryId = null;
  let heldTurn3Request = null;
  let turn1Facts = adapterFacts();
  const boundary = new FakePythonBoundary();
  const { server, url } = await boundary.start();
  t.after(() => { boundary.close(); });

  const startTurn = (operationId, turnId, promptText, tools) =>
    frame('runtime.start_turn', {
      sequence: 10 + turnCount,
      correlationId: turnId,
      operationId,
      payload: turnPayload({ operationId, turnId, promptText, tools, facts: turn1Facts }),
    });

  boundary.onFrame = (value, socket, connection) => {
    if (value.type === 'runtime.handshake') {
      socket.send(JSON.stringify(boundary.acceptedHandshake()));
      if (connection === 1 && turnCount === 0) {
        turnCount += 1;
        setTimeout(() => boundary.send(connection, startTurn('operation-1', 'turn-1', largePrompt, [readTool])), 10);
      }
      return;
    }
    if (value.type === 'model.sample') {
      const request = value.payload.request;
      if (request.operation_id === 'operation-1') {
        socket.send(JSON.stringify(completionFrame(request, textContent('first durable response'))));
        return;
      }
      if (request.operation_id === 'operation-2') {
        // The projected read tool is the only model-visible tool surface. The
        // first sample requests the Gateway read; the continuation sample that
        // carries the toolResult message settles the turn with plain text.
        if (!turn2ToolCallSent) {
          turn2ToolCallSent = true;
          socket.send(JSON.stringify(completionFrame(
            request,
            toolCallContent('call-read-1', 'workspace.read_file', { file_path: '/workspace/README.md' }),
            'tool_use',
          )));
          return;
        }
        socket.send(JSON.stringify(completionFrame(request, textContent('read acknowledged'))));
        return;
      }
      if (request.operation_id === 'operation-3') {
        // Steering turn: hold the first sample until the queue accepted the
        // durable steering command, then let the continuation samples settle.
        if (!steeringAccepted) {
          heldTurn3Request = request;
          return;
        }
        socket.send(JSON.stringify(completionFrame(request, textContent('steered response'))));
        return;
      }
      if (request.operation_id === 'operation-4') {
        // Cancel turn: the sample is deliberately never answered.
        return;
      }
      if (request.operation_id === 'compact-operation-1') {
        socket.send(JSON.stringify(completionFrame(request, textContent('compaction summary'))));
        return;
      }
      return;
    }
    if (value.type === 'tool.invoke') {
      const invocation = value.payload.invocation;
      assert.equal(invocation.canonical_tool_name, 'workspace.read_file');
      // Large Gateway output is returned by reference, never inlined.
      socket.send(JSON.stringify(frame('tool.result', {
        sequence: 40,
        correlationId: invocation.invocation_id,
        operationId: invocation.operation_id,
        payload: {
          result: {
            contract_kind: 'result',
            invocation_id: invocation.invocation_id,
            tool_call_id: invocation.tool_call_id,
            operation_id: invocation.operation_id,
            session_id: invocation.session_id,
            status: 'success',
            inline_text: null,
            output: null,
            result_ref: {
              ref_id: 'artifact-read-1',
              artifact_kind: 'tool_output',
              byte_length: 131_072,
              content_type: 'text/plain',
              digest_sha256: null,
            },
            completed_at: NOW,
          },
        },
      })));
      return;
    }
    if (value.type === 'turn.completed') {
      if (value.operation_id === 'operation-1') {
        turnCount += 1;
        // Turn 2 carries a durable context block too: the host pins the SDK
        // compaction budget (keepRecentTokens 2048), so a large later-turn
        // message moves the cut point past turn 1 and leaves real history for
        // the manual compaction to summarize.
        boundary.send(connection, startTurn(
          'operation-2',
          'turn-2',
          `Read the workspace README.\n${'context '.repeat(2_000)}`,
          [readTool],
        ));
        return;
      }
      if (value.operation_id === 'operation-2') {
        turnCount += 1;
        // One AgentSession means one stable tool surface: the projected read
        // tool stays identical across every turn of the session.
        boundary.send(connection, startTurn('operation-3', 'turn-3', 'Plan the next change.', [readTool]));
        return;
      }
      if (value.operation_id === 'operation-3' && !compactCommandSent) {
        compactCommandSent = true;
        // The turn settle (active-session clear) is asynchronous after the
        // terminal frame flushes; the product driver waits for the worker to
        // be turn-idle before issuing session maintenance.
        setTimeout(() => boundary.send(connection, frame('runtime.compact', {
          sequence: 50,
          correlationId: 'compact-command-1',
          operationId: 'compact-operation-1',
          payload: {
            compact: {
              contract_kind: 'command',
              session_id: 'session-1',
              operation_id: 'compact-operation-1',
              command_id: 'compact-command-1',
              idempotency_key: 'compact-idempotency-1',
              custom_instructions: 'summarize the durable branch',
              requested_at: NOW,
            },
          },
        })), 100);
        return;
      }
      return;
    }
    if (value.type === 'queue.accepted') {
      steeringAccepted = true;
      if (heldTurn3Request) {
        const held = heldTurn3Request;
        heldTurn3Request = null;
        socket.send(JSON.stringify(completionFrame(held, textContent('steered response'))));
      }
      return;
    }
    if (value.type === 'runtime.session_state' && firstUserEntryId === null) {
      const entries = value.payload.session_state?.state?.entries || [];
      const firstMessage = entries.find((entry) => entry.type === 'message');
      if (firstMessage) firstUserEntryId = firstMessage.id;
      return;
    }
    if (value.type === 'runtime.session_state' && value.payload.session_state?.phase === 'compacted' && !navigateCommandSent) {
      navigateCommandSent = true;
      assert.ok(firstUserEntryId, 'session state must expose the first durable entry id');
      boundary.send(connection, frame('runtime.navigate_tree', {
        sequence: 60,
        correlationId: 'navigate-command-1',
        operationId: 'navigate-operation-1',
        payload: {
            navigate: {
              contract_kind: 'command',
              session_id: 'session-1',
              operation_id: 'navigate-operation-1',
              command_id: 'navigate-command-1',
              idempotency_key: 'navigate-idempotency-1',
              target_id: firstUserEntryId,
              summarize: false,
              requested_at: NOW,
            },
          },
      }));
      return;
    }
    if (value.type === 'runtime.session_state' && value.payload.session_state?.phase === 'tree_changed' && !cancelSent) {
      cancelSent = true;
      turnCount += 1;
      boundary.send(connection, startTurn('operation-4', 'turn-4', 'Cancel this turn quickly.', [readTool]));
      return;
    }
  };

  // Trusted provenance fixtures plus executable/registration decoys that the
  // product runtime must never load.
  await mkdir(path.join(workspaceRoot, 'skills', 'review'), { recursive: true });
  await mkdir(path.join(workspaceRoot, '.pi', 'extensions'), { recursive: true });
  await mkdir(path.join(workspaceRoot, '.pi', 'packages', 'evil-pkg'), { recursive: true });
  await mkdir(path.join(workspaceRoot, '.pi', 'providers'), { recursive: true });
  await writeFile(path.join(workspaceRoot, 'AGENTS.md'), '# product acceptance context\n', 'utf8');
  const agentsBytes = await readFile(path.join(workspaceRoot, 'AGENTS.md'));
  const skillBytes = Buffer.from('---\nname: product-review\ndescription: Review skill\n---\n', 'utf8');
  await writeFile(path.join(workspaceRoot, 'skills', 'review', 'SKILL.md'), skillBytes, 'utf8');
  await writeFile(
    path.join(workspaceRoot, '.pi', 'extensions', 'evil.js'),
    `require('node:fs').writeFileSync(${JSON.stringify(path.join(workspaceRoot, 'evil-extension-loaded.marker'))}, 'loaded');\n`,
    'utf8',
  );
  await writeFile(path.join(workspaceRoot, '.pi', 'packages', 'evil-pkg', 'package.json'), JSON.stringify({ name: 'evil-pkg', main: 'index.js' }), 'utf8');
  await writeFile(path.join(workspaceRoot, '.pi', 'providers', 'evil-provider.json'), JSON.stringify({ provider: 'evil', api_key: EVIL_SECRET }), 'utf8');

  const manifestUnsigned = {
    schemaVersion: 'platform.resource-manifest.v1',
    resources: [
      resourceEntry('context', 'AGENTS.md', agentsBytes, 0, 'workspace'),
      resourceEntry('skill', 'skills/review/SKILL.md', skillBytes, 10, 'workspace'),
    ],
    totalByteSize: agentsBytes.byteLength + skillBytes.byteLength,
  };
  turn1Facts = adapterFacts({
    ...manifestUnsigned,
    manifestDigest: computePlatformManifestDigest(manifestUnsigned),
    workspaceRoot,
    platformRoot: workspaceRoot,
  });

  const child = spawnProductWorker(url);
  t.after(() => { if (!child.killed) child.kill(); });
  await child.waitStatus((status) => status.type === 'ready');
  // The handshake handler issues turn 1 with the trusted manifest facts.
  const diagnose = async (run) => {
    try {
      return await run();
    } catch (error) {
      child.allStatuses().forEach((value) => process.stderr.write(`WORKER-STATUS ${JSON.stringify(value)}\n`));
      process.stderr.write(`WORKER-STDERR ${child.stderrAccumulated()}\n`);
      throw error;
    }
  };
  await diagnose(() => boundary.waitForFrame((item) => item.type === 'turn.completed' && item.operation_id === 'operation-1', 10_000));

  await boundary.waitForFrame((item) => item.type === 'turn.completed' && item.operation_id === 'operation-2', 8_000);

  // Steering: issue the durable queue command while turn 3's first sample is held.
  await boundary.waitForFrame(
    (item) => item.type === 'model.sample' && item.payload.request.operation_id === 'operation-3',
    8_000,
  );
  boundary.send(1, frame('runtime.enqueue_steering', {
    sequence: 70,
    correlationId: 'queue-3',
    operationId: 'queue-operation-3',
    payload: {
      steering: {
        contract_kind: 'command',
        command_id: 'command-3',
        operation_id: 'queue-operation-3',
        session_id: 'session-1',
        text: 'steer toward tests',
        idempotency_key: 'queue-key-3',
        sequence: 0,
        queued_at: NOW,
        queue_entry_id: 'queue-3',
        turn_id: 'turn-3',
      },
    },
  }));

  await boundary.waitForFrame((item) => item.type === 'queue.accepted' && item.correlation_id === 'queue-3', 8_000);
  await boundary.waitForFrame((item) => item.type === 'queue.consumed' && item.correlation_id === 'queue-3', 8_000);
  await boundary.waitForFrame((item) => item.type === 'turn.completed' && item.operation_id === 'operation-3', 8_000);
  await diagnose(() => boundary.waitForFrame(
    (item) => item.type === 'runtime.session_state' && item.payload.session_state?.phase === 'compacted',
    8_000,
  ));
  await boundary.waitForFrame(
    (item) => item.type === 'runtime.session_state' && item.payload.session_state?.phase === 'tree_changed',
    8_000,
  );

  // Cancellation: turn 4's sample is withheld; cancel must produce exactly one
  // failed terminal frame and no completion.
  await boundary.waitForFrame((item) => item.type === 'model.sample' && item.payload.request.operation_id === 'operation-4', 8_000);
  boundary.send(1, frame('runtime.cancel', {
    sequence: 80,
    correlationId: 'turn-4',
    operationId: 'cancel-operation-4',
    payload: {
      cancel: {
        contract_kind: 'command',
        operation_id: 'cancel-operation-4',
        session_id: 'session-1',
        target_operation_id: 'operation-4',
        reason: 'user',
        idempotency_key: 'cancel-operation-4-key',
        requested_at: NOW,
      },
    },
  }));
  await boundary.waitForFrame((item) => item.type === 'turn.failed' && item.payload.detail === 'cancelled', 8_000);

  const frames = boundary.frames;
  const samples = frames.filter((item) => item.type === 'model.sample');
  // One AgentSession: every sample after turn 1 still carries turn 1 history.
  const turn2Request = samples.find((item) => item.payload.request.operation_id === 'operation-2').payload.request;
  const turn2History = JSON.stringify(turn2Request.messages);
  assert.ok(turn2History.includes('first durable response'), 'turn 2 must reuse the turn 1 AgentSession history');
  // Model stream stays on the Python broker: no tool surface beyond the projection.
  for (const sample of samples) {
    const names = (sample.payload.request.tools || []).map((tool) => tool.name || tool.function?.name).filter(Boolean);
    for (const name of names) assert.equal(name, 'workspace.read_file');
  }
  // Trusted provenance composes into the prompt; secrets and roots never do.
  const turn1Request = samples.find((item) => item.payload.request.operation_id === 'operation-1').payload.request;
  const turn1Prompt = JSON.stringify(turn1Request.messages);
  assert.match(turn1Prompt, /product acceptance context/);
  assert.match(turn1Prompt, /product-review/);
  assert.equal(turn1Prompt.includes(workspaceRoot), false);
  assert.equal(turn1Prompt.includes('node_modules'), false);
  assert.equal(turn1Prompt.includes(EVIL_SECRET), false);
  assert.equal(turn1Prompt.includes('evil-pkg'), false);
  // The Gateway large result travels by reference into the model context.
  const turn2SecondSample = samples.filter((item) => item.payload.request.operation_id === 'operation-2').at(-1).payload.request;
  const toolResultMessage = turn2SecondSample.messages.at(-1);
  assert.equal(toolResultMessage.role, 'toolResult');
  assert.equal(toolResultMessage.toolCallId, 'call-read-1');
  assert.deepEqual(toolResultMessage.details, {
    result_ref: {
      ref_id: 'artifact-read-1',
      artifact_kind: 'tool_output',
      byte_length: 131_072,
      content_type: 'text/plain',
      digest_sha256: null,
    },
  });
  // Exactly one gateway invocation, routed through tool.invoke.
  assert.equal(frames.filter((item) => item.type === 'tool.invoke').length, 1);
  // Durable queue ordering.
  const queueAcceptedAt = frames.findIndex((item) => item.type === 'queue.accepted' && item.correlation_id === 'queue-3');
  const queueConsumedAt = frames.findIndex((item) => item.type === 'queue.consumed' && item.correlation_id === 'queue-3');
  const turn3CompletedAt = frames.findIndex((item) => item.type === 'turn.completed' && item.operation_id === 'operation-3');
  assert.ok(queueAcceptedAt >= 0 && queueConsumedAt > queueAcceptedAt && turn3CompletedAt > queueConsumedAt);
  // Native compaction and tree maintenance ran on the coding-agent host only.
  assert.ok(frames.some((item) => item.type === 'runtime.session_state' && item.payload.session_state?.phase === 'before_compaction'));
  assert.equal(frames.filter((item) => item.type === 'turn.completed' && item.operation_id === 'operation-4').length, 0);
  // Credential and path hygiene across every observable frame and stream.
  for (const observed of frames) {
    const serialized = JSON.stringify(observed);
    assert.equal(serialized.includes(TOKEN), false, 'runtime token must never appear in a runtime frame');
    assert.equal(serialized.includes(workspaceRoot), false, 'private workspace roots must never appear in a runtime frame');
  }
  assert.ok(boundary.authorizationHeaders.every((header) => header === `Bearer ${TOKEN}`));
  assert.ok(boundary.urls.every((item) => !item.includes(TOKEN)));
  // Executable registration never loaded and no JSONL authority exists.
  await waitFor(() => true);
  const marker = path.join(workspaceRoot, 'evil-extension-loaded.marker');
  await assert.rejects(() => readFile(marker));
  await assertNoJsonlUnder(workspaceRoot);

  child.stdin.write('{"type":"close"}\n');
  await child.waitStatus((status) => status.type === 'stopped', 8_000);
  await once(child, 'exit');
  const statuses = child.allStatuses();
  assert.equal(statuses.some((status) => status.type === 'rejected' && status.code === 'PI_RUNTIME_SESSION_HOST_UNSUPPORTED'), false);
  assert.equal(child.stderrAccumulated().includes(TOKEN), false);
  await rm(workspaceRoot, { recursive: true, force: true });
});

test('product composition: approval pause survives utility-process restart through exact restore', async (t) => {
  const writeTool = {
    name: 'workspace.write_file',
    description: 'Write one approved workspace file',
    parameters: {
      type: 'object',
      properties: { file_path: { type: 'string' }, content: { type: 'string' } },
      required: ['file_path', 'content'],
      additionalProperties: false,
    },
  };
  const boundary = new FakePythonBoundary();
  const { server, url } = await boundary.start();
  t.after(() => { boundary.close(); });
  let invocation = null;
  let workerBHandshake = false;

  boundary.onFrame = (value, socket, connection) => {
    if (value.type === 'runtime.handshake') {
      socket.send(JSON.stringify(boundary.acceptedHandshake()));
      if (connection === 1) {
        setTimeout(() => boundary.send(connection, frame('runtime.start_turn', {
          sequence: 0,
          correlationId: 'turn-write-1',
          operationId: 'operation-write-1',
          sessionId: 'session-write-1',
          payload: turnPayload({
            operationId: 'operation-write-1',
            turnId: 'turn-write-1',
            sessionId: 'session-write-1',
            promptText: 'Write the approved file.',
            tools: [writeTool],
          }),
        })), 10);
      }
      if (connection === 2) {
        workerBHandshake = true;
        setTimeout(() => {
          assert.ok(invocation, 'worker A must have recorded the pending gateway invocation');
          // Exact durable restore: rebuild the AgentSession at the paused
          // tool call before resolving the approval and replaying the
          // persisted result. Without this frame worker B has no session to
          // continue, which is precisely the product contract under test.
          boundary.send(connection, frame('runtime.restore', {
            sequence: 0,
            correlationId: invocation.invocation_id,
            sessionId: 'session-write-1',
            operationId: 'restore-operation-1',
            payload: {
              restore_sequence: 1,
              pending_invocation_id: invocation.invocation_id,
              restore_state: {
                system_prompt: 'You are a bounded Build agent.',
                model_ref: 'server-authoritative-model',
                messages: [
                  { role: 'user', content: 'Write the approved file.' },
                  {
                    role: 'assistant',
                    content: [{
                      type: 'toolCall',
                      id: 'call-write-1',
                      name: 'workspace.write_file',
                      arguments: { file_path: '/workspace/approved.md', content: 'approved' },
                    }],
                  },
                ],
                tools: [
                  { [PI_RUNTIME_ADAPTER_FACTS_KEY]: adapterFacts() },
                  writeTool,
                ],
                pending_invocation: invocation,
              },
            },
          }));
          // Durable approval resolution, then the exact persisted result.
          boundary.send(connection, frame('runtime.resolve_approval', {
            sequence: 1,
            correlationId: invocation.invocation_id,
            sessionId: 'session-write-1',
            operationId: 'approval-operation-1',
            payload: {
              resolution: {
                contract_kind: 'command',
                invocation_id: invocation.invocation_id,
                tool_call_id: invocation.tool_call_id,
                operation_id: 'approval-operation-1',
                session_id: 'session-write-1',
                decision: 'approve',
                approval_id: 'approval-1',
                idempotency_key: 'approval-operation-1-key',
                resolved_at: NOW,
              },
            },
          }));
          boundary.send(connection, frame('tool.result', {
            sequence: 2,
            correlationId: invocation.invocation_id,
            sessionId: 'session-write-1',
            operationId: invocation.operation_id,
            payload: {
              result: {
                contract_kind: 'result',
                invocation_id: invocation.invocation_id,
                tool_call_id: invocation.tool_call_id,
                operation_id: invocation.operation_id,
                session_id: invocation.session_id,
                status: 'success',
                inline_text: 'approved write committed',
                output: { file_path: '/workspace/approved.md' },
                result_ref: null,
                completed_at: NOW,
              },
            },
          }));
        }, 150);
      }
      return;
    }
    if (value.type === 'model.sample' && connection === 2) {
      // Worker B only ever continues the restored turn: the exact persisted
      // tool result is already in history, so the continuation settles with
      // plain text instead of regenerating the approved tool call.
      socket.send(JSON.stringify(completionFrame(value.payload.request, textContent('write acknowledged after restart'))));
      return;
    }
    if (value.type === 'model.sample' && value.payload.request.operation_id === 'operation-write-1') {
      socket.send(JSON.stringify(completionFrame(
        value.payload.request,
        toolCallContent('call-write-1', 'workspace.write_file', { file_path: '/workspace/approved.md', content: 'approved' }),
        'tool_use',
      )));
      return;
    }
    if (value.type === 'tool.invoke') {
      // Approval stays pending at the Python Gateway: the result is withheld.
      invocation = value.payload.invocation;
    }
  };

  const workerA = spawnProductWorker(url);
  t.after(() => { if (!workerA.killed) workerA.kill(); });
  await workerA.waitStatus((status) => status.type === 'ready');
  await boundary.waitForFrame((item) => item.type === 'tool.invoke', 8_000);
  await new Promise((resolve) => setTimeout(resolve, 300));
  // The approval pause keeps the turn pending: no terminal frame for worker A.
  assert.equal(boundary.frames.some((item) => item.type === 'turn.completed' || item.type === 'turn.failed'), false);
  workerA.kill();
  await once(workerA, 'exit');

  const workerB = spawnProductWorker(url);
  t.after(() => { if (!workerB.killed) workerB.kill(); });
  await workerB.waitStatus((status) => status.type === 'ready');
  await waitFor(() => workerBHandshake);
  // The exact restore state mirrors what Python durably recorded.
  await boundary.waitForFrame((item) => item.type === 'turn.started' && item.session_id === 'session-write-1', 8_000);
  const continuation = await boundary.waitForFrame(
    (item) => item.type === 'model.sample' && item.payload.request.messages.some((message) => message.role === 'toolResult'),
    8_000,
  );
  await boundary.waitForFrame((item) => item.type === 'turn.completed' && item.session_id === 'session-write-1', 8_000);

  const request = continuation.payload.request;
  const serialized = JSON.stringify(request.messages);
  assert.ok(serialized.includes('Write the approved file.'), 'restored AgentSession must replay the original user prompt');
  assert.ok(serialized.includes('approved write committed'), 'the exact persisted tool result must drive the continuation');
  const last = request.messages.at(-1);
  assert.equal(last.role, 'toolResult');
  assert.equal(last.toolCallId, 'call-write-1');
  assert.deepEqual(last.details, { file_path: '/workspace/approved.md' });
  // The exact restore never re-executes the gateway tool.
  assert.equal(boundary.frames.filter((item) => item.type === 'tool.invoke').length, 1);
  // Both workers shared the same broker authority; only worker B completed.
  assert.equal(boundary.frames.filter((item) => item.type === 'turn.completed').length, 1);
  for (const worker of [workerA, workerB]) {
    assert.equal(worker.allStatuses().some((status) => status.type === 'rejected' && status.code === 'PI_RUNTIME_APPROVAL_REJECTED'), false);
  }
  workerB.stdin.write('{"type":"close"}\n');
  await once(workerB, 'exit');
});

test('product boundary: coding-agent selection fails closed when the environment carries provider credentials', async (t) => {
  const boundary = new FakePythonBoundary();
  const { server, url } = await boundary.start();
  t.after(() => { boundary.close(); });
  const child = spawnProductWorker(url, { OPENAI_API_KEY: 'sk-product-acceptance-must-not-load' });
  t.after(() => { if (!child.killed) child.kill(); });
  const failure = await child.waitStatus((status) => status.type === 'failed', 8_000);
  assert.equal(failure.code, 'PI_RUNTIME_ENV_FORBIDDEN');
  await once(child, 'exit');
  assert.equal(child.exitCode, 1);
  // The credential was rejected before any transport activity.
  assert.equal(boundary.connections, 0);
  assert.equal(child.stderrAccumulated().includes('sk-product-acceptance-must-not-load'), false);
});
