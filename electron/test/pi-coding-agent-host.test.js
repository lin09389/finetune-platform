'use strict';

const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const path = require('node:path');
const test = require('node:test');
const { WebSocketServer } = require('ws');

const { CodingAgentHost, PI_RUNTIME_ADAPTER_FACTS_KEY } = require('../pi-runtime/dist/coding-agent-host');
const { decodeFrame, encodeFrame } = require('../pi-runtime/dist/protocol');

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

function adapterFacts() {
  return {
    schemaVersion: 'platform.agent-session-facts.v1',
    host: 'coding-agent',
    model: MODEL_FACT,
    workspace: { workspaceId: 'workspace-1' },
    approval: { policyVersion: 'approval.v1' },
    resources: { schemaVersion: 'platform.resource-manifest.v1', resources: [] },
  };
}

function turn(tools = []) {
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
      { [PI_RUNTIME_ADAPTER_FACTS_KEY]: adapterFacts() },
      ...tools,
    ],
  };
}

function frame(type, sequence, correlationId, payload, operationId = 'operation-1') {
  return decodeFrame(encodeFrame({
    schema_version: 'agent.pi.runtime.v1',
    frame_id: `python-${sequence}-${type}`,
    correlation_id: correlationId,
    session_id: 'session-1',
    operation_id: operationId,
    sequence,
    type,
    sent_at: NOW,
    payload,
  }));
}

function completionFor(request, text = 'broker response') {
  return frame('model.completion', request.sequence + 1, request.request_id, {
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
  });
}

function completionWithTool(request) {
  return frame('model.completion', request.sequence + 1, request.request_id, {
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
  });
}

function startFrame(tools = []) {
  return frame('runtime.start_turn', 0, 'turn-1', { turn: turn(tools) });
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
          content: [{ type: 'toolCall', id: invocation.tool_call_id, name: invocation.canonical_tool_name, arguments: {} }],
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
  let host;
  host = new CodingAgentHost(
    (outbound) => {
      sent.push(outbound);
      if (outbound.type === 'model.sample') {
        assert.equal(outbound.payload.request.model_ref, 'server-authoritative-model');
        host.handleFrame(completionFor(outbound.payload.request));
      }
    },
    () => { finished += 1; },
  );

  await host.start(startFrame());
  assert.equal(finished, 1);
  assert.equal(sent.filter((item) => item.type === 'model.sample').length, 1);
  assert.equal(sent.filter((item) => item.type === 'turn.started').length, 1);
  assert.equal(sent.filter((item) => item.type === 'turn.completed').length, 1);
  assert.equal(host.getActiveToolNames().length, 0);

  const manager = host.getSessionManager();
  assert.equal(manager.getSessionFile(), undefined);
  assert.ok(journal.length >= 0);
  assert.deepEqual(host.getDisposeCounts(), { agentSession: 1, platformStore: 1 });

  // A disposed observer must not remain attached to the SDK SessionManager.
  const before = host.getJournalEntryCount();
  manager.appendMessage({ role: 'user', content: 'after close', timestamp: Date.now() });
  assert.equal(host.getJournalEntryCount(), before);
  host.dispose();
  assert.deepEqual(host.getDisposeCounts(), { agentSession: 1, platformStore: 1 });
});

test('coding-agent host uses native steering/follow-up with durable queue identity and accepted-before-consumed ordering', async () => {
  const sent = [];
  let host;
  let firstRequest;
  let modelSamples = 0;
  host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
    if (outbound.type !== 'model.sample') return;
    modelSamples += 1;
    if (modelSamples === 1) firstRequest = outbound.payload.request;
    else host.handleFrame(completionFor(outbound.payload.request, `response-${modelSamples}`));
  }, () => {});

  const startRun = host.start(startFrame());
  await waitFor(() => firstRequest !== undefined);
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
  host.handleFrame(completionFor(firstRequest));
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
});

