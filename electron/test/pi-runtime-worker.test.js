'use strict';

const assert = require('node:assert/strict');
const { once } = require('node:events');
const fs = require('node:fs');
const path = require('node:path');
const { spawn } = require('node:child_process');
const test = require('node:test');
const { WebSocketServer } = require('ws');

const { PI_RUNTIME_ADAPTER_FACTS_KEY } = require('../pi-runtime/dist/coding-agent-host');
const { grantFrameFor, startFakeOpenAIProvider } = require('./pi-native-model-helpers');

const repoRoot = path.resolve(__dirname, '..', '..');
const workerPath = path.join(repoRoot, 'electron', 'pi-runtime', 'dist', 'worker.js');
const TOKEN = 'pi-worker-test-process-token';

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

/** Adapter-facts marker tool matching the model.grant fixture identity. */
function codingAgentFactsTool() {
  return {
    [PI_RUNTIME_ADAPTER_FACTS_KEY]: {
      schemaVersion: 'platform.agent-session-facts.v1',
      host: 'coding-agent',
      model: MODEL_FACT,
      workspace: { workspaceId: 'workspace-1' },
      approval: { policyVersion: 'approval.v1' },
      resources: { schemaVersion: 'platform.resource-manifest.v1', resources: [] },
    },
  };
}

function acceptedHandshake() {
  return {
    type: 'runtime.handshake.accepted',
    schema_version: 'agent.pi.runtime.handshake.v1',
    runtime_instance_id: 'runtime-worker-test',
    process_binding_id: 'process-worker-test',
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

function minimalEnvironment(url, extra = {}) {
  return {
    PATH: process.env.PATH || '',
    SystemRoot: process.env.SystemRoot || '',
    WINDIR: process.env.WINDIR || '',
    TEMP: process.env.TEMP || '',
    TMP: process.env.TMP || '',
    PI_RUNTIME_WS_URL: url,
    PI_RUNTIME_TOKEN: TOKEN,
    PI_RUNTIME_INSTANCE_ID: 'runtime-worker-test',
    PI_RUNTIME_PROCESS_BINDING_ID: 'process-worker-test',
    PI_RUNTIME_VERSION: '0.83.0',
    PI_RUNTIME_RECONNECT_INITIAL_MS: '20',
    PI_RUNTIME_RECONNECT_MAX_MS: '80',
    PI_RUNTIME_HEARTBEAT_INTERVAL_MS: '40',
    ...extra,
  };
}

async function localServer(onConnection) {
  const server = new WebSocketServer({ host: '127.0.0.1', port: 0, maxPayload: 1_048_576 });
  server.on('connection', onConnection);
  await once(server, 'listening');
  const address = server.address();
  return {
    server,
    url: `ws://127.0.0.1:${address.port}/internal/agent-runtime/ws/runtime-worker-test/process-worker-test`,
  };
}

function spawnWorker(url, extra = {}) {
  assert.ok(fs.existsSync(workerPath), `compiled worker missing: ${workerPath}`);
  const child = spawn(process.execPath, [workerPath], {
    cwd: repoRoot,
    env: minimalEnvironment(url, extra),
    stdio: ['pipe', 'pipe', 'pipe'],
    windowsHide: true,
  });
  let output = '';
  let errorOutput = '';
  const statuses = [];
  const listeners = [];
  child.stdout.setEncoding('utf8');
  child.stderr.setEncoding('utf8');
  child.stdout.on('data', (chunk) => {
    output += chunk;
    for (const line of output.split(/\r?\n/).slice(0, -1)) {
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
        // The worker status stream is JSONL; partial/diagnostic lines are ignored.
      }
    }
    output = output.split(/\r?\n/).at(-1) || '';
  });
  child.stderr.on('data', (chunk) => { errorOutput += chunk; });
  child.__status = (predicate, timeoutMs = 3_000) => new Promise((resolve, reject) => {
    const existing = statuses.find(predicate);
    if (existing) {
      resolve(existing);
      return;
    }
    const timeout = setTimeout(() => {
      const index = listeners.findIndex((item) => item.resolve === resolve);
      if (index >= 0) listeners.splice(index, 1);
      reject(new Error(`worker status timeout: ${JSON.stringify(statuses)} stderr=${errorOutput}`));
    }, timeoutMs);
    listeners.push({ predicate, resolve: (value) => { clearTimeout(timeout); resolve(value); } });
  });
  child.__output = () => ({ output, errorOutput, statuses });
  return child;
}

function handshakeMessage() {
  return JSON.stringify({
    type: 'runtime.handshake',
    schema_version: 'agent.pi.runtime.handshake.v1',
    runtime: {
      runtime_name: 'pi',
      runtime_version: '0.83.0',
      instance_id: 'runtime-worker-test',
      process_binding_id: 'process-worker-test',
    },
    capabilities: {
      protocol_version: 'agent.pi.runtime.v1',
      tool_execution: 'sequential',
      supports_steering: true,
      supports_followup: true,
      supports_approval_resume: true,
      supports_snapshots: true,
    },
  });
}

function heartbeatMessage(sequence = 0) {
  const sentAt = '2026-08-02T04:00:00Z';
  return {
    schema_version: 'agent.pi.runtime.v1',
    frame_id: `heartbeat-${sequence}`,
    correlation_id: `heartbeat-correlation-${sequence}`,
    session_id: 'runtime-session-runtime-worker-test',
    operation_id: 'runtime-heartbeat',
    sequence,
    type: 'runtime.heartbeat',
    sent_at: sentAt,
    payload: {
      heartbeat: {
        contract_kind: 'event',
        runtime_instance_id: 'runtime-worker-test',
        sequence,
        sent_at: sentAt,
      },
    },
  };
}

function startTurnFrame({
  sessionId = 'session-1',
  operationId = 'operation-1',
  turnId = 'turn-1',
  prompt = 'respond briefly',
  sequence = 0,
}) {
  return {
    schema_version: 'agent.pi.runtime.v1',
    frame_id: `start-frame-${sessionId}-${operationId}`,
    correlation_id: operationId,
    session_id: sessionId,
    operation_id: operationId,
    sequence,
    type: 'runtime.start_turn',
    sent_at: '2026-08-02T04:00:00Z',
    payload: {
      turn: {
        contract_kind: 'command',
        operation_id: operationId,
        session_id: sessionId,
        turn_id: turnId,
        idempotency_key: `${operationId}-idempotency`,
        prompt_text: prompt,
        sequence,
        attempt: 1,
        requested_at: '2026-08-02T04:00:00Z',
        model_ref: 'server-authoritative-model',
        system_prompt: 'You are a bounded Build agent.',
        tools: [codingAgentFactsTool()],
      },
    },
  };
}

async function waitFor(predicate, describeState, timeoutMs = 10_000) {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const value = predicate();
    if (value) return value;
    if (Date.now() >= deadline) throw new Error(describeState());
    await new Promise((resolve) => setTimeout(resolve, 10));
  }
}

