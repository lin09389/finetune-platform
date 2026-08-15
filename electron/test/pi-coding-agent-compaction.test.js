'use strict';

const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { mkdtemp, readFile, rm, writeFile } = require('node:fs/promises');
const test = require('node:test');
const { join } = require('node:path');
const { tmpdir } = require('node:os');

const { CodingAgentHost, PI_RUNTIME_ADAPTER_FACTS_KEY } = require('../pi-runtime/dist/coding-agent-host');
const { createPlatformSessionStore, platformSessionStateDigest } = require('../pi-runtime/dist/platform-session-store');
const { computePlatformManifestDigest } = require('../pi-runtime/dist/platform-resource-loader');
const { decodeFrame, encodeFrame } = require('../pi-runtime/dist/protocol');

const NOW = '2026-08-09T00:00:00.000Z';
const DIGEST = 'a'.repeat(64);
const EMPTY_RESOURCE_MANIFEST_DIGEST = computePlatformManifestDigest({
  schemaVersion: 'platform.resource-manifest.v1',
  resources: [],
  totalByteSize: 0,
});

function state() {
  return {
    contract_kind: 'event',
    schema_version: 'platform.session-state.v1',
    session_id: 'session-1',
    operation_id: 'operation-1',
    turn_id: 'turn-1',
    leaf_id: null,
    entries: [],
    branch: [],
    tree: [],
    model: {
      schemaVersion: 'platform.model.v1',
      provider: 'python-provider',
      modelId: 'persisted-model',
      api: 'openai-completions',
      name: 'Persisted model',
      reasoning: false,
      input: ['text'],
      contextWindow: 4096,
      maxTokens: 512,
    },
    thinking_level: 'off',
    resource_manifest_digest: EMPTY_RESOURCE_MANIFEST_DIGEST,
    tools: [],
    workspace_id: 'workspace-1',
    approval_policy_version: 'approval.v1',
  };
}

function frame(type, sequence, correlationId, payload, operationId = 'operation-1') {
  return decodeFrame(encodeFrame({
    schema_version: 'agent.pi.runtime.v1',
    frame_id: `frame-${sequence}-${type}`,
    correlation_id: correlationId,
    session_id: 'session-1',
    operation_id: operationId,
    sequence,
    type,
    sent_at: NOW,
    payload,
  }));
}

function compactionState() {
  const restored = state();
  const entries = [{
    id: 'restore-user',
    parentId: null,
    type: 'message',
    timestamp: NOW,
    message: { role: 'user', content: 'u'.repeat(12_000) },
  }, {
    id: 'restore-assistant',
    parentId: 'restore-user',
    type: 'message',
    timestamp: NOW,
    message: {
      role: 'assistant',
      content: [{ type: 'text', text: 'a'.repeat(12_000) }],
      api: 'openai-completions',
      provider: 'python-provider',
      model: 'persisted-model',
      usage: { input: 1, output: 1, cacheRead: 0, cacheWrite: 0, totalTokens: 2, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
      stopReason: 'stop',
      timestamp: 2,
    },
  }];
  restored.entries = entries;
  restored.branch = entries;
  restored.leaf_id = 'restore-assistant';
  restored.tree = [{
    entry: { id: 'restore-user', parentId: null, type: 'message' },
    children: [{ entry: { id: 'restore-assistant', parentId: 'restore-user', type: 'message' }, children: [] }],
  }];
  return restored;
}

function startFrame({ operationId = 'operation-1', turnId = 'turn-1', promptText = 'retry' } = {}) {
  return frame('runtime.start_turn', 0, turnId, {
    turn: {
      contract_kind: 'command',
      operation_id: operationId,
      turn_id: turnId,
      session_id: 'session-1',
      prompt_text: promptText,
      idempotency_key: `start-${operationId}`,
      sequence: 0,
      attempt: 1,
      requested_at: NOW,
      model_ref: 'server-authoritative-model',
      tools: [{
        [PI_RUNTIME_ADAPTER_FACTS_KEY]: {
          schemaVersion: 'platform.agent-session-facts.v1',
          host: 'coding-agent',
          model: state().model,
          workspace: { workspaceId: 'workspace-1' },
          approval: { policyVersion: 'approval.v1' },
          resources: { schemaVersion: 'platform.resource-manifest.v1', resources: [] },
        },
      }],
    },
  }, operationId);
}

function modelError(request) {
  return frame('model.error', request.sequence + 1, request.request_id, {
    error: {
      contract_kind: 'result',
      request_id: request.request_id,
      operation_id: request.operation_id,
      session_id: request.session_id,
      code: 'rate_limit',
      message: 'rate limit',
      retryable: true,
      occurred_at: NOW,
    },
  });
}

function resourceFacts(root, content) {
  const bytes = Buffer.from(content, 'utf8');
  const manifest = {
    schemaVersion: 'platform.resource-manifest.v1',
    resources: [{
      kind: 'context',
      canonicalReference: 'AGENTS.md',
      digest: createHash('sha256').update(bytes).digest('hex'),
      byteSize: bytes.byteLength,
      precedence: 0,
      trustOrigin: 'workspace',
    }],
    totalByteSize: bytes.byteLength,
  };
  return {
    manifest: { ...manifest, manifestDigest: computePlatformManifestDigest(manifest) },
    facts: {
      schemaVersion: 'platform.agent-session-facts.v1',
      host: 'coding-agent',
      model: state().model,
      workspace: { workspaceId: 'workspace-1' },
      approval: { policyVersion: 'approval.v1' },
      resources: { ...manifest, manifestDigest: computePlatformManifestDigest(manifest), workspaceRoot: root },
    },
  };
}

function completionHost() {
  const sent = [];
  let host;
  host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
    if (outbound.type !== 'model.sample') return;
    const request = outbound.payload.request;
    host.handleFrame(frame('model.completion', request.sequence + 1, request.request_id, {
      completion: {
        contract_kind: 'result',
        request_id: request.request_id,
        operation_id: request.operation_id,
        session_id: request.session_id,
        stop_reason: 'stop',
        assistant_message: { role: 'assistant', content: [{ type: 'text', text: 'resource restore response' }] },
        usage: { prompt_tokens: 1, completion_tokens: 2, total_tokens: 3, cache_read_tokens: 0, cache_write_tokens: 0, reasoning_tokens: 0 },
        completed_at: NOW,
      },
    }));
  }, () => {});
  return { host, sent };
}