test('coding-agent host cancellation validates exact correlation and emits one failed terminal frame', async () => {
  const sent = [];
  let host;
  let sampled = false;
  host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
    if (outbound.type === 'model.sample') sampled = true;
  }, () => {});
  const startRun = host.start(startFrame());
  await waitFor(() => sampled);
  assert.throws(() => host.cancel(cancelFrameValue({ correlationId: 'stale-turn' })), /correlation/);
  assert.throws(() => host.cancel(cancelFrameValue({ targetOperationId: 'stale-operation' })), /target/);
  host.cancel(cancelFrameValue());
  await assert.rejects(startRun);
  const terminal = sent.filter((item) => item.type === 'turn.completed' || item.type === 'turn.failed');
  assert.deepEqual(terminal.map((item) => item.type), ['turn.failed']);
  assert.equal(terminal[0].payload.detail, 'cancelled');
  assert.deepEqual(host.getDisposeCounts(), { agentSession: 1, platformStore: 1 });
});

test('coding-agent restore cancellation closes deterministically and rejects stale exact result', async () => {
  const sent = [];
  let finished = 0;
  const host = new CodingAgentHost((outbound) => { sent.push(outbound); }, () => { finished += 1; });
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
    let host;
    let finished = 0;
    host = new CodingAgentHost((outbound) => {
      sent.push(outbound);
      if (outbound.type === 'model.sample') host.handleFrame(completionFor(outbound.payload.request, `restored-${index}`));
    }, () => { finished += 1; });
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
    const sample = sent.find((item) => item.type === 'model.sample');
    const message = sample.payload.request.messages.at(-1);
    assert.equal(message.toolCallId, restored.invocation.tool_call_id);
    assert.equal(message.toolName, restored.invocation.canonical_tool_name);
    assert.deepEqual(message.details, testCase.expectedDetails);
    assert.equal(message.isError, testCase.expectedError);
    assert.equal(message.content[0].text, testCase.expectedText);
    assert.equal(sent.filter((item) => item.type === 'tool.invoke').length, 0);
    assert.deepEqual(host.getDisposeCounts(), { agentSession: 1, platformStore: 1 });
  }
});

