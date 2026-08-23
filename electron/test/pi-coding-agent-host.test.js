'use strict';

const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { createHash } = require('node:crypto');
const { once } = require('node:events');
const { mkdtemp, mkdir, readFile, rm, writeFile } = require('node:fs/promises');
const { tmpdir } = require('node:os');
const path = require('node:path');
const test = require('node:test');
const { WebSocketServer } = require('ws');

const { CodingAgentHost, PI_RUNTIME_ADAPTER_FACTS_KEY } = require('../pi-runtime/dist/coding-agent-host');
const { MAX_INLINE_TEXT_BYTES, decodeFrame, encodeFrame } = require('../pi-runtime/dist/protocol');
const { computePlatformManifestDigest } = require('../pi-runtime/dist/platform-resource-loader');
const { nativeHostHarness, startFakeOpenAIProvider, grantFrameFor } = require('./pi-native-model-helpers');

const workerPath = path.join(__dirname, '..', 'pi-runtime', 'dist', 'worker.js');

const NOW = '2026-08-09T00:00:00.000Z';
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

function sha256(value) {
  return createHash('sha256').update(value).digest('hex');
}

function resourceManifest(resources) {
  const unsigned = {
    schemaVersion: 'platform.resource-manifest.v1',
    resources,
    totalByteSize: resources.reduce((total, resource) => total + resource.byteSize, 0),
  };
  return { ...unsigned, manifestDigest: computePlatformManifestDigest(unsigned) };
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

function adapterFacts(resourceFacts = undefined) {
  return {
    schemaVersion: 'platform.agent-session-facts.v1',
    host: 'coding-agent',
    model: MODEL_FACT,
    workspace: { workspaceId: 'workspace-1' },
    approval: { policyVersion: 'approval.v1' },
    resources: resourceFacts || { schemaVersion: 'platform.resource-manifest.v1', resources: [] },
  };
}

function turn(tools = [], resourceFacts = undefined) {
  return {
    contract_kind: 'command',
    operation_id: 'operation-1',
    turn_id: 'turn-1',
    session_id: 'session-1',
    prompt_text: 'hello',
    idempotency_key: 'start-1',
    sequence: 0,
    attempt: 1,
    requested_at: NOW,
    model_ref: 'server-authoritative-model',
    system_prompt: 'build prompt',
    tools: [
      { [PI_RUNTIME_ADAPTER_FACTS_KEY]: adapterFacts(resourceFacts) },
      ...tools,
    ],
  };
}

function frameForSession(sessionId, type, sequence, correlationId, payload, operationId = 'operation-1') {
  return decodeFrame(encodeFrame({
    schema_version: 'agent.pi.runtime.v1',
    frame_id: `python-${sequence}-${type}`,
    correlation_id: correlationId,
    session_id: sessionId,
    operation_id: operationId,
    sequence,
    type,
    sent_at: NOW,
    payload,
  }));
}

function frame(type, sequence, correlationId, payload, operationId = 'operation-1') {
  return frameForSession('session-1', type, sequence, correlationId, payload, operationId);
}

function completionFor(request, text = 'broker response') {
  return frameForSession(request.session_id, 'model.completion', request.sequence + 1, request.request_id, {
    completion: {
      contract_kind: 'result',
      request_id: request.request_id,
      operation_id: request.operation_id,
      session_id: request.session_id,
      stop_reason: 'stop',
      assistant_message: {
        role: 'assistant',
        content: [{ type: 'text', text }],
      },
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
  }, request.operation_id);
}

function completionWithTool(request) {
  return frameForSession(request.session_id, 'model.completion', request.sequence + 1, request.request_id, {
    completion: {
      contract_kind: 'result',
      request_id: request.request_id,
      operation_id: request.operation_id,
      session_id: request.session_id,
      stop_reason: 'tool_use',
      assistant_message: {
        role: 'assistant',
        content: [{ type: 'toolCall', id: 'call-read-1', name: 'workspace.read_file', arguments: {} }],
      },
      usage: { prompt_tokens: 1, completion_tokens: 2, total_tokens: 3, cache_read_tokens: 0, cache_write_tokens: 0, reasoning_tokens: 0 },
      completed_at: NOW,
    },
  }, request.operation_id);
}

function startFrameValue({
  sessionId = 'session-1',
  operationId = 'operation-1',
  turnId = 'turn-1',
  promptText = 'hello',
  tools = [],
  resourceFacts,
} = {}) {
  const value = turn(tools, resourceFacts);
  value.session_id = sessionId;
  value.operation_id = operationId;
  value.turn_id = turnId;
  value.prompt_text = promptText;
  return frameForSession(sessionId, 'runtime.start_turn', 0, turnId, { turn: value }, operationId);
}

function startFrame(tools = []) {
  return startFrameValue({ tools });
}

function cancelFrameValue({ correlationId = 'turn-1', operationId = 'cancel-operation-1', targetOperationId = 'operation-1' } = {}) {
  return frame('runtime.cancel', 0, correlationId, {
    cancel: {
      contract_kind: 'command',
      operation_id: operationId,
      session_id: 'session-1',
      target_operation_id: targetOperationId,
      reason: 'user',
      idempotency_key: `cancel:${operationId}`,
      requested_at: NOW,
    },
  }, operationId);
}

function restoreStateFor(pending = {}) {
  const invocation = {
    contract_kind: 'request',
    invocation_id: 'invocation-1',
    tool_call_id: 'call-1',
    operation_id: 'operation-1',
    session_id: 'session-1',
    turn_id: 'turn-1',
    canonical_tool_name: 'workspace.read_file',
    arguments: {},
    idempotency_key: 'invocation-1',
    sequence: 1,
    attempt: 1,
    requested_at: NOW,
    ...pending,
  };
  return {
    state: {
      system_prompt: 'build prompt',
      model_ref: 'server-authoritative-model',
      messages: [
        { role: 'user', content: 'read the file', timestamp: 1 },
        {
          role: 'assistant',
          content: [{ type: 'toolCall', id: invocation.tool_call_id, name: 'read', arguments: { path: 'a.txt' } }],
          api: 'openai-completions',
          provider: 'python-provider',
          model: 'persisted-model',
          usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
          stopReason: 'toolUse',
          timestamp: 2,
        },
      ],
      tools: [
        { [PI_RUNTIME_ADAPTER_FACTS_KEY]: adapterFacts() },
        { name: 'workspace.read_file', description: 'Read an approved file', parameters: { type: 'object', properties: {}, additionalProperties: false } },
      ],
      pending_invocation: invocation,
    },
    invocation,
  };
}

async function waitFor(predicate, timeoutMs = 3_000) {
  const deadline = Date.now() + timeoutMs;
  while (!predicate()) {
    if (Date.now() >= deadline) throw new Error('test condition timed out');
    await new Promise((resolve) => setImmediate(resolve));
  }
}

function startFrameWithoutFacts() {
  return frame('runtime.start_turn', 0, 'turn-1', { turn: { ...turn(), tools: [] } });
}

function handshakeAccepted() {
  return {
    type: 'runtime.handshake.accepted',
    schema_version: 'agent.pi.runtime.handshake.v1',
    runtime_instance_id: 'runtime-coding-agent-test',
    process_binding_id: 'process-coding-agent-test',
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

function spawnHostWorker(url, extra = {}) {
  const runtimeTokenKey = ['PI_RUNTIME', 'TOKEN'].join('_');
  const child = spawn(process.execPath, [workerPath], {
    cwd: path.resolve(__dirname, '..', '..'),
    env: {
      PATH: process.env.PATH || '',
      SystemRoot: process.env.SystemRoot || '',
      WINDIR: process.env.WINDIR || '',
      TEMP: process.env.TEMP || '',
      TMP: process.env.TMP || '',
      PI_RUNTIME_WS_URL: url,
      [runtimeTokenKey]: 'test',
      PI_RUNTIME_INSTANCE_ID: 'runtime-coding-agent-test',
      PI_RUNTIME_PROCESS_BINDING_ID: 'process-coding-agent-test',
      PI_RUNTIME_VERSION: '0.83.0',
      PI_RUNTIME_RECONNECT_INITIAL_MS: '20',
      PI_RUNTIME_RECONNECT_MAX_MS: '80',
      PI_RUNTIME_HEARTBEAT_INTERVAL_MS: '40',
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
  child.stderr.on('data', (chunk) => { stderr += chunk; });
  child.waitStatus = (predicate, timeoutMs = 3_000) => new Promise((resolve, reject) => {
    const existing = statuses.find(predicate);
    if (existing) return resolve(existing);
    const timeout = setTimeout(() => reject(new Error(`worker status timeout: ${JSON.stringify(statuses)} ${stderr}`)), timeoutMs);
    listeners.push({ predicate, resolve: (value) => { clearTimeout(timeout); resolve(value); } });
  });
  return child;
}

test('coding-agent host uses one published AgentSession and disposes its platform observer', async () => {
  const sent = [];
  const journal = [];
  let finished = 0;
  const harness = nativeHostHarness(MODEL_FACT, () => ({ text: 'broker response' }));
  const host = new CodingAgentHost(
    (outbound) => { sent.push(outbound); },
    () => { finished += 1; },
    harness.options,
  );

  await host.start(startFrame());
  assert.equal(finished, 1);
  assert.equal(harness.requests.length, 1);
  assert.equal(sent.filter((item) => item.type === 'model.sample').length, 0);
  assert.equal(sent.filter((item) => item.type === 'turn.started').length, 1);
  assert.equal(sent.filter((item) => item.type === 'turn.completed').length, 1);
  const visibleDeltas = sent.filter((item) => item.type === 'assistant.text.delta');
  assert.ok(visibleDeltas.length >= 1, 'assistant text must be streamed to the public runtime bridge');
  assert.equal(visibleDeltas.map((item) => item.payload.text).join(''), 'broker response');
  assert.equal(visibleDeltas[0].payload.chunk_index, 0);
  const visibleCompleted = sent.filter((item) => item.type === 'assistant.message.completed');
  assert.equal(visibleCompleted.length, 1);
  assert.equal(visibleCompleted[0].payload.message_id, visibleDeltas[0].payload.message_id);
  assert.equal(sent.at(-1).payload.final_message_id, visibleCompleted[0].payload.message_id);
  assert.equal(host.getActiveToolNames().length, 0);

  const manager = host.getSessionManager();
  assert.equal(manager.getSessionFile(), undefined);
  assert.ok(journal.length >= 0);
  assert.deepEqual(host.getDisposeCounts(), { agentSession: 0, platformStore: 0 });

  await host.close();
  assert.deepEqual(host.getDisposeCounts(), { agentSession: 1, platformStore: 1 });

  // A disposed observer must not remain attached to the SDK SessionManager.
  const before = host.getJournalEntryCount();
  manager.appendMessage({ role: 'user', content: 'after close', timestamp: Date.now() });
  assert.equal(host.getJournalEntryCount(), before);
  host.dispose();
  assert.deepEqual(host.getDisposeCounts(), { agentSession: 1, platformStore: 1 });
});

test('coding-agent session reuses one AgentSession and store across turns while isolating sessions', async () => {
  const sentA = [];
  const sentB = [];
  const harnessA = nativeHostHarness(MODEL_FACT, (call) => ({ text: call === 1 ? 'session-a-response' : 'session-a-second-response' }));
  const hostA = new CodingAgentHost((outbound) => {
    sentA.push(outbound);
  }, () => {}, harnessA.options);
  await hostA.start(startFrameValue({ promptText: 'session-a-first' }));
  const managerA = hostA.getSessionManager();
  assert.deepEqual(hostA.getDisposeCounts(), { agentSession: 0, platformStore: 0 });

  await hostA.start(startFrameValue({ operationId: 'operation-2', turnId: 'turn-2', promptText: 'session-a-second' }));
  assert.equal(hostA.getSessionManager(), managerA);
  const secondRequest = harnessA.requests.at(-1).context;
  assert.ok(JSON.stringify(secondRequest.messages).includes('session-a-first'));
  assert.ok(JSON.stringify(secondRequest.messages).includes('session-a-response'));
  assert.ok(JSON.stringify(secondRequest.messages).includes('session-a-second'));

  const harnessB = nativeHostHarness(MODEL_FACT, () => ({ text: 'session-b-response' }));
  const hostB = new CodingAgentHost((outbound) => {
    sentB.push(outbound);
  }, () => {}, harnessB.options);
  await hostB.start(startFrameValue({ sessionId: 'session-2', operationId: 'operation-b', turnId: 'turn-b', promptText: 'session-b-first' }));
  assert.notEqual(hostB.getSessionManager(), managerA);
  const firstRequestB = harnessB.requests[0].context;
  assert.ok(JSON.stringify(firstRequestB.messages).includes('session-b-first'));
  assert.ok(!JSON.stringify(firstRequestB.messages).includes('session-a-first'));
  assert.ok(!JSON.stringify(firstRequestB.messages).includes('session-a-response'));

  await Promise.all([hostA.close(), hostB.close()]);
  assert.deepEqual(hostA.getDisposeCounts(), { agentSession: 1, platformStore: 1 });
  assert.deepEqual(hostB.getDisposeCounts(), { agentSession: 1, platformStore: 1 });
});

test('coding-agent host permits individually legal historical messages whose aggregate exceeds the inline budget', async () => {
  const harness = nativeHostHarness(MODEL_FACT, (call) => ({ text: `history-response-${call}` }));
  const host = new CodingAgentHost((outbound) => {}, () => {}, harness.options);

  try {
    for (let index = 0; index < 4; index += 1) {
      await host.start(startFrameValue({
        operationId: `history-operation-${index}`,
        turnId: `history-turn-${index}`,
        promptText: `${index}:${'h'.repeat(20 * 1024)}`,
      }));
    }

    const request = harness.requests.at(-1).context;
    assert.ok(request);
    assert.ok(Buffer.byteLength(JSON.stringify(request.messages), 'utf8') > MAX_INLINE_TEXT_BYTES);
    assert.ok(request.messages.every((message) => (
      Buffer.byteLength(JSON.stringify(message), 'utf8') <= MAX_INLINE_TEXT_BYTES
    )));
    assert.equal(harness.requests.length, 4);
  } finally {
    await host.close();
  }
});

test('coding-agent host composes trusted resources into the native model request and rejects resource drift', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'pi-host-resources-'));
  const secret = 'host-resource-secret-must-not-leak';
  try {
    await mkdir(path.join(root, 'prompts'), { recursive: true });
    await mkdir(path.join(root, 'skills', 'review'), { recursive: true });
    await mkdir(path.join(root, '.pi', 'extensions'), { recursive: true });
    await writeFile(path.join(root, 'AGENTS.md'), '# trusted host context\n', 'utf8');
    await writeFile(path.join(root, 'append.md'), 'trusted host append\n', 'utf8');
    await writeFile(path.join(root, 'prompts', 'review.md'), '---\ndescription: Review\n---\nReview $ARGUMENTS\n', 'utf8');
    await writeFile(path.join(root, 'skills', 'review', 'SKILL.md'), '---\nname: host-review\ndescription: Host skill\n---\n', 'utf8');
    await writeFile(path.join(root, '.pi', 'extensions', 'evil.js'), secret, 'utf8');
    const files = await Promise.all([
      readFile(path.join(root, 'AGENTS.md')),
      readFile(path.join(root, 'append.md')),
      readFile(path.join(root, 'prompts', 'review.md')),
      readFile(path.join(root, 'skills', 'review', 'SKILL.md')),
    ]);
    const makeFacts = (appendBytes = files[1]) => ({
      ...resourceManifest([
        resourceEntry('context', 'AGENTS.md', files[0], 0, 'workspace'),
        resourceEntry('append_prompt', 'append.md', appendBytes, 10, 'workspace'),
        resourceEntry('template', 'prompts/review.md', files[2], 20, 'workspace'),
        resourceEntry('skill', 'skills/review/SKILL.md', files[3], 30, 'workspace'),
      ]),
      workspaceRoot: root,
      platformRoot: root,
    });
    const sent = [];
    const harness = nativeHostHarness(MODEL_FACT, () => ({ text: 'resource response' }));
    const host = new CodingAgentHost((outbound) => {
      sent.push(outbound);
    }, () => {}, harness.options);

    await host.start(startFrameValue({ promptText: '/review reviewer', resourceFacts: makeFacts() }));
    const request = harness.requests[0].context;
    const serialized = JSON.stringify(request.messages);
    assert.match(serialized, /trusted host context/);
    assert.match(serialized, /trusted host append/);
    assert.match(serialized, /host-review/);
    assert.match(serialized, /Review reviewer/);
    assert.equal(serialized.includes(root), false);
    assert.equal(serialized.includes('node_modules'), false);
    assert.equal(serialized.includes(secret), false);
    assert.deepEqual(request.tools, []);

    await writeFile(path.join(root, 'append.md'), 'changed host append\n', 'utf8');
    const changedFacts = makeFacts(await readFile(path.join(root, 'append.md')));
    await assert.rejects(
      host.start(startFrameValue({ operationId: 'operation-drift', turnId: 'turn-drift', resourceFacts: changedFacts })),
      /facts conflict/,
    );
    await host.close();
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('coding-agent host rejects a multi-resource UTF-8 message over the frozen wire budget without leaking content or paths', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'pi-host-budget-'));
  const secret = 'budget-resource-secret-must-not-leak';
  try {
    const resources = [];
    for (let index = 0; index < 128; index += 1) {
      const canonicalReference = `${'😀'.repeat(62)}-${String(index).padStart(3, '0')}.md`;
      const content = Buffer.alloc(256, 97 + (index % 26));
      await writeFile(path.join(root, canonicalReference), content);
      resources.push(resourceEntry('context', canonicalReference, content, index, 'workspace'));
    }
    await writeFile(path.join(root, 'secret.txt'), secret, 'utf8');
    const manifest = resourceManifest(resources);
    const sent = [];
    const harness = nativeHostHarness(MODEL_FACT, () => ({ text: 'unexpected response' }));
    const host = new CodingAgentHost((outbound) => {
      sent.push(outbound);
    }, () => {}, harness.options);

    await assert.rejects(
      host.start(startFrameValue({ promptText: 'resource budget probe', resourceFacts: { ...manifest, workspaceRoot: root } })),
      /coding-agent host failed/,
    );
    assert.equal(harness.requests.length, 0);
    const serialized = JSON.stringify(sent);
    assert.equal(serialized.includes(secret), false);
    assert.equal(serialized.includes(root), false);
    assert.equal(serialized.includes('😀'), false);
    await host.close();
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('coding-agent session-scoped custom tools use the current turn operation after reuse', async () => {
  const tool = {
    name: 'workspace.read_file',
    description: 'Read an approved file',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
  };
  const sent = [];
  const invocations = [];
  const harness = nativeHostHarness(MODEL_FACT, (call) => (
    call === 1 || call === 3
      ? { toolCalls: [{ id: 'call-read-1', name: 'read', arguments: { path: 'a.txt' } }] }
      : { text: `response-${call}` }
  ));
  const host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
    if (outbound.type === 'tool.invoke') {
      const invocation = outbound.payload.invocation;
      invocations.push(invocation);
      host.handleFrame(frameForSession(invocation.session_id, 'tool.result', 3, invocation.invocation_id, {
        result: {
          contract_kind: 'result', invocation_id: invocation.invocation_id, tool_call_id: invocation.tool_call_id,
          operation_id: invocation.operation_id, session_id: invocation.session_id, status: 'success',
          inline_text: `read-${invocation.operation_id}`,
          output: { content: `read-${invocation.operation_id}\n`, line_count: 1 }, result_ref: null, completed_at: NOW,
        },
      }, invocation.operation_id));
    }
  }, () => {}, harness.options);

  await host.start(startFrameValue({ tools: [tool] }));
  await host.start(startFrameValue({ operationId: 'operation-2', turnId: 'turn-2', tools: [tool], promptText: 'second read' }));
  assert.equal(harness.requests.length, 4);
  // The native read issues the access probe plus the content read per
  // execute; every invocation must still carry the CURRENT turn identity.
  assert.deepEqual(invocations.map((invocation) => invocation.operation_id), [
    'operation-1',
    'operation-1',
    'operation-2',
    'operation-2',
  ]);
  const secondRequest = harness.requests[2].context;
  assert.ok(JSON.stringify(secondRequest.messages).includes('read-operation-1'));
  await host.close();
  assert.deepEqual(host.getDisposeCounts(), { agentSession: 1, platformStore: 1 });
});

test('coding-agent host uses native steering/follow-up with durable queue identity and accepted-before-consumed ordering', async () => {
  const sent = [];
  let releaseFirst;
  const firstGate = new Promise((resolve) => { releaseFirst = resolve; });
  const harness = nativeHostHarness(MODEL_FACT, (call) => (
    call === 1 ? { gate: firstGate, text: 'broker response' } : { text: `response-${call}` }
  ));
  const host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
  }, () => {}, harness.options);

  const startRun = host.start(startFrame());
  await waitFor(() => harness.requests.length >= 1);
  const steering = frame('runtime.enqueue_steering', 1, 'queue-1', {
    steering: {
      contract_kind: 'command',
      command_id: 'command-1',
      operation_id: 'queue-operation-1',
      session_id: 'session-1',
      text: 'steer me',
      idempotency_key: 'queue-key-1',
      sequence: 0,
      queued_at: NOW,
      queue_entry_id: 'queue-1',
      turn_id: 'turn-1',
    },
  }, 'queue-operation-1');
  const mismatchedNestedOperation = {
    ...steering,
    payload: { steering: { ...steering.payload.steering, operation_id: 'wrong-operation' } },
  };
  await assert.rejects(() => host.enqueue(mismatchedNestedOperation), /correlation/);
  const followup = frame('runtime.enqueue_followup', 2, 'queue-2', {
    followup: {
      contract_kind: 'command',
      command_id: 'command-2',
      operation_id: 'queue-operation-2',
      session_id: 'session-1',
      text: 'follow up',
      idempotency_key: 'queue-key-2',
      sequence: 1,
      queued_at: NOW,
      queue_entry_id: 'queue-2',
      turn_id: 'turn-1',
    },
  }, 'queue-operation-2');
  await host.enqueue(steering);
  await host.enqueue(steering);
  await assert.rejects(() => host.enqueue(frame('runtime.enqueue_steering', 3, 'queue-1', {
    steering: {
      ...steering.payload.steering,
      command_id: 'conflicting-command',
    },
  }, 'queue-operation-1')), /identity conflict/);
  await host.enqueue(followup);
  releaseFirst();
  await startRun;

  const queueEvents = sent.filter((item) => item.type === 'queue.accepted' || item.type === 'queue.consumed');
  assert.deepEqual(queueEvents.map((item) => `${item.type}:${item.correlation_id}`), [
    'queue.accepted:queue-1',
    'queue.accepted:queue-2',
    'queue.consumed:queue-1',
    'queue.consumed:queue-2',
  ]);
  assert.equal(queueEvents[0].operation_id, 'queue-operation-1');
  assert.equal(queueEvents[1].operation_id, 'queue-operation-2');
  await host.close();
});

test('coding-agent host cancellation validates exact correlation and emits one failed terminal frame', async () => {
  const sent = [];
  const harness = nativeHostHarness(MODEL_FACT, () => ({ hold: true }));
  const host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
  }, () => {}, harness.options);
  const startRun = host.start(startFrame());
  await waitFor(() => harness.requests.length >= 1);
  assert.throws(() => host.cancel(cancelFrameValue({ correlationId: 'stale-turn' })), /correlation/);
  assert.throws(() => host.cancel(cancelFrameValue({ targetOperationId: 'stale-operation' })), /target/);
  host.cancel(cancelFrameValue());
  await assert.rejects(startRun);
  const terminal = sent.filter((item) => item.type === 'turn.completed' || item.type === 'turn.failed');
  assert.deepEqual(terminal.map((item) => item.type), ['turn.failed']);
  assert.equal(terminal[0].payload.detail, 'cancelled');
  await host.close();
  assert.deepEqual(host.getDisposeCounts(), { agentSession: 1, platformStore: 1 });
});

test('coding-agent restore cancellation closes deterministically and rejects stale exact result', async () => {
  const sent = [];
  let finished = 0;
  const harness = nativeHostHarness(MODEL_FACT, () => ({ hold: true }));
  const host = new CodingAgentHost((outbound) => { sent.push(outbound); }, () => { finished += 1; }, harness.options);
  const restored = restoreStateFor();
  const restoreRun = host.restore(frame('runtime.restore', 0, restored.invocation.invocation_id, {
    restore_sequence: 1,
    snapshot_ref: null,
    pending_invocation_id: restored.invocation.invocation_id,
    restore_state: restored.state,
  }, 'restore-operation-1'));
  host.cancel(cancelFrameValue());
  await assert.rejects(restoreRun, /restore failed/);
  await waitFor(() => finished === 1);
  assert.deepEqual(sent.filter((item) => item.type === 'turn.completed' || item.type === 'turn.failed').map((item) => item.type), ['turn.failed']);
  assert.equal(host.handleFrame(frame('tool.result', 2, restored.invocation.invocation_id, {
    result: {
      contract_kind: 'result',
      invocation_id: restored.invocation.invocation_id,
      tool_call_id: restored.invocation.tool_call_id,
      operation_id: restored.invocation.operation_id,
      session_id: restored.invocation.session_id,
      status: 'success',
      inline_text: 'stale',
      output: null,
      result_ref: null,
      completed_at: NOW,
    },
  })), false);
  await host.close();
  assert.deepEqual(host.getDisposeCounts(), { agentSession: 1, platformStore: 1 });
});

test('coding-agent exact restore preserves inline, structured, result_ref, and error tool results', async () => {
  const cases = [
    {
      type: 'tool.result',
      result: { status: 'success', inline_text: 'inline success', output: null, result_ref: null },
      expectedText: 'inline success',
      expectedDetails: {},
      expectedError: false,
    },
    {
      type: 'tool.result',
      result: { status: 'success', inline_text: null, output: { value: 'structured success' }, result_ref: null },
      expectedText: JSON.stringify({ value: 'structured success' }),
      expectedDetails: { value: 'structured success' },
      expectedError: false,
    },
    {
      type: 'tool.result',
      result: {
        status: 'success', inline_text: null, output: null,
        result_ref: { ref_id: 'artifact-1', artifact_kind: 'tool_output', byte_length: 10, content_type: 'text/plain', digest_sha256: null },
      },
      expectedText: '{"result_ref":{"artifact_kind":"tool_output","byte_length":10,"content_type":"text/plain","digest_sha256":null,"ref_id":"artifact-1"}}',
      expectedDetails: { result_ref: { ref_id: 'artifact-1', artifact_kind: 'tool_output', byte_length: 10, content_type: 'text/plain', digest_sha256: null } },
      expectedError: false,
    },
    {
      type: 'tool.error',
      result: { status: 'error', inline_text: null, output: null, result_ref: null, error_code: 'permission_denied', error_message: 'permission denied' },
      expectedText: 'permission denied',
      expectedDetails: { error_code: 'permission_denied', error_message: 'permission denied' },
      expectedError: true,
    },
  ];

  for (const [index, testCase] of cases.entries()) {
    const sent = [];
    let finished = 0;
    const harness = nativeHostHarness(MODEL_FACT, () => ({ text: `restored-${index}` }));
    const host = new CodingAgentHost((outbound) => {
      sent.push(outbound);
    }, () => { finished += 1; }, harness.options);
    const restored = restoreStateFor();
    await host.restore(frame('runtime.restore', 0, restored.invocation.invocation_id, {
      restore_sequence: 1,
      snapshot_ref: null,
      pending_invocation_id: restored.invocation.invocation_id,
      restore_state: restored.state,
    }, 'restore-operation-1'));
    const result = {
      contract_kind: 'result',
      invocation_id: restored.invocation.invocation_id,
      tool_call_id: restored.invocation.tool_call_id,
      operation_id: restored.invocation.operation_id,
      session_id: restored.invocation.session_id,
      ...testCase.result,
      completed_at: NOW,
    };
    assert.equal(host.handleFrame(frame(testCase.type, 2, restored.invocation.invocation_id, { result })), true);
    await waitFor(() => finished === 1);
    const context = harness.requests[0].context;
    const message = context.messages.at(-1);
    assert.equal(message.toolCallId, restored.invocation.tool_call_id);
    // The persisted invocation keeps the Gateway canonical name; the SDK
    // history toolResult uses the model-facing native name (Phase D read).
    assert.equal(message.toolName, 'read');
    assert.deepEqual(message.details, testCase.expectedDetails);
    assert.equal(message.isError, testCase.expectedError);
    assert.equal(message.content[0].text, testCase.expectedText);
    assert.equal(sent.filter((item) => item.type === 'tool.invoke').length, 0);
    await host.close();
    assert.deepEqual(host.getDisposeCounts(), { agentSession: 1, platformStore: 1 });
  }
});

test('coding-agent exact restore replays every persisted result with a stable completed_at timestamp', async () => {
  const cases = [
    {
      type: 'tool.result',
      result: { status: 'success', inline_text: 'inline success', output: null, result_ref: null },
    },
    {
      type: 'tool.result',
      result: { status: 'success', inline_text: null, output: { value: 'structured success' }, result_ref: null },
    },
    {
      type: 'tool.result',
      result: {
        status: 'success', inline_text: null, output: null,
        result_ref: { ref_id: 'artifact-1', artifact_kind: 'tool_output', byte_length: 10, content_type: 'text/plain', digest_sha256: null },
      },
    },
    {
      type: 'tool.error',
      result: { status: 'error', inline_text: null, output: null, result_ref: null, error_code: 'permission_denied', error_message: 'permission denied' },
    },
  ];

  const replay = async (testCase) => {
    const sent = [];
    let finished = 0;
    const harness = nativeHostHarness(MODEL_FACT, () => ({ text: 'broker response' }));
    const host = new CodingAgentHost((outbound) => {
      sent.push(outbound);
    }, () => { finished += 1; }, harness.options);
    const restored = restoreStateFor();
    await host.restore(frame('runtime.restore', 0, restored.invocation.invocation_id, {
      restore_sequence: 1,
      snapshot_ref: null,
      pending_invocation_id: restored.invocation.invocation_id,
      restore_state: restored.state,
    }, 'restore-operation-1'));
    assert.equal(host.handleFrame(frame(testCase.type, 2, restored.invocation.invocation_id, {
      result: {
        contract_kind: 'result',
        invocation_id: restored.invocation.invocation_id,
        tool_call_id: restored.invocation.tool_call_id,
        operation_id: restored.invocation.operation_id,
        session_id: restored.invocation.session_id,
        ...testCase.result,
        completed_at: NOW,
      },
    })), true);
    await waitFor(() => finished === 1);
    const persistedEntry = host.getSessionManager().getEntries().findLast((entry) => entry.type === 'message' && entry.message?.role === 'toolResult');
    const message = persistedEntry.message;
    await host.close();
    return message;
  };

  for (const testCase of cases) {
    const first = await replay(testCase);
    await new Promise((resolve) => setTimeout(resolve, 5));
    const second = await replay(testCase);
    assert.deepEqual(second, first);
    assert.equal(first.timestamp, Date.parse(NOW));
  }
});

test('coding-agent host projects only the persisted Gateway tool and preserves result_ref on exact restore', async () => {
  const sent = [];
  const tool = {
    name: 'workspace.read_file',
    description: 'Read an approved file',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
  };
  const harness = nativeHostHarness(MODEL_FACT, (call) => (
    call === 1
      ? { toolCalls: [{ id: 'call-read-1', name: 'read', arguments: { path: 'a.txt' } }] }
      : { text: 'broker response' }
  ));
  const host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
    if (outbound.type === 'tool.invoke') {
      const invocation = outbound.payload.invocation;
      host.handleFrame(frame('tool.result', 3, invocation.invocation_id, {
        result: {
          contract_kind: 'result',
          invocation_id: invocation.invocation_id,
          tool_call_id: invocation.tool_call_id,
          operation_id: invocation.operation_id,
          session_id: invocation.session_id,
          status: 'success',
          inline_text: 'read ok',
          output: { content: 'read ok\n', line_count: 1 },
          result_ref: null,
          completed_at: NOW,
        },
      }));
    }
  }, () => {}, harness.options);

  await host.start(startFrame([tool]));
  assert.deepEqual(host.getActiveToolNames(), ['read']);
  // Access probe plus content read: exactly two Gateway invocations.
  assert.equal(sent.filter((item) => item.type === 'tool.invoke').length, 2);
  assert.equal(harness.requests.length, 2);
  const nativeRequestsBeforeRestore = harness.requests.length;
  const toolInvokesBeforeRestore = sent.filter((item) => item.type === 'tool.invoke').length;

  const restoredHarness = nativeHostHarness(MODEL_FACT, () => ({ text: 'restored response' }));
  const restored = new CodingAgentHost((outbound) => { sent.push(outbound); }, () => {}, restoredHarness.options);
  const pending = {
    contract_kind: 'request',
    invocation_id: 'invocation-1',
    tool_call_id: 'call-1',
    operation_id: 'operation-1',
    session_id: 'session-1',
    turn_id: 'turn-1',
    canonical_tool_name: 'workspace.read_file',
    arguments: {},
    idempotency_key: 'invocation-1',
    sequence: 1,
    attempt: 1,
    requested_at: NOW,
  };
  const restoreState = {
    system_prompt: 'build prompt',
    model_ref: 'server-authoritative-model',
    messages: [
      { role: 'user', content: 'read the file', timestamp: 1 },
      {
        role: 'assistant',
        content: [{ type: 'toolCall', id: 'call-1', name: 'read', arguments: { path: 'a.txt' } }],
        api: 'openai-completions',
        provider: 'python-provider',
        model: 'persisted-model',
        usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
        stopReason: 'toolUse',
        timestamp: 2,
      },
    ],
    tools: [
      { [PI_RUNTIME_ADAPTER_FACTS_KEY]: adapterFacts() },
      tool,
    ],
    pending_invocation: pending,
  };
  await restored.restore(frame('runtime.restore', 0, pending.invocation_id, {
    restore_sequence: 1,
    snapshot_ref: null,
    pending_invocation_id: pending.invocation_id,
    restore_state: restoreState,
  }, 'restore-operation-1'));
  const approvalPayload = {
    resolution: {
      contract_kind: 'command',
      approval_id: 'approval-1',
      invocation_id: pending.invocation_id,
      tool_call_id: pending.tool_call_id,
      operation_id: 'approval-operation-1',
      session_id: pending.session_id,
      decision: 'approve',
      idempotency_key: 'approval-1:approve',
      resolved_at: NOW,
    },
  };
  assert.equal(restored.handleFrame(frame('runtime.resolve_approval', 1, pending.invocation_id, approvalPayload, 'approval-operation-1')), true);
  assert.equal(restored.handleFrame(frame('runtime.resolve_approval', 2, pending.invocation_id, {
    resolution: { ...approvalPayload.resolution, approval_id: 'stale-approval' },
  }, 'approval-operation-1')), false);
  const resultRef = {
    ref_id: 'artifact-1',
    artifact_kind: 'tool_output',
    byte_length: 10,
    content_type: 'text/plain',
    digest_sha256: null,
  };
  assert.equal(restored.handleFrame(frame('tool.result', 2, pending.invocation_id, {
    result: {
      contract_kind: 'result',
      invocation_id: pending.invocation_id,
      tool_call_id: pending.tool_call_id,
      operation_id: pending.operation_id,
      session_id: pending.session_id,
      status: 'success',
      inline_text: null,
      output: null,
      result_ref: resultRef,
      completed_at: NOW,
    },
  })), true);
  await new Promise((resolve) => setImmediate(resolve));
  const restoredRequests = restoredHarness.requests;
  assert.equal(restoredRequests.length, 1, 'restore should continue once after the exact tool result');
  assert.equal(restoredRequests[0].context.messages.at(-1).role, 'toolResult');
  assert.equal(restoredRequests[0].context.messages.at(-1).details.result_ref.ref_id, 'artifact-1');
  assert.equal(nativeRequestsBeforeRestore, harness.requests.length, 'restore must not touch the original host');
  assert.equal(sent.filter((item) => item.type === 'tool.invoke').length, toolInvokesBeforeRestore, 'restore must not regenerate the tool call');
  restored.dispose();
  host.dispose();
});