test('platform store rejects oversized persisted content until a backing ResultStore seam exists', async () => {
  const events = [];
  const store = await createPlatformSessionStore({
    cwd: '/virtual/workspace',
    sessionId: 'session-tree',
    operationId: 'operation-tree',
    onJournalEntry: () => {},
    onSnapshotCandidate: () => {},
    onSessionState: (event) => events.push(event),
    resourceManifestDigest: DIGEST,
    model: {
      provider: 'python-provider',
      modelId: 'persisted-model',
    },
    thinkingLevel: 'medium',
    tools: [],
  });

  const first = store.appendMessage({
    role: 'user',
    content: 'inspect',
    details: {
      authorization: 'Bearer secret-must-not-persist',
      path: 'C:\\Users\\JHJ\\private.txt',
    },
  });
  assert.throws(
    () => store.appendMessage({ role: 'assistant', content: 'x'.repeat(70_000) }),
    /oversized.*backing store/i,
  );
  store.branch(first);
  store.appendMessage({ role: 'user', content: 'branch' });

  const latest = events.at(-1);
  assert.equal(latest.phase, 'journal');
  assert.equal(latest.state.schema_version, 'platform.session-state.v1');
  assert.equal(latest.state.branch.at(-1).message.content, 'branch');
  const serialized = JSON.stringify(latest.state);
  assert.equal(serialized.includes('secret-must-not-persist'), false);
  assert.equal(serialized.includes('C:\\Users\\JHJ\\private.txt'), false);
  assert.equal(serialized.includes('x'.repeat(70_000)), false);
  assert.equal(serialized.includes('result_ref'), false);
  assert.equal(store.sessionManager.getSessionFile(), undefined);
  assert.equal(store.sessionManager.isPersisted(), false);
  store.dispose();
});