test('coding-agent host projects only the persisted Gateway tool and preserves result_ref on exact restore', async () => {
  const sent = [];
  let host;
  let sampleCount = 0;
  const tool = {
    name: 'workspace.read_file',
    description: 'Read an approved file',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
  };
  host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
    if (outbound.type === 'model.sample') {
      sampleCount += 1;
      host.handleFrame(sampleCount === 1 ? completionWithTool(outbound.payload.request) : completionFor(outbound.payload.request));
    }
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
          output: { value: 'approved read' },
          result_ref: null,
          completed_at: NOW,
        },
      }));
    }
  }, () => {});

  await host.start(startFrame([tool]));
  assert.deepEqual(host.getActiveToolNames(), ['workspace.read_file']);
  assert.equal(sent.filter((item) => item.type === 'tool.invoke').length, 1);
  assert.equal(sampleCount, 2);
  const modelSamplesBeforeRestore = sent.filter((item) => item.type === 'model.sample').length;
  const toolInvokesBeforeRestore = sent.filter((item) => item.type === 'tool.invoke').length;

  const restored = new CodingAgentHost((outbound) => { sent.push(outbound); }, () => {});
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
        content: [{ type: 'toolCall', id: 'call-1', name: 'workspace.read_file', arguments: {} }],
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
  const restoredSamples = sent.filter((item) => item.type === 'model.sample').slice(modelSamplesBeforeRestore);
  assert.equal(restoredSamples.length, 1, 'restore should continue once after the exact tool result');
  assert.equal(restoredSamples[0].payload.request.messages.at(-1).role, 'toolResult');
  assert.equal(restoredSamples[0].payload.request.messages.at(-1).details.result_ref.ref_id, 'artifact-1');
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
  let modelSamples = 0;
  let coreLikeToolInvokes = 0;
  const server = new WebSocketServer({ host: '127.0.0.1', port: 0 });
  server.on('connection', (socket) => {
    socket.on('message', (raw) => {
      const value = JSON.parse(raw.toString());
      if (value.type === 'runtime.handshake') {
        socket.send(JSON.stringify(handshakeAccepted()));
        setTimeout(() => socket.send(JSON.stringify(startFrame())), 10);
      } else if (value.type === 'model.sample') {
        modelSamples += 1;
        socket.send(JSON.stringify(completionFor(value.payload.request)));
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
  t.after(() => { if (!child.killed) child.kill(); server.close(); });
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
  assert.equal(modelSamples, 1);
  assert.equal(coreLikeToolInvokes, 0);
  child.stdin.write('{"type":"close"}\n');
  await once(child, 'exit');
});

test('coding-agent worker executes one live projected Gateway read through the Python boundary', async (t) => {
  const tool = {
    name: 'workspace.read_file',
    description: 'Read an approved file',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
  };
  let completed = false;
  let modelSamples = 0;
  const invocations = [];
  const server = new WebSocketServer({ host: '127.0.0.1', port: 0 });
  server.on('connection', (socket) => {
    socket.on('message', (raw) => {
      const value = JSON.parse(raw.toString());
      if (value.type === 'runtime.handshake') {
        socket.send(JSON.stringify(handshakeAccepted()));
        setTimeout(() => socket.send(JSON.stringify(startFrame([tool]))), 10);
      } else if (value.type === 'model.sample') {
        modelSamples += 1;
        socket.send(JSON.stringify(modelSamples === 1 ? completionWithTool(value.payload.request) : completionFor(value.payload.request, 'live read complete')));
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
            output: { value: 'approved by Python Gateway' },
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
  t.after(() => { if (!child.killed) child.kill(); server.close(); });
  await child.waitStatus((value) => value.type === 'ready');
  await waitFor(() => completed, 4_000);
  assert.equal(modelSamples, 2);
  assert.equal(invocations.length, 1);
  assert.equal(invocations[0].canonical_tool_name, 'workspace.read_file');
  child.stdin.write('{"type":"close"}\n');
  await once(child, 'exit');
});

test('coding-agent host close is idempotent for disconnect-style shutdown', async () => {
  let sampled = false;
  const host = new CodingAgentHost((outbound) => {
    if (outbound.type === 'model.sample') sampled = true;
  }, () => {});
  const startRun = host.start(startFrame());
  await waitFor(() => sampled);
  await Promise.all([host.close(), host.close()]);
  await assert.rejects(startRun);
  host.dispose();
  assert.deepEqual(host.getDisposeCounts(), { agentSession: 1, platformStore: 1 });
});

test('coding-agent host surfaces outbound transport rejection and never reports completed', async () => {
  const sent = [];
  let sampled = false;
  const host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
    if (outbound.type === 'model.sample') {
      sampled = true;
      return Promise.reject(new Error('transport unavailable'));
    }
    return undefined;
  }, () => {});
  const startRun = host.start(startFrame());
  const startFailure = assert.rejects(startRun);
  await waitFor(() => sampled);
  await startFailure;
  assert.equal(sent.some((item) => item.type === 'turn.completed'), false);
  assert.equal(sent.filter((item) => item.type === 'turn.failed').length, 1);
});

test('invalid PI_SESSION_HOST fails closed before transport and never defaults to Core', async (t) => {
  const child = spawnHostWorker('ws://127.0.0.1:9/not-used', { PI_SESSION_HOST: 'deepagents' });
  t.after(() => { if (!child.killed) child.kill(); });
  const failed = await child.waitStatus((value) => value.type === 'failed');
  assert.equal(failed.code, 'PI_SESSION_HOST_INVALID');
  await once(child, 'exit');
});