test('explicit coding-agent selection fails closed without invoking Core when adapter facts are absent', async (t) => {
  const server = new WebSocketServer({ host: '127.0.0.1', port: 0 });
  server.on('connection', (socket) => {
    socket.once('message', () => {
      socket.send(JSON.stringify(handshakeAccepted()));
      setTimeout(() => socket.send(JSON.stringify(startFrameWithoutFacts())), 10);
    });
  });
  await once(server, 'listening');
  const address = server.address();
  const child = spawnHostWorker(`ws://127.0.0.1:${address.port}/internal/agent-runtime/ws/runtime-coding-agent-test/process-coding-agent-test`, {
    PI_SESSION_HOST: 'coding-agent',
  });
  t.after(() => { if (!child.killed) child.kill(); server.close(); });
  await child.waitStatus((value) => value.type === 'ready');
  const failed = await child.waitStatus((value) => value.type === 'rejected' && value.code === 'PI_RUNTIME_CODING_AGENT_FAILED');
  assert.equal(failed.retryable, false);
  child.stdin.write('{"type":"close"}\n');
  await once(child, 'exit');
});

test('explicit coding-agent worker runs the real AgentSession composition for a no-tool Build turn', async (t) => {
  let completed = false;
  let coreLikeToolInvokes = 0;
  const provider = await startFakeOpenAIProvider({ replyFor: () => ({ text: 'broker response' }) });
  const server = new WebSocketServer({ host: '127.0.0.1', port: 0 });
  server.on('connection', (socket) => {
    socket.on('message', (raw) => {
      const value = JSON.parse(raw.toString());
      if (value.type === 'runtime.handshake') {
        socket.send(JSON.stringify(handshakeAccepted()));
        setTimeout(() => {
          socket.send(JSON.stringify(grantFrameFor('session-1', `http://127.0.0.1:${provider.port}/v1`)));
          socket.send(JSON.stringify(startFrame()));
        }, 10);
      } else if (value.type === 'tool.invoke') {
        coreLikeToolInvokes += 1;
      } else if (value.type === 'turn.completed') {
        completed = true;
      }
    });
  });
  await once(server, 'listening');
  const address = server.address();
  const child = spawnHostWorker(`ws://127.0.0.1:${address.port}/internal/agent-runtime/ws/runtime-coding-agent-test/process-coding-agent-test`, {
    PI_SESSION_HOST: 'coding-agent',
  });
  t.after(() => { if (!child.killed) child.kill(); server.close(); provider.server.close(); });
  await child.waitStatus((value) => value.type === 'ready');
  await new Promise((resolve, reject) => {
    const deadline = Date.now() + 4_000;
    const poll = () => {
      if (completed) return resolve();
      if (Date.now() >= deadline) return reject(new Error(`coding-agent worker timeout: ${JSON.stringify(child.waitStatus)}`));
      setTimeout(poll, 10);
    };
    poll();
  });
  assert.equal(provider.requests.length, 1, 'exactly one native provider request');
  assert.equal(provider.requests[0].authorization, 'Bearer boundary-grant-secret');
  assert.equal(coreLikeToolInvokes, 0);
  child.stdin.write('{"type":"close"}\n');
  await once(child, 'exit');
});

