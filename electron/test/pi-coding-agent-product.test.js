'use strict';

/**
 * Task 16C/16F Node product acceptance for the Pi Coding Agent SDK host.
 *
 * These compositions drive the real compiled utility worker with
 * PI_SESSION_HOST=coding-agent against a scripted fake Python boundary plus a
 * local OpenAI-compatible SSE provider. They prove the published SDK product
 * composition (one AgentSession per active Build session, native model calls
 * through the session-scoped model grant, tools through the Canonical Tool
 * Gateway, trusted resource provenance, durable steering/cancel, native
 * compaction and tree maintenance, approval pause across a utility-process
 * restart, and credential minimality) without any real model, GUI, or network
 * egress.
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
const { grantFrameFor, startFakeOpenAIProvider } = require('./pi-native-model-helpers');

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

/**
 * Scripted fake Python capability boundary: REST-less WebSocket broker that
 * owns handshake, Gateway tool results, and durable commands exactly like the
 * private transport driver would. Model calls bypass this boundary entirely:
 * the worker performs real provider HTTP against the fake OpenAI endpoint
 * using the session-scoped model grant.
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
  let steeringReleased = false;
  let compactCommandSent = false;
  let navigateCommandSent = false;
  let cancelSent = false;
  let firstUserEntryId = null;
  let turn1Facts = adapterFacts();
  // The native model runtime performs real provider HTTP against this local
  // OpenAI-compatible endpoint; replies are scripted per durable content key.
  // The projected read tool stays the only model-visible tool surface.
  const provider = await startFakeOpenAIProvider({
    replyFor: (call, body) => {
      if (body.includes('Cancel this turn quickly.')) {
        // Cancel turn: the response is deliberately never sent.
        return { hold: true };
      }
      if (body.includes('Additional focus: summarize the durable branch')) {
        return { text: 'compaction summary' };
      }
      if (body.includes('Plan the next change.') && !body.includes('steer toward tests')) {
        // Steering turn: hold the response until the queue accepted the
        // durable steering command, then the continuation settles the turn.
        return { hold: true, text: 'steered response' };
      }
      if (body.includes('steer toward tests')) {
        return { text: 'steered final response' };
      }
      if (body.includes('Read the workspace README.') && !body.includes('call-read-1')) {
        // The first turn-2 request asks for the Gateway read; the
        // continuation that carries the toolResult message settles with text.
        // Phase D: the model-facing name is the native `read`; the Gateway
        // invocation keeps the canonical name.
        return { toolCalls: [{ id: 'call-read-1', name: 'read', arguments: { path: 'README.md' } }] };
      }
      if (body.includes('call-read-1')) {
        return { text: 'read acknowledged' };
      }
      return { text: 'first durable response' };
    },
  });
  const boundary = new FakePythonBoundary();
  const { server, url } = await boundary.start();
  t.after(() => { boundary.close(); provider.server.close(); });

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
        setTimeout(() => {
          // The session-scoped model grant must precede the first start_turn:
          // the coding-agent host correlates it with the adapter facts.
          boundary.send(connection, grantFrameFor('session-1', `http://127.0.0.1:${provider.port}/v1`));
          boundary.send(connection, startTurn('operation-1', 'turn-1', largePrompt, [readTool]));
        }, 10);
      }
      return;
    }
    if (value.type === 'tool.invoke') {
      const invocation = value.payload.invocation;
      if (invocation.canonical_tool_name === 'workspace.read_result') {
        // Phase D: the native read pages the managed by-reference artifact
        // back through the platform reader before truncating for the model.
        const stored = JSON.stringify({ content: 'stored artifact readme\n', line_count: 1 });
        const offset = invocation.arguments.offset || 0;
        const chunk = stored.slice(offset, offset + (invocation.arguments.limit || 32_000));
        socket.send(JSON.stringify(frame('tool.result', {
          sequence: 41,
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
              inline_text: 'managed result page',
              output: {
                content: chunk,
                offset,
                next_offset: offset + chunk.length,
                total_bytes: stored.length,
                eof: offset + chunk.length >= stored.length,
              },
              result_ref: null,
              error_code: null,
              error_message: null,
              completed_at: NOW,
            },
          },
        })));
        return;
      }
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
      // The steering command is durably admitted while turn 3's model response
      // is still held by the provider; release it exactly now, like the old
      // broker scripting did.
      if (!steeringReleased) {
        steeringReleased = true;
        provider.releaseHeld();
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

  // Steering: issue the durable queue command while turn 3's first native
  // model request is held by the provider.
  await waitFor(() => provider.requests.some(
    (item) => item.body.includes('Plan the next change.') && !item.body.includes('steer toward tests'),
  ), 8_000);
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

  // Cancellation: turn 4's provider response is withheld; cancel must produce
  // exactly one failed terminal frame and no completion.
  await waitFor(() => provider.requests.some((item) => item.body.includes('Cancel this turn quickly.')), 8_000);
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
  // The native model runtime never emits broker model.sample frames.
  assert.equal(frames.some((item) => item.type === 'model.sample'), false, 'model calls must go through the native grant, never the broker frames');
  // Deterministic native request script: two turn-1/2 model calls, the turn-2
  // continuation, turn 3's held + steered requests, one compaction summary,
  // and the cancelled turn-4 request (held, aborted by cancel).
  assert.equal(provider.requests.length, 7);
  assert.ok(provider.requests.every((item) => item.authorization === 'Bearer boundary-grant-secret'), 'every provider call must carry the grant credential');
  const providerBodies = provider.requests.map((item) => item.body);
  // One AgentSession: every request after turn 1 still carries turn 1 history.
  assert.ok(providerBodies[1].includes('first durable response'), 'turn 2 must reuse the turn 1 AgentSession history');
  // Model stream stays on the native grant: no tool surface beyond the
  // projection (Phase D: the read family renders under its native name).
  for (const body of providerBodies) {
    const names = (JSON.parse(body).tools || []).map((tool) => tool.function?.name || tool.name).filter(Boolean);
    for (const name of names) assert.equal(name, 'read');
  }
  // Trusted provenance composes into the prompt; secrets and roots never do.
  const turn1Prompt = providerBodies[0];
  assert.match(turn1Prompt, /product acceptance context/);
  assert.match(turn1Prompt, /product-review/);
  assert.equal(turn1Prompt.includes(workspaceRoot), false);
  assert.equal(turn1Prompt.includes('node_modules'), false);
  assert.equal(turn1Prompt.includes(EVIL_SECRET), false);
  assert.equal(turn1Prompt.includes('evil-pkg'), false);
  // The Gateway large result stays by reference on the wire; the native read
  // pages it back through the platform reader, so the model context carries
  // only the bounded reassembled content — never the reference identity.
  const turn2ContinuationMessage = JSON.parse(providerBodies[2]).messages.at(-1);
  assert.equal(turn2ContinuationMessage.role, 'tool');
  assert.equal(turn2ContinuationMessage.tool_call_id, 'call-read-1');
  assert.match(turn2ContinuationMessage.content, /stored artifact readme/);
  assert.ok(!turn2ContinuationMessage.content.includes('artifact-read-1'), 'the managed reference must not leak into the model context');
  assert.ok(frames.some((item) => item.type === 'runtime.session_state'
    && JSON.stringify(item).includes('stored artifact readme')), 'the reassembled gateway result must be journaled into the session state');
  // Exactly one logical read: access probe + content read + the managed
  // result page, all routed through tool.invoke.
  const gatewayInvocations = frames.filter((item) => item.type === 'tool.invoke');
  assert.equal(gatewayInvocations.length, 3);
  assert.deepEqual(gatewayInvocations.map((item) => item.payload.invocation.canonical_tool_name), [
    'workspace.read_file',
    'workspace.read_file',
    'workspace.read_result',
  ]);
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
    assert.equal(serialized.includes('boundary-grant-secret'), false, 'the grant api key must never appear in a runtime frame');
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
  const provider = await startFakeOpenAIProvider({
    replyFor: (call) => (
      call === 1
        // Phase D: the model-facing write name with native arguments.
        ? { toolCalls: [{ id: 'call-write-1', name: 'write', arguments: { path: 'approved.md', content: 'approved' } }] }
        : { text: 'write acknowledged after restart' }
    ),
  });
  const boundary = new FakePythonBoundary();
  const { server, url } = await boundary.start();
  t.after(() => { boundary.close(); provider.server.close(); });
  let invocation = null;
  let workerBHandshake = false;
  let workerBFrameStart = 0;

  boundary.onFrame = (value, socket, connection) => {
    if (value.type === 'runtime.handshake') {
      socket.send(JSON.stringify(boundary.acceptedHandshake()));
      if (connection === 1) {
        setTimeout(() => {
          boundary.send(connection, grantFrameFor('session-write-1', `http://127.0.0.1:${provider.port}/v1`));
          boundary.send(connection, frame('runtime.start_turn', {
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
          }));
        }, 10);
      }
      if (connection === 2) {
        workerBHandshake = true;
        workerBFrameStart = boundary.frames.length;
        setTimeout(() => {
          assert.ok(invocation, 'worker A must have recorded the pending gateway invocation');
          // The restarted worker process has an empty in-memory grant store:
          // Python must re-deliver the session-scoped model grant over the new
          // transport before the restore frame can rebuild the native runtime.
          boundary.send(connection, grantFrameFor('session-write-1', `http://127.0.0.1:${provider.port}/v1`));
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
                      name: 'write',
                      arguments: { path: 'approved.md', content: 'approved' },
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
  workerB.stderr.on('data', (chunk) => process.stderr.write('[WB] ' + chunk));
  t.after(() => { if (!workerB.killed) workerB.kill(); });
  await workerB.waitStatus((status) => status.type === 'ready');
  await waitFor(() => workerBHandshake);
  // The exact restore state mirrors what Python durably recorded.
  try {
    await waitFor(() => {
      const protocolRejection = workerB.allStatuses().find((status) => status.type === 'rejected' && status.code === 'PI_WORKER_PROTOCOL_ERROR');
      if (protocolRejection) throw new Error(`worker B rejected restore: ${JSON.stringify(protocolRejection)}`);
      return boundary.frames.slice(workerBFrameStart).some((item) => item.type === 'turn.started'
        && item.session_id === 'session-write-1'
        && item.operation_id === 'operation-write-1');
    }, 8_000);
  } catch (e) {
    console.error('RESTORE FRAMES:', boundary.frames.map((f) => f.type + '/' + f.session_id + '/' + f.operation_id).join(' | '));
    console.error('WORKER_B_STATUSES:', JSON.stringify(workerB.allStatuses()));
    console.error('WORKER_B_STDERR:', workerB.stderrAccumulated().slice(-1500));
    throw e;
  }
  // Worker B's continuation is the second native provider request; it must
  // already carry the exact persisted tool result in history.
  try { await waitFor(() => provider.requests.length >= 2, 8_000); } catch (e) { console.error('L890 FRAMES:', boundary.frames.map((f) => f.type + '/' + f.session_id + '/' + f.operation_id).join(' | ')); console.error('WORKER_B_STATUSES:', JSON.stringify(workerB.allStatuses())); console.error('WORKER_B_STDERR:', workerB.stderrAccumulated ? workerB.stderrAccumulated().slice(-1500) : 'none'); console.error('WORKER_B_EXITED:', workerB.exitCode); throw e; }
  await boundary.waitForFrame((item) => item.type === 'turn.completed' && item.session_id === 'session-write-1', 8_000);

  const continuationBody = provider.requests[1].body;
  assert.ok(continuationBody.includes('Write the approved file.'), 'restored AgentSession must replay the original user prompt');
  assert.ok(continuationBody.includes('approved write committed'), 'the exact persisted tool result must drive the continuation');
  const last = JSON.parse(continuationBody).messages.at(-1);
  assert.equal(last.role, 'tool');
  assert.equal(last.tool_call_id, 'call-write-1');
  assert.equal(last.content, 'approved write committed');
  // The structured result details (workspace path) live in the journaled
  // session state, never in the provider wire beyond the inline text.
  assert.ok(boundary.frames.some((item) => item.type === 'runtime.session_state'
    && JSON.stringify(item).includes('/workspace/approved.md')), 'the structured persisted result must be journaled into the session state');
  // Grant re-delivery: both workers authenticated to the provider with the
  // same session-scoped grant credential.
  assert.deepEqual(provider.requests.map((item) => item.authorization), [
    'Bearer boundary-grant-secret',
    'Bearer boundary-grant-secret',
  ]);
  assert.equal(boundary.frames.some((item) => item.type === 'model.sample'), false, 'the native model path must never emit model.sample frames');
  assert.equal(boundary.frames.some((item) => JSON.stringify(item).includes('boundary-grant-secret')), false, 'the grant api key must never appear in a runtime frame');
  // The exact restore never re-executes the gateway tool.
  assert.equal(boundary.frames.filter((item) => item.type === 'tool.invoke').length, 1);
  // Both workers shared the same broker authority; only worker B completed.
  assert.equal(boundary.frames.filter((item) => item.type === 'turn.completed').length, 1);
  for (const worker of [workerA, workerB]) {
    assert.equal(worker.allStatuses().some((status) => status.type === 'rejected' && status.code === 'PI_RUNTIME_APPROVAL_REJECTED'), false);
  }
  assert.equal(workerB.allStatuses().some((status) => status.type === 'rejected' && status.code === 'PI_WORKER_PROTOCOL_ERROR'), false);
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