test('compiled Pi worker registers, heartbeats, reconnects, and closes without token leakage', async (t) => {
  let connectionCount = 0;
  let heartbeatCount = 0;
  let gracefulCloseCode = null;
  const { server, url } = await localServer((socket, request) => {
    connectionCount += 1;
    assert.equal(request.headers.authorization, `Bearer ${TOKEN}`);
    assert.doesNotMatch(request.url, new RegExp(TOKEN));
    socket.once('message', (message) => {
      assert.deepEqual(JSON.parse(message.toString()).type, 'runtime.handshake');
      socket.send(JSON.stringify({
        type: 'runtime.handshake.accepted',
        schema_version: 'agent.pi.runtime.handshake.v1',
        runtime_instance_id: 'runtime-worker-test',
        process_binding_id: 'process-worker-test',
        protocol_version: 'agent.pi.runtime.v1',
        capabilities: {
          protocol_version: 'agent.pi.runtime.v1',
          tool_execution: 'sequential',
          supports_steering: true,
          supports_followup: true,
          supports_approval_resume: true,
          supports_snapshots: true,
        },
      }));
      if (connectionCount === 1) {
        setTimeout(() => socket.close(1011, 'test reconnect'), 45);
      }
    });
    socket.on('message', (message) => {
      try {
        const frame = JSON.parse(message.toString());
        if (frame.type === 'runtime.heartbeat') heartbeatCount += 1;
      } catch (_error) {
        // The handshake is handled above; malformed data is asserted by worker tests.
      }
    });
    socket.on('close', (code) => { gracefulCloseCode = code; });
  });
  t.after(() => server.close());
  const child = spawnWorker(url);
  t.after(() => { if (!child.killed) child.kill(); });

  await child.__status((status) => status.type === 'ready');
  await child.__status((status) => status.type === 'reconnecting');
  await child.__status((status) => status.type === 'ready' && status.connection_attempt >= 2);
  await new Promise((resolve) => setTimeout(resolve, 100));
  assert.ok(connectionCount >= 2);
  assert.ok(heartbeatCount >= 1);

  child.stdin.write('{"type":"close"}\n');
  await once(child, 'exit');
  assert.equal(gracefulCloseCode, 1000);
  const output = child.__output();
  assert.doesNotMatch(output.output, new RegExp(TOKEN));
  assert.doesNotMatch(output.errorOutput, new RegExp(TOKEN));
});