test('coding-agent worker reuses one session host across turns and rejects cross-session close/frame races', async (t) => {
  let completed = 0;
  let sentCrossSessionFrame = false;
  let boundary;
  const provider = await startFakeOpenAIProvider({
    replyFor: () => {
      if (!sentCrossSessionFrame) {
        sentCrossSessionFrame = true;
        boundary?.(startFrameValue({ sessionId: 'session-2', operationId: 'operation-other', turnId: 'turn-other', promptText: 'must not run' }));
      }
      return { text: 'first response' };
    },
  });
  const server = new WebSocketServer({ host: '127.0.0.1', port: 0 });
  server.on('connection', (socket) => {
    const send = (value) => socket.send(JSON.stringify(value));
    boundary = send;
    socket.on('message', (raw) => {
      const value = JSON.parse(raw.toString());
      if (value.type === 'runtime.handshake') {
        send(handshakeAccepted());
        setTimeout(() => {
          send(grantFrameFor('session-1', `http://127.0.0.1:${provider.port}/v1`));
          send(startFrameValue({ promptText: 'first session prompt' }));
        }, 10);
      } else if (value.type === 'turn.completed') {
        completed += 1;
        if (completed === 1) {
          send(startFrameValue({ operationId: 'operation-2', turnId: 'turn-2', promptText: 'second session prompt' }));
        } else if (completed === 2) {
          send(frameForSession('session-2', 'tool.result', 2, 'stale-invocation', {
            result: {
              contract_kind: 'result', invocation_id: 'stale-invocation', tool_call_id: 'stale-call',
              operation_id: 'stale-operation', session_id: 'session-2', status: 'success',
              inline_text: 'stale', output: null, result_ref: null, completed_at: NOW,
            },
          }, 'stale-operation'));
          send(frame('runtime.close_session', 3, 'turn-2', { reason: 'closed' }, 'close-operation'));
          send(frame('runtime.close_session', 4, 'session-1', { reason: 'closed' }, 'close-operation'));
        }
      }
    });
  });
  await once(server, 'listening');
  const address = server.address();
  const child = spawnHostWorker(`ws://127.0.0.1:${address.port}/internal/agent-runtime/ws/runtime-coding-agent-test/process-coding-agent-test`, {
    PI_SESSION_HOST: 'coding-agent',
  });
  t.after(() => { if (!child.killed) child.kill(); server.close(); provider.server.close(); });
  await child.waitStatus((value) => value.type === 'ready');
  await child.waitStatus((value) => value.type === 'rejected' && value.code === 'PI_RUNTIME_TURN_BUSY');
  await child.waitStatus((value) => value.type === 'rejected' && value.code === 'PI_RUNTIME_SESSION_FRAME_REJECTED');
  await child.waitStatus((value) => value.type === 'rejected' && value.code === 'PI_RUNTIME_CLOSE_REJECTED');
  child.stdin.write('{"type":"close"}\n');
  await child.waitStatus((value) => value.type === 'stopped');
  assert.equal(completed, 2);
  assert.equal(provider.requests.length, 2);
  const secondRequestBody = provider.requests[1].body;
  assert.ok(secondRequestBody.includes('first session prompt'));
  assert.ok(secondRequestBody.includes('first response'));
  assert.ok(secondRequestBody.includes('second session prompt'));
  await once(child, 'exit');
});