test('real Coding Agent Host restores an in-memory tree and emits native compaction state', async () => {
  const sent = [];
  let host;
  host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
    if (outbound.type !== 'model.sample') return;
    const request = outbound.payload.request;
    host.handleFrame(frame('model.completion', request.sequence + 1, request.request_id, {
      completion: {
        contract_kind: 'result',
        request_id: request.request_id,
        operation_id: request.operation_id,
        session_id: request.session_id,
        stop_reason: 'stop',
        assistant_message: { role: 'assistant', content: [{ type: 'text', text: 'compact summary' }] },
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
    }));
  }, () => {});

  const restored = state();
  restored.session_id = 'session-1';
  restored.operation_id = 'operation-1';
  restored.turn_id = 'turn-1';
  const assistant = {
    id: 'assistant-entry',
    parentId: 'thinking-entry',
    type: 'message',
    timestamp: NOW,
    message: {
      role: 'assistant',
      content: [{ type: 'text', text: 'a'.repeat(12_000) }],
      api: 'openai-completions',
      provider: 'python-provider',
      model: 'persisted-model',
      usage: { input: 1, output: 1, cacheRead: 0, cacheWrite: 0, totalTokens: 2, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
      stopReason: 'stop',
      timestamp: 2,
    },
  };
  restored.entries = [{
    id: 'root-entry',
    parentId: null,
    type: 'message',
    timestamp: NOW,
    message: { role: 'user', content: 'u'.repeat(12_000) },
  }, {
    id: 'thinking-entry',
    parentId: 'root-entry',
    type: 'thinking_level_change',
    timestamp: NOW,
    level: 'off',
  }, assistant];
  restored.leaf_id = 'assistant-entry';
  restored.branch = restored.entries;
  restored.tree = [{
    entry: { id: 'root-entry', parentId: null, type: 'message' },
    children: [{
      entry: { id: 'thinking-entry', parentId: 'root-entry', type: 'thinking_level_change' },
      children: [{ entry: { id: 'assistant-entry', parentId: 'thinking-entry', type: 'message' }, children: [] }],
    }],
  }];

  await host.restore(frame('runtime.restore', 0, 'turn-1', {
    restore_sequence: 0,
    snapshot_ref: null,
    pending_invocation_id: null,
    restore_state: null,
    session_state: restored,
    source_operation_id: 'operation-1',
  }, 'restore-operation'));
  assert.equal(host.getSessionManager().getSessionFile(), undefined);
  assert.equal(host.getSessionManager().getEntries().length, 3);

  await host.compact('summarize the restored branch');
  assert.ok(sent.some((item) => item.type === 'runtime.session_state'
    && item.payload.session_state.phase === 'before_compaction'));
  assert.ok(sent.some((item) => item.type === 'runtime.session_state'
    && item.payload.session_state.native_event === 'compaction_end'));
  assert.ok(host.getSessionManager().getEntries().some((entry) => entry.type === 'compaction'));
  await host.close();
});