test('compiled worker runs a real no-tool Pi Build turn through the native model grant', async (t) => {
  let handshakeAccepted = false;
  let completed = false;
  let toolInvokeCount = 0;
  let modelSampleSeen = false;
  const lifecycleTypes = [];
  const provider = await startFakeOpenAIProvider({ replyFor: () => ({ text: 'hello from broker' }) });
  const { server, url } = await localServer((socket) => {
    socket.on('message', (message) => {
      const value = JSON.parse(message.toString());
      if (value.type === 'runtime.handshake') {
        handshakeAccepted = true;
        socket.send(JSON.stringify(acceptedHandshake()));
        setTimeout(() => {
          // The session-scoped model grant must precede runtime.start_turn so
          // the coding-agent host can correlate it with the adapter facts.
          socket.send(JSON.stringify(grantFrameFor('session-1', `http://127.0.0.1:${provider.port}/v1`)));
          socket.send(JSON.stringify({
            schema_version: 'agent.pi.runtime.v1',
            frame_id: 'start-frame-1',
            correlation_id: 'operation-1',
            session_id: 'session-1',
            operation_id: 'operation-1',
            sequence: 0,
            type: 'runtime.start_turn',
            sent_at: '2026-08-02T04:00:00Z',
            payload: {
              turn: {
                contract_kind: 'command',
                operation_id: 'operation-1',
                session_id: 'session-1',
                turn_id: 'turn-1',
                idempotency_key: 'idempotency-1',
                prompt_text: 'respond briefly',
                sequence: 0,
                attempt: 1,
                requested_at: '2026-08-02T04:00:00Z',
                model_ref: 'server-authoritative-model',
                system_prompt: 'You are a bounded Build agent.',
                tools: [codingAgentFactsTool()],
              },
            },
          }));
        }, 10);
        return;
      }
      if (value.type === 'model.sample') modelSampleSeen = true;
      if (value.type === 'tool.invoke') toolInvokeCount += 1;
      if (value.type === 'message.started' || value.type === 'message.completed' || value.type === 'turn.completed') {
        lifecycleTypes.push(value.type);
      }
      if (value.type === 'turn.completed') completed = true;
    });
  });
  t.after(() => { server.close(); provider.server.close(); });
  const child = spawnWorker(url, { PI_SESSION_HOST: 'coding-agent' });
  t.after(() => { if (!child.killed) child.kill(); });
  await child.__status((status) => status.type === 'ready');

  await new Promise((resolve, reject) => {
    const deadline = Date.now() + 3_000;
    const poll = () => {
      if (completed) {
        resolve();
        return;
      }
      if (Date.now() >= deadline) {
        reject(new Error(`Pi turn timeout handshake=${handshakeAccepted} providerRequests=${provider.requests.length} statuses=${JSON.stringify(child.__output().statuses)} stderr=${child.__output().errorOutput}`));
        return;
      }
      setTimeout(poll, 10);
    };
    poll();
  });
  assert.equal(handshakeAccepted, true);
  assert.equal(modelSampleSeen, false, 'the native model path must never emit model.sample frames');
  assert.equal(provider.requests.length, 1);
  assert.equal(provider.requests[0].authorization, 'Bearer boundary-grant-secret');
  const requestBody = JSON.parse(provider.requests[0].body);
  assert.equal((requestBody.tools || []).length, 0, 'the no-tool turn carries no tool surface to the provider');
  assert.equal(toolInvokeCount, 0);
  assert.ok(lifecycleTypes.indexOf('message.completed') >= 0);
  assert.ok(lifecycleTypes.indexOf('message.completed') < lifecycleTypes.indexOf('turn.completed'));
  child.stdin.write('{"type":"close"}\n');
  await once(child, 'exit');
});