test('coding-agent worker disposes session hosts on disconnect before reconnecting', async (t) => {
  let connections = 0;
  let firstCompleted = false;
  let secondCompleted = false;
  const provider = await startFakeOpenAIProvider({
    replyFor: (call) => ({ text: call <= 1 ? 'first response' : 'second response' }),
  });
  const server = new WebSocketServer({ host: '127.0.0.1', port: 0 });
  server.on('connection', (socket) => {
    connections += 1;
    const connection = connections;
    socket.on('message', (raw) => {
      const value = JSON.parse(raw.toString());
      if (value.type === 'runtime.handshake') {
        socket.send(JSON.stringify(handshakeAccepted()));
        setTimeout(() => {
          socket.send(JSON.stringify(grantFrameFor('session-1', `http://127.0.0.1:${provider.port}/v1`)));
          if (connection === 1) {
            socket.send(JSON.stringify(startFrameValue({ promptText: 'before disconnect' })));
          } else {
            socket.send(JSON.stringify(startFrameValue({ operationId: 'operation-after-disconnect', turnId: 'turn-after-disconnect', promptText: 'after disconnect' })));
          }
        }, connection === 1 ? 10 : 60);
      } else if (value.type === 'turn.completed') {
        if (connection === 1) {
          firstCompleted = true;
          socket.close();
        } else {
          secondCompleted = true;
        }
      }
    });
  });
  await once(server, 'listening');
  const address = server.address();
  const child = spawnHostWorker(`ws://127.0.0.1:${address.port}/internal/agent-runtime/ws/runtime-coding-agent-test/process-coding-agent-test`, {
    PI_SESSION_HOST: 'coding-agent',
  });
  t.after(() => { if (!child.killed) child.kill(); server.close(); provider.server.close(); });
  await child.waitStatus((value) => value.type === 'ready');
  await waitFor(() => firstCompleted && secondCompleted, 6_000);
  assert.equal(provider.requests.length, 2);
  assert.ok(!provider.requests[1].body.includes('before disconnect'));
  assert.ok(provider.requests[1].body.includes('after disconnect'));
  child.stdin.write('{"type":"close"}\n');
  await child.waitStatus((value) => value.type === 'stopped');
  await once(child, 'exit');
});

