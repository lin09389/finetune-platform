'use strict';

const assert = require('node:assert/strict');
const { once } = require('node:events');
const fs = require('node:fs');
const path = require('node:path');
const { spawn } = require('node:child_process');
const test = require('node:test');
const { WebSocketServer } = require('ws');

const repoRoot = path.resolve(__dirname, '..', '..');
const workerPath = path.join(repoRoot, 'electron', 'pi-runtime', 'dist', 'worker.js');
const TOKEN = 'pi-worker-test-process-token';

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
  child.__output = () => ({ output, errorOutput });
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

function modelSampleMessage() {
  return {
    schema_version: 'agent.pi.runtime.v1',
    frame_id: 'sample-frame-1',
    correlation_id: 'request-1',
    session_id: 'session-1',
    operation_id: 'operation-1',
    sequence: 0,
    type: 'model.sample',
    sent_at: '2026-08-02T04:00:00Z',
    payload: {
      request: {
        contract_kind: 'request',
        request_id: 'request-1',
        operation_id: 'operation-1',
        session_id: 'session-1',
        turn_id: 'turn-1',
        model_ref: 'pi-model-ref-is-not-authority',
        messages: [{ role: 'user', content: 'hello' }],
        tools: [],
        idempotency_key: 'idempotency-1',
        sequence: 0,
        attempt: 1,
        requested_at: '2026-08-02T04:00:00Z',
      },
    },
  };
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

test('compiled worker keeps turn/tool execution gated while accepting the model bridge direction', async (t) => {
  let socketRef;
  let modelSampleReceived = false;
  const { server, url } = await localServer((socket) => {
    socketRef = socket;
    socket.once('message', () => {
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
    });
    socket.on('message', (message) => {
      try {
        if (JSON.parse(message.toString()).type === 'model.sample') modelSampleReceived = true;
      } catch (_error) {
        // Handshake and model frames are validated by the worker under test.
      }
    });
  });
  t.after(() => server.close());
  const child = spawnWorker(url);
  t.after(() => { if (!child.killed) child.kill(); });
  await child.__status((status) => status.type === 'ready');

  child.stdin.write(JSON.stringify({ type: 'send-frame', frame: modelSampleMessage() }) + '\n');
  await new Promise((resolve, reject) => {
    const deadline = Date.now() + 1_000;
    const poll = () => {
      if (modelSampleReceived) {
        resolve();
        return;
      }
      if (Date.now() >= deadline) {
        reject(new Error('worker did not send model.sample'));
        return;
      }
      setTimeout(poll, 10);
    };
    poll();
  });

  child.stdin.write(JSON.stringify({ type: 'send-frame', frame: {
    schema_version: 'agent.pi.runtime.v1',
    frame_id: 'unsupported-frame',
    correlation_id: 'unsupported-correlation',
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
        prompt_text: 'not ready',
        sequence: 0,
        attempt: 1,
        requested_at: '2026-08-02T04:00:00Z',
      },
    },
  } }) + '\n');
  const rejected = await child.__status((status) => status.type === 'rejected');
  assert.equal(rejected.code, 'PI_RUNTIME_NOT_READY');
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