test('real Pi Agent routes a projected read tool through the Python RPC boundary', async (t) => {
  let invocation;
  let completed = false;
  let modelSampleSeen = false;
  const provider = await startFakeOpenAIProvider({
    replyFor: (call) => (
      call === 1
        // Phase D: the model-facing read name with native arguments; the
        // Gateway invocation keeps the canonical name and virtual path.
        ? { toolCalls: [{ id: 'read-call-1', name: 'read', arguments: { path: 'README.md' } }] }
        : { text: 'README summary' }
    ),
  });
  const { server, url } = await localServer((socket) => {
    socket.on('message', (message) => {
      const value = JSON.parse(message.toString());
      if (value.type === 'runtime.handshake') {
        socket.send(JSON.stringify(acceptedHandshake()));
        setTimeout(() => {
          socket.send(JSON.stringify(grantFrameFor('read-session', `http://127.0.0.1:${provider.port}/v1`)));
          socket.send(JSON.stringify({
            schema_version: 'agent.pi.runtime.v1',
            frame_id: 'start-read-frame',
            correlation_id: 'read-operation',
            session_id: 'read-session',
            operation_id: 'read-operation',
            sequence: 0,
            type: 'runtime.start_turn',
            sent_at: '2026-08-02T04:00:00Z',
            payload: {
              turn: {
                contract_kind: 'command',
                operation_id: 'read-operation',
                session_id: 'read-session',
                turn_id: 'read-turn',
                idempotency_key: 'read-start-key',
                prompt_text: 'Read the README and summarize it.',
                sequence: 0,
                attempt: 1,
                requested_at: '2026-08-02T04:00:00Z',
                model_ref: 'server-authoritative-model',
                system_prompt: 'Use only the projected canonical read tool.',
                tools: [
                  codingAgentFactsTool(),
                  {
                    name: 'workspace.read_file',
                    description: 'Read one workspace file.',
                    parameters: {
                      type: 'object',
                      properties: { file_path: { type: 'string' } },
                      required: ['file_path'],
                      additionalProperties: false,
                    },
                  },
                ],
              },
            },
          }));
        }, 10);
        return;
      }
      if (value.type === 'model.sample') {
        modelSampleSeen = true;
        return;
      }
      if (value.type === 'tool.invoke') {
        invocation = value.payload.invocation;
        socket.send(JSON.stringify({
          schema_version: 'agent.pi.runtime.v1',
          frame_id: 'read-tool-result',
          correlation_id: invocation.invocation_id,
          session_id: invocation.session_id,
          operation_id: invocation.operation_id,
          sequence: 2,
          type: 'tool.result',
          sent_at: '2026-08-02T04:00:01Z',
          payload: {
            result: {
              contract_kind: 'result',
              invocation_id: invocation.invocation_id,
              tool_call_id: invocation.tool_call_id,
              operation_id: invocation.operation_id,
              session_id: invocation.session_id,
              status: 'success',
              inline_text: 'README contents',
              output: { content: 'README contents\n', line_count: 1 },
              result_ref: null,
              error_code: null,
              error_message: null,
              completed_at: '2026-08-02T04:00:01Z',
            },
          },
        }));
        return;
      }
      if (value.type === 'turn.completed') completed = true;
    });
  });
  t.after(() => { server.close(); provider.server.close(); });
  const child = spawnWorker(url, { PI_SESSION_HOST: 'coding-agent' });
  t.after(() => { if (!child.killed) child.kill(); });
  await child.__status((status) => status.type === 'ready');
  await new Promise((resolve, reject) => {
    const deadline = Date.now() + 3_000;
    const poll = () => {
      if (completed) {
        resolve();
        return;
      }
      if (Date.now() >= deadline) {
        reject(new Error(`read tool turn timeout providerRequests=${provider.requests.length} invocation=${JSON.stringify(invocation)}`));
        return;
      }
      setTimeout(poll, 10);
    };
    poll();
  });
  assert.equal(modelSampleSeen, false, 'the native model path must never emit model.sample frames');
  assert.equal(provider.requests.length, 2);
  assert.equal(provider.requests[0].authorization, 'Bearer boundary-grant-secret');
  assert.equal(invocation.canonical_tool_name, 'workspace.read_file');
  assert.equal(invocation.arguments.file_path, '/workspace/README.md');
  assert.doesNotMatch(JSON.stringify(invocation), /[A-Za-z]:[\\/]|\\\\|provider-secret|authorization/i);
  child.stdin.write('{"type":"close"}\n');
  await once(child, 'exit');
});