test('real Coding Agent Host restores a rebuilt nonempty manifest through private runtime.restore facts', async () => {
  const root = await mkdtemp(join(tmpdir(), 'pi-host-restore-resources-'));
  const content = '# trusted restart context\n';
  try {
    await writeFile(join(root, 'AGENTS.md'), content, 'utf8');
    const { manifest, facts } = resourceFacts(root, content);
    const restored = state();
    restored.resource_manifest_digest = manifest.manifestDigest;
    const { host, sent } = completionHost();
    await host.restore(frame('runtime.restore', 0, 'turn-1', {
      restore_sequence: 0,
      snapshot_ref: null,
      pending_invocation_id: null,
      restore_state: null,
      session_state: restored,
      source_operation_id: 'operation-1',
      adapter_facts: facts,
      }, 'restore-operation'));
    await host.enqueue(frame('runtime.enqueue_followup', 1, 'queue-restore', {
      followup: {
        contract_kind: 'command',
        command_id: 'command-restore',
        operation_id: 'queue-operation-restore',
        session_id: 'session-1',
        text: 'continue with the trusted context',
        idempotency_key: 'queue-key-restore',
        sequence: 0,
        queued_at: NOW,
        queue_entry_id: 'queue-restore',
        turn_id: 'turn-1',
      },
    }, 'queue-operation-restore'));
    const request = sent.find((item) => item.type === 'model.sample').payload.request;
    assert.match(JSON.stringify(request.messages), /trusted restart context/);
    assert.equal(JSON.stringify(request.messages).includes(root), false);
    await host.close();

    await writeFile(join(root, 'AGENTS.md'), '# drifted restart context\n', 'utf8');
    const failed = completionHost();
    const drifted = state();
    drifted.resource_manifest_digest = manifest.manifestDigest;
    await assert.rejects(
      failed.host.restore(frame('runtime.restore', 0, 'turn-1', {
        restore_sequence: 0,
        snapshot_ref: null,
        pending_invocation_id: null,
        restore_state: null,
        session_state: drifted,
        source_operation_id: 'operation-1',
        adapter_facts: facts,
      }, 'restore-operation')),
      /coding-agent restore failed/,
    );
    assert.equal(failed.sent.some((item) => item.type === 'model.sample'), false);
    await failed.host.close();
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('Python and TypeScript canonical session-state digest agrees for Unicode state', () => {
  const unicode = state();
  unicode.entries = [{
    id: 'unicode-entry',
    parentId: null,
    type: 'message',
    timestamp: NOW,
    message: { role: 'user', content: '检查状态 · 你好 · 😀' },
  }];
  unicode.branch = unicode.entries;
  unicode.tree = [{ entry: { id: 'unicode-entry', parentId: null, type: 'message' }, children: [] }];
  assert.equal(platformSessionStateDigest(unicode), 'e788f488dfd7f6c7638f63f30ed73eb16474c75eece784e4a9629270ef6426f7');
});

test('real Coding Agent Host bounds native retry and persists exhaustion', async () => {
  const sent = [];
  let samples = 0;
  let host;
  host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
    if (outbound.type === 'model.sample') {
      samples += 1;
      host.handleFrame(modelError(outbound.payload.request));
    }
  }, () => {});

  await assert.rejects(host.start(startFrame()), /coding-agent host failed/);
  assert.equal(samples, 3);
  const stateEvents = sent
    .filter((item) => item.type === 'runtime.session_state')
    .map((item) => item.payload.session_state);
  assert.equal(stateEvents.filter((event) => event.phase === 'retrying').length, 2);
  assert.equal(stateEvents.at(-1).phase, 'retry_exhausted');
  await host.close();
});

test('cancel during native compaction persists an aborted boundary and fails closed', async () => {
  const sent = [];
  let host;
  let modelRequested = false;
  host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
    if (outbound.type === 'model.sample') modelRequested = true;
  }, () => {});

  const restored = compactionState();
  await host.restore(frame('runtime.restore', 0, 'turn-1', {
    restore_sequence: 0,
    snapshot_ref: null,
    pending_invocation_id: null,
    restore_state: null,
    session_state: restored,
  }));
  const compactRun = host.compact('cancel compaction');
  for (let index = 0; index < 100 && !modelRequested; index += 1) {
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  assert.equal(modelRequested, true);
  host.cancel(frame('runtime.cancel', 0, 'turn-1', {
    cancel: {
      contract_kind: 'command',
      operation_id: 'cancel-operation',
      session_id: 'session-1',
      target_operation_id: 'operation-1',
      reason: 'user',
      idempotency_key: 'cancel-compaction-1',
      requested_at: NOW,
    },
  }, 'cancel-operation'));
  await assert.rejects(compactRun, /compaction was cancelled/);
  await new Promise((resolve) => setTimeout(resolve, 25));
  const stateEvents = sent
    .filter((item) => item.type === 'runtime.session_state')
    .map((item) => item.payload.session_state);
  assert.ok(stateEvents.some((event) => event.phase === 'before_compaction'));
  assert.ok(stateEvents.some((event) => event.phase === 'compaction_aborted'));
  assert.equal(host.getSessionManager().getEntries().some((entry) => entry.type === 'compaction'), false);
  await host.close();
});

test('coding-agent host serves durable compaction after the turn settles', async () => {
  // The Python driver issues runtime.compact only after a turn commits its
  // terminal frame (see provider.compact_session). finishTurnOnce drops the
  // turn runner, so session maintenance must rebuild one from the settled
  // turn or the compaction model request fails closed.
  const sent = [];
  let host;
  host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
    if (outbound.type !== 'model.sample') return;
    const request = outbound.payload.request;
    host.handleFrame(frame('model.completion', request.sequence + 1, request.request_id, {
      completion: {
        contract_kind: 'result',
        request_id: request.request_id,
        operation_id: request.operation_id,
        session_id: request.session_id,
        stop_reason: 'stop',
        assistant_message: { role: 'assistant', content: [{ type: 'text', text: 'settled compaction summary' }] },
        usage: { prompt_tokens: 1, completion_tokens: 2, total_tokens: 3, cache_read_tokens: 0, cache_write_tokens: 0, reasoning_tokens: 0 },
        completed_at: NOW,
      },
    }, request.operation_id));
  }, () => {});

  // Two durable turns on one AgentSession. Turn 2's prompt alone exceeds the
  // host-pinned compaction budget (keepRecentTokens 2048, ~8192 chars), so the
  // SDK cut point lands on turn 2's user entry and turn 1 becomes summarizable
  // history without splitting a turn.
  await host.start(startFrame({ promptText: `durable context\n${'context '.repeat(2_000)}` }));
  assert.ok(sent.some((item) => item.type === 'turn.completed'));
  await host.start(startFrame({
    operationId: 'operation-2',
    turnId: 'turn-2',
    promptText: `follow-up durable context\n${'context '.repeat(1_100)}`,
  }));
  assert.ok(sent.some((item) => item.type === 'turn.completed' && item.operation_id === 'operation-2'));

  try {
    await host.applySessionMaintenance(frame('runtime.compact', 1, 'compact-command-1', {
    compact: {
      contract_kind: 'command',
      session_id: 'session-1',
      operation_id: 'compact-operation-1',
      command_id: 'compact-command-1',
      idempotency_key: 'compact-key-1',
      custom_instructions: 'summarize the settled branch',
      requested_at: NOW,
    },
  }, 'compact-operation-1'));
  } catch (error) {
    process.stderr.write(`MAINTENANCE-ERROR ${error && error.stack}\n`);
    process.stderr.write(`MAINTENANCE-FRAMES ${JSON.stringify(sent.map((item) => item.type))}\n`);
    throw error;
  }

  const compactSamples = sent.filter((item) => item.type === 'model.sample'
    && item.payload.request.operation_id === 'compact-operation-1');
  assert.equal(compactSamples.length, 1);
  const stateEvents = sent
    .filter((item) => item.type === 'runtime.session_state')
    .map((item) => item.payload.session_state);
  assert.ok(stateEvents.some((event) => event.phase === 'before_compaction'));
  assert.ok(host.getSessionManager().getEntries().some((entry) => entry.type === 'compaction'));
  await host.close();
});