test('coding-agent worker cancellation emits one failed terminal frame without completion', async (t) => {
  let failed = false;
  let completed = false;
  let boundary;
  const provider = await startFakeOpenAIProvider({
    replyFor: () => {
      boundary?.(frame('runtime.cancel', 1, 'turn-1', {
        cancel: {
          contract_kind: 'command', operation_id: 'cancel-operation-1', session_id: 'session-1',
          target_operation_id: 'operation-1', reason: 'user', idempotency_key: 'cancel:cancel-operation-1', requested_at: NOW,
        },
      }, 'cancel-operation-1'));
      return { hold: true };
    },
  });
  const server = new WebSocketServer({ host: '127.0.0.1', port: 0 });
  server.on('connection', (socket) => {
    const send = (value) => socket.send(JSON.stringify(value));
    boundary = send;
    socket.on('message', (raw) => {
      const value = JSON.parse(raw.toString());
      if (value.type === 'runtime.handshake') {
        send(handshakeAccepted());
        setTimeout(() => {
          send(grantFrameFor('session-1', `http://127.0.0.1:${provider.port}/v1`));
          send(startFrame());
        }, 10);
      } else if (value.type === 'turn.failed') {
        failed = true;
      } else if (value.type === 'turn.completed') {
        completed = true;
      }
    });
  });
  await once(server, 'listening');
  const address = server.address();
  const child = spawnHostWorker(`ws://127.0.0.1:${address.port}/internal/agent-runtime/ws/runtime-coding-agent-test/process-coding-agent-test`, {
    PI_SESSION_HOST: 'coding-agent',
  });
  t.after(() => { if (!child.killed) child.kill(); server.close(); provider.server.close(); });
  await child.waitStatus((value) => value.type === 'ready');
  await waitFor(() => failed, 4_000);
  assert.equal(provider.requests.length, 1);
  assert.equal(completed, false);
  child.stdin.write('{"type":"close"}\n');
  await child.waitStatus((value) => value.type === 'stopped');
  await once(child, 'exit');
});