test('worker restores an approved mutation exactly and continues without regenerating the tool call', async (t) => {
  let toolInvokeCount = 0;
  let completed = false;
  let modelSampleSeen = false;
  const now = '2026-08-02T04:00:00Z';
  const provider = await startFakeOpenAIProvider({ replyFor: () => ({ text: 'approved write completed' }) });
  const invocation = {
    contract_kind: 'request',
    invocation_id: 'restore-invocation-1',
    tool_call_id: 'restore-call-1',
    operation_id: 'original-turn-operation',
    session_id: 'restore-session',
    turn_id: 'restore-turn',
    canonical_tool_name: 'workspace.write_file',
    arguments: { file_path: 'output.txt', content: 'approved' },
    idempotency_key: 'restore-invocation-1',
    sequence: 3,
    attempt: 1,
    requested_at: now,
  };
  const tool = {
    name: 'workspace.write_file',
    description: 'Write one workspace file.',
    parameters: {
      type: 'object',
      properties: {
        file_path: { type: 'string' },
        content: { type: 'string' },
      },
      required: ['file_path', 'content'],
      additionalProperties: false,
    },
  };
  const restore = {
    schema_version: 'agent.pi.runtime.v1',
    frame_id: 'restore-command-frame',
    correlation_id: invocation.invocation_id,
    session_id: invocation.session_id,
    operation_id: 'restore-command-operation',
    sequence: 10,
    type: 'runtime.restore',
    sent_at: now,
    payload: {
      restore_sequence: 3,
      pending_invocation_id: invocation.invocation_id,
      restore_state: {
        system_prompt: 'Resume the exact approved Build turn.',
        model_ref: 'server-authoritative-model',
        messages: [
          { role: 'user', content: 'write output.txt' },
          {
            role: 'assistant',
            content: [{
              type: 'toolCall',
              id: invocation.tool_call_id,
              name: invocation.canonical_tool_name,
              arguments: invocation.arguments,
            }],
          },
        ],
        tools: [codingAgentFactsTool(), tool],
        pending_invocation: invocation,
      },
    },
  };
  const resolution = {
    schema_version: 'agent.pi.runtime.v1',
    frame_id: 'resolve-command-frame',
    correlation_id: invocation.invocation_id,
    session_id: invocation.session_id,
    operation_id: 'resolve-command-operation',
    sequence: 11,
    type: 'runtime.resolve_approval',
    sent_at: now,
    payload: {
      resolution: {
        contract_kind: 'command',
        approval_id: 'approval-1',
        invocation_id: invocation.invocation_id,
        tool_call_id: invocation.tool_call_id,
        operation_id: 'resolve-command-operation',
        session_id: invocation.session_id,
        decision: 'approve',
        idempotency_key: 'resolve-approval-1',
        resolved_at: now,
      },
    },
  };
  const result = {
    schema_version: 'agent.pi.runtime.v1',
    frame_id: 'restored-tool-result-frame',
    correlation_id: invocation.invocation_id,
    session_id: invocation.session_id,
    operation_id: invocation.operation_id,
    sequence: 12,
    type: 'tool.result',
    sent_at: now,
    payload: {
      result: {
        contract_kind: 'result',
        invocation_id: invocation.invocation_id,
        tool_call_id: invocation.tool_call_id,
        operation_id: invocation.operation_id,
        session_id: invocation.session_id,
        status: 'success',
        inline_text: 'wrote output.txt',
        output: { file_path: 'output.txt' },
        result_ref: null,
        error_code: null,
        error_message: null,
        completed_at: now,
      },
    },
  };

  const { server, url } = await localServer((socket) => {
    socket.on('message', (message) => {
      const value = JSON.parse(message.toString());
      if (value.type === 'runtime.handshake') {
        socket.send(JSON.stringify(acceptedHandshake()));
        // Deliberately send all commands back-to-back. The worker must not
        // drop the result while the asynchronous Pi host is restoring. The
        // grant must lead the batch: the restored session initializes the
        // native model runtime from it.
        setTimeout(() => {
          socket.send(JSON.stringify(grantFrameFor('restore-session', `http://127.0.0.1:${provider.port}/v1`)));
          socket.send(JSON.stringify(restore));
          socket.send(JSON.stringify(resolution));
          socket.send(JSON.stringify(result));
        }, 10);
        return;
      }
      if (value.type === 'tool.invoke') {
        toolInvokeCount += 1;
        return;
      }
      if (value.type === 'model.sample') {
        modelSampleSeen = true;
        return;
      }
      if (value.type === 'turn.completed') completed = true;
    });
  });
  t.after(() => { server.close(); provider.server.close(); });
  const child = spawnWorker(url, { PI_SESSION_HOST: 'coding-agent' });
  t.after(() => { if (!child.killed) child.kill(); });
  await child.__status((status) => status.type === 'ready');
  await new Promise((resolve, reject) => {
    const deadline = Date.now() + 3_000;
    const poll = () => {
      if (completed) return resolve();
      if (Date.now() >= deadline) {
        return reject(new Error(`restore timeout providerRequests=${provider.requests.length} statuses=${JSON.stringify(child.__output().statuses)} stderr=${child.__output().errorOutput}`));
      }
      setTimeout(poll, 10);
    };
    poll();
  });
  assert.equal(modelSampleSeen, false, 'the native model path must never emit model.sample frames');
  assert.equal(provider.requests.length, 1);
  assert.equal(provider.requests[0].authorization, 'Bearer boundary-grant-secret');
  assert.equal(toolInvokeCount, 0);
  const restoredMessages = JSON.parse(provider.requests[0].body).messages;
  assert.ok(restoredMessages.some((message) => (
    message.role === 'tool' && message.tool_call_id === invocation.tool_call_id
  )), 'the continuation must replay the exact persisted tool result');
  child.stdin.write('{"type":"close"}\n');
  await once(child, 'exit');
});