test('sequential session maintenance tags each command with its own operation id', async () => {
  // A second maintenance command on one settled host, with no intervening
  // turn, must not inherit the first command's operation identity: the runner
  // tags model.sample requests with the operation id captured at
  // construction, so the adapters are rebuilt per command or the journal
  // would misattribute the second command's model traffic.
  const sent = [];
  let host;
  host = new CodingAgentHost((outbound) => {
    sent.push(outbound);
    if (outbound.type !== 'model.sample') return;
    const request = outbound.payload.request;
    host.handleFrame(frame('model.completion', request.sequence + 1, request.request_id, {
      completion: {
        contract_kind: 'result',
        request_id: request.request_id,
        operation_id: request.operation_id,
        session_id: request.session_id,
        stop_reason: 'stop',
        assistant_message: { role: 'assistant', content: [{ type: 'text', text: 'sequential maintenance summary' }] },
        usage: { prompt_tokens: 1, completion_tokens: 2, total_tokens: 3, cache_read_tokens: 0, cache_write_tokens: 0, reasoning_tokens: 0 },
        completed_at: NOW,
      },
    }, request.operation_id));
  }, () => {});

  await host.start(startFrame({ promptText: `durable context\n${'context '.repeat(2_000)}` }));
  await host.start(startFrame({
    operationId: 'operation-2',
    turnId: 'turn-2',
    promptText: `follow-up durable context\n${'context '.repeat(1_100)}`,
  }));
  await host.applySessionMaintenance(frame('runtime.compact', 1, 'compact-command-1', {
    compact: {
      contract_kind: 'command',
      session_id: 'session-1',
      operation_id: 'compact-operation-1',
      command_id: 'compact-command-1',
      idempotency_key: 'compact-key-1',
      custom_instructions: 'summarize the settled branch',
      requested_at: NOW,
    },
  }, 'compact-operation-1'));

  // The summarized navigation still drives the model broker, and it arrives
  // while the runner rebuilt by the compaction is still in place.
  const firstEntryId = host.getSessionManager().getEntries()[0].id;
  await host.applySessionMaintenance(frame('runtime.navigate_tree', 2, 'navigate-command-1', {
    navigate: {
      contract_kind: 'command',
      session_id: 'session-1',
      operation_id: 'navigate-operation-1',
      command_id: 'navigate-command-1',
      idempotency_key: 'navigate-key-1',
      target_id: firstEntryId,
      summarize: true,
      requested_at: NOW,
    },
  }, 'navigate-operation-1'));

  const operationIds = sent
    .filter((item) => item.type === 'model.sample'
      && ['compact-operation-1', 'navigate-operation-1'].includes(item.payload.request.operation_id))
    .map((item) => item.payload.request.operation_id);
  assert.deepEqual(operationIds, ['compact-operation-1', 'navigate-operation-1']);
  const stateEvents = sent
    .filter((item) => item.type === 'runtime.session_state')
    .map((item) => item.payload.session_state);
  assert.ok(stateEvents.some((event) => event.phase === 'tree_changed'));
  await host.close();
});