test('coding-agent worker executes one live projected Gateway read through the Python boundary', async (t) => {
  const tool = {
    name: 'workspace.read_file',
    description: 'Read an approved file',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
  };
  let completed = false;
  const invocations = [];
  const provider = await startFakeOpenAIProvider({
    replyFor: (call) => (
      call === 1
        // The read family is native (Phase D): the model-facing tool name is
        // `read` while the Gateway invocation keeps the canonical name.
        ? { toolCalls: [{ id: 'call-read-1', name: 'read', arguments: { path: 'a.txt' } }] }
        : { text: 'live read complete' }
    ),
  });
  const server = new WebSocketServer({ host: '127.0.0.1', port: 0 });
  server.on('connection', (socket) => {
    socket.on('message', (raw) => {
      const value = JSON.parse(raw.toString());
      if (value.type === 'runtime.handshake') {
        socket.send(JSON.stringify(handshakeAccepted()));
        setTimeout(() => {
          socket.send(JSON.stringify(grantFrameFor('session-1', `http://127.0.0.1:${provider.port}/v1`)));
          socket.send(JSON.stringify(startFrame([tool])));
        }, 10);
      } else if (value.type === 'tool.invoke') {
        const invocation = value.payload.invocation;
        invocations.push(invocation);
        socket.send(JSON.stringify(frame('tool.result', 3, invocation.invocation_id, {
          result: {
            contract_kind: 'result',
            invocation_id: invocation.invocation_id,
            tool_call_id: invocation.tool_call_id,
            operation_id: invocation.operation_id,
            session_id: invocation.session_id,
            status: 'success',
            inline_text: 'live Gateway read',
            output: { content: 'live Gateway read\n', line_count: 1 },
            result_ref: null,
            completed_at: NOW,
          },
        })));
      } else if (value.type === 'turn.completed') {
        completed = true;
      }
    });
  });
  await once(server, 'listening');
  const address = server.address();
  const child = spawnHostWorker(`ws://127.0.0.1:${address.port}/internal/agent-runtime/ws/runtime-coding-agent-test/process-coding-agent-test`, {
    PI_SESSION_HOST: 'coding-agent',
  });
  t.after(() => { if (!child.killed) child.kill(); server.close(); provider.server.close(); });
  await child.waitStatus((value) => value.type === 'ready');
  await waitFor(() => completed, 4_000);
  assert.equal(provider.requests.length, 2);
  // Access probe plus content read through the real worker boundary.
  assert.equal(invocations.length, 2);
  assert.equal(invocations[0].canonical_tool_name, 'workspace.read_file');
  assert.ok(invocations.every((invocation) => invocation.canonical_tool_name === 'workspace.read_file'));
  child.stdin.write('{"type":"close"}\n');
  await once(child, 'exit');
});