test('worker refuses provider credentials in its child environment without leaking them', async (t) => {
  const child = spawnWorker('ws://127.0.0.1:9/not-used', { OPENAI_API_KEY: 'worker-secret-must-not-leak' });
  t.after(() => { if (!child.killed) child.kill(); });
  const status = await child.__status((value) => value.type === 'failed');
  assert.equal(status.code, 'PI_RUNTIME_ENV_FORBIDDEN');
  await once(child, 'exit');
  const output = child.__output();
  assert.doesNotMatch(output.output, /worker-secret-must-not-leak/);
  assert.doesNotMatch(output.errorOutput, /worker-secret-must-not-leak/);
});

test('worker queues ordinary frames until the handshake is accepted', async (t) => {
  let accepted = false;
  let earlyFrame = false;
  let heartbeatReceived = false;
  const { server, url } = await localServer((socket) => {
    socket.on('message', (message) => {
      const value = JSON.parse(message.toString());
      if (value.type === 'runtime.handshake') {
        setTimeout(() => {
          accepted = true;
          socket.send(JSON.stringify({
            type: 'runtime.handshake.accepted',
            schema_version: 'agent.pi.runtime.handshake.v1',
            runtime_instance_id: 'runtime-worker-test',
            process_binding_id: 'process-worker-test',
            protocol_version: 'agent.pi.runtime.v1',
            capabilities: {
              protocol_version: 'agent.pi.runtime.v1',
              tool_execution: 'sequential',
              supports_steering: true,
              supports_followup: true,
              supports_approval_resume: true,
              supports_snapshots: true,
            },
          }));
        }, 100);
        return;
      }
      if (!accepted) earlyFrame = true;
      if (value.type === 'runtime.heartbeat') heartbeatReceived = true;
    });
  });
  t.after(() => server.close());
  const child = spawnWorker(url);
  t.after(() => { if (!child.killed) child.kill(); });
  await child.__status((value) => value.type === 'connecting');
  child.stdin.write(`${JSON.stringify({ type: 'send-frame', frame: heartbeatMessage() })}\n`);
  await child.__status((value) => value.type === 'ready');
  await new Promise((resolve) => setTimeout(resolve, 50));
  assert.equal(earlyFrame, false);
  assert.equal(heartbeatReceived, true);
  child.stdin.write('{"type":"close"}\n');
  await once(child, 'exit');
});

test('worker rejects prefixed credential aliases in its child environment', async (t) => {
  const secret = 'prefixed-secret-must-not-leak';
  const child = spawnWorker('ws://127.0.0.1:9/not-used', { PI_RUNTIME_OPENAI_API_KEY: secret });
  t.after(() => { if (!child.killed) child.kill(); });
  const status = await child.__status((value) => value.type === 'failed');
  assert.equal(status.code, 'PI_RUNTIME_ENV_FORBIDDEN');
  await once(child, 'exit');
  const output = child.__output();
  assert.doesNotMatch(output.output, new RegExp(secret));
  assert.doesNotMatch(output.errorOutput, new RegExp(secret));
});

test('failed turn teardown releases the session model grant', async (t) => {
  let failureCount = 0;
  let completedCount = 0;
  let requestsAfterFirstFailure = -1;
  let noGrantRequestCount = -1;
  // The first turn burns the SDK retry budget against a failing provider;
  // later calls succeed, so any stale-grant reuse would complete instead
  // of failing closed.
  const provider = await startFakeOpenAIProvider({
    replyFor: (call) => (call <= 3 ? { error: 'model unavailable', status: 500 } : { text: 'fresh grant response' }),
  });
  const { server, url } = await localServer((socket) => {
    socket.on('message', (message) => {
      const value = JSON.parse(message.toString());
      if (value.type === 'runtime.handshake') {
        socket.send(JSON.stringify(acceptedHandshake()));
        setTimeout(() => {
          socket.send(JSON.stringify(grantFrameFor('session-1', `http://127.0.0.1:${provider.port}/v1`)));
          socket.send(JSON.stringify(startTurnFrame({ sessionId: 'session-1', operationId: 'op-fail' })));
        }, 10);
        return;
      }
      if (value.type === 'turn.failed') {
        failureCount += 1;
        if (failureCount === 1) {
          requestsAfterFirstFailure = provider.requests.length;
          setTimeout(() => {
            // Retry the session WITHOUT a fresh grant: the released grant
            // must make the host fail before any provider request.
            socket.send(JSON.stringify(startTurnFrame({ sessionId: 'session-1', operationId: 'op-no-grant' })));
          }, 10);
        } else if (failureCount === 2) {
          noGrantRequestCount = provider.requests.length;
          setTimeout(() => {
            socket.send(JSON.stringify(grantFrameFor('session-1', `http://127.0.0.1:${provider.port}/v1`)));
            socket.send(JSON.stringify(startTurnFrame({ sessionId: 'session-1', operationId: 'op-recovery' })));
          }, 10);
        }
      }
      if (value.type === 'turn.completed') completedCount += 1;
    });
  });
  t.after(() => { server.close(); provider.server.close(); });
  const child = spawnWorker(url);
  t.after(() => { if (!child.killed) child.kill(); });
  await child.__status((status) => status.type === 'ready');

  await waitFor(
    () => completedCount >= 1 && noGrantRequestCount >= 0,
    () => `grant lifecycle timeout failures=${failureCount} completed=${completedCount} requests=${provider.requests.length} statuses=${JSON.stringify(child.__output().statuses)} stderr=${child.__output().errorOutput}`,
  );
  assert.ok(requestsAfterFirstFailure >= 1, 'the first turn must reach the provider through the granted native runtime');
  assert.equal(noGrantRequestCount, requestsAfterFirstFailure, 'a turn after host teardown must not reuse the released grant');
  assert.ok(provider.requests.length > noGrantRequestCount, 'a fresh grant must restore the native model path');

  child.stdin.write('{"type":"close"}\n');
  await once(child, 'exit');
});