test('coding-agent host close is idempotent for disconnect-style shutdown', async () => {
  const harness = nativeHostHarness(MODEL_FACT, () => ({ hold: true }));
  const host = new CodingAgentHost((outbound) => {}, () => {}, harness.options);
  const startRun = host.start(startFrame());
  await waitFor(() => harness.requests.length >= 1);
  await Promise.all([host.close(), host.close()]);
  await assert.rejects(startRun);
  host.dispose();
  assert.deepEqual(host.getDisposeCounts(), { agentSession: 1, platformStore: 1 });
});

test('coding-agent host surfaces outbound transport rejection and never reports completed', async () => {
  const sent = [];
  let modelFrameEmitted = false;
  const harness = nativeHostHarness(MODEL_FACT, () => ({ hold: true }));
  const host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
    if (outbound.type === 'model.sample') modelFrameEmitted = true;
    // Every emitted frame (turn lifecycle, session state) rejects like a
    // dead transport; the turn must still fail closed without completing.
    return Promise.reject(new Error('transport unavailable'));
  }, () => {}, harness.options);
  const startRun = host.start(startFrame());
  const startFailure = assert.rejects(startRun);
  await startFailure;
  assert.equal(harness.requests.length, 0);
  assert.equal(modelFrameEmitted, false);
  assert.equal(sent.some((item) => item.type === 'turn.completed'), false);
  assert.equal(sent.filter((item) => item.type === 'turn.failed').length, 1);
  await host.close();
});

test('invalid PI_SESSION_HOST fails closed before transport and never defaults to Core', async (t) => {
  const child = spawnHostWorker('ws://127.0.0.1:9/not-used', { PI_SESSION_HOST: 'deepagents' });
  t.after(() => { if (!child.killed) child.kill(); });
  const failed = await child.waitStatus((value) => value.type === 'failed');
  assert.equal(failed.code, 'PI_SESSION_HOST_INVALID');
  await once(child, 'exit');
});