test('websocket reconnect drops every session model grant until Python re-issues one', async (t) => {
  let connectionCount = 0;
  let failureCount = 0;
  let completed = false;
  const provider = await startFakeOpenAIProvider({ replyFor: () => ({ text: 'post-reconnect response' }) });
  const { server, url } = await localServer((socket) => {
    connectionCount += 1;
    socket.on('message', (message) => {
      const value = JSON.parse(message.toString());
      if (value.type === 'runtime.handshake') {
        socket.send(JSON.stringify(acceptedHandshake()));
        if (connectionCount === 1) {
          setTimeout(() => {
            socket.send(JSON.stringify(grantFrameFor('session-1', `http://127.0.0.1:${provider.port}/v1`)));
            socket.send(JSON.stringify(grantFrameFor('session-2', `http://127.0.0.1:${provider.port}/v1`)));
            socket.close(1011, 'test reconnect with live grants');
          }, 20);
        } else {
          setTimeout(() => {
            socket.send(JSON.stringify(startTurnFrame({ sessionId: 'session-1', operationId: 'op-reconnect-1' })));
          }, 10);
        }
        return;
      }
      if (value.type === 'turn.failed') {
        failureCount += 1;
        if (failureCount === 1) {
          setTimeout(() => {
            socket.send(JSON.stringify(startTurnFrame({ sessionId: 'session-2', operationId: 'op-reconnect-2' })));
          }, 10);
        } else if (failureCount === 2) {
          setTimeout(() => {
            socket.send(JSON.stringify(grantFrameFor('session-1', `http://127.0.0.1:${provider.port}/v1`)));
            socket.send(JSON.stringify(startTurnFrame({ sessionId: 'session-1', operationId: 'op-recovery' })));
          }, 10);
        }
      }
      if (value.type === 'turn.completed') completed = true;
    });
  });
  t.after(() => { server.close(); provider.server.close(); });
  const child = spawnWorker(url);
  t.after(() => { if (!child.killed) child.kill(); });
  await child.__status((status) => status.type === 'ready');
  await child.__status((status) => status.type === 'reconnecting');
  await child.__status((status) => status.type === 'ready' && status.connection_attempt >= 2);

  await waitFor(
    () => completed && failureCount >= 2,
    () => `reconnect grant timeout failures=${failureCount} completed=${completed} requests=${provider.requests.length} statuses=${JSON.stringify(child.__output().statuses)}`,
  );
  // Both post-reconnect turns failed closed before the recovery grant was
  // issued (failureCount reached 2 first), so every provider request below
  // necessarily belongs to the freshly granted turn.
  assert.ok(provider.requests.length >= 1, 'only the freshly granted recovery turn may reach the provider');

  child.stdin.write('{"type":"close"}\n');
  await once(child, 'exit');
});

test('session model grants never cross sessions and never leak into worker output', async (t) => {
  let failureCount = 0;
  let completed = false;
  const provider = await startFakeOpenAIProvider({ replyFor: () => ({ text: 'ok' }) });
  const { server, url } = await localServer((socket) => {
    socket.on('message', (message) => {
      const value = JSON.parse(message.toString());
      if (value.type === 'runtime.handshake') {
        socket.send(JSON.stringify(acceptedHandshake()));
        setTimeout(() => {
          socket.send(JSON.stringify(grantFrameFor('session-1', `http://127.0.0.1:${provider.port}/v1`)));
          socket.send(JSON.stringify(startTurnFrame({ sessionId: 'session-2', operationId: 'op-cross' })));
        }, 10);
        return;
      }
      if (value.type === 'turn.failed') failureCount += 1;
      if (value.type === 'turn.completed') completed = true;
    });
  });
  t.after(() => { server.close(); provider.server.close(); });
  const child = spawnWorker(url);
  t.after(() => { if (!child.killed) child.kill(); });
  await child.__status((status) => status.type === 'ready');

  await waitFor(
    () => failureCount >= 1,
    () => `cross-session grant timeout failures=${failureCount} completed=${completed} requests=${provider.requests.length}`,
  );
  assert.equal(completed, false, 'a session without its own grant must not complete a turn');
  assert.equal(provider.requests.length, 0, "session-2 must never consume session-1's grant");

  child.stdin.write('{"type":"close"}\n');
  await once(child, 'exit');
  const output = child.__output();
  assert.doesNotMatch(output.output, /boundary-grant-secret/);
  assert.doesNotMatch(output.errorOutput, /boundary-grant-secret/);
});
