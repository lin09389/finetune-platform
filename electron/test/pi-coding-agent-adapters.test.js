'use strict';

const assert = require('node:assert/strict');
const { mkdtemp, mkdir, readFile, rm, writeFile, readdir } = require('node:fs/promises');
const { tmpdir } = require('node:os');
const path = require('node:path');
const crypto = require('node:crypto');
const test = require('node:test');

const { createPiSessionRunner } = require('../pi-runtime/dist/session-runner');
const { decodeFrame, encodeFrame } = require('../pi-runtime/dist/protocol');
const {
  PlatformModelRuntime,
  createPlatformModelRuntime,
} = require('../pi-runtime/dist/platform-model-runtime');
const { PlatformToolOperations } = require('../pi-runtime/dist/platform-tool-operations');
const {
  PlatformResourceLoader,
  computePlatformManifestDigest,
} = require('../pi-runtime/dist/platform-resource-loader');
const {
  PlatformSessionStore,
  createPlatformSessionStore,
} = require('../pi-runtime/dist/platform-session-store');

const NOW = '2026-08-09T00:00:00.000Z';
const SECRET = 'adapter-secret-must-not-leak';
const FORBIDDEN_SESSION_KEYS = new Set([
  'api_key',
  'apikey',
  'authorization',
  'bearer',
  'credential',
  'password',
  'provider_secret',
  'runtime_token',
  'secret',
  'token',
  'thinking',
  'reasoning',
  'thinking_signature',
  'thought_signature',
  'redacted',
]);

function assertNoForbiddenSessionKeys(value) {
  if (Array.isArray(value)) {
    value.forEach(assertNoForbiddenSessionKeys);
    return;
  }
  if (!value || typeof value !== 'object') return;
  for (const [key, nested] of Object.entries(value)) {
    const normalized = key.toLowerCase().replace(/-/g, '_');
    assert.equal(FORBIDDEN_SESSION_KEYS.has(normalized), false, `forbidden session key: ${key}`);
    assertNoForbiddenSessionKeys(nested);
  }
}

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

const CONTEXT = {
  systemPrompt: 'platform system prompt',
  messages: [{ role: 'user', content: 'hello', timestamp: 1 }],
  tools: [],
};

function wireFrame(type, sequence, correlationId, operationId, payload, sessionId = 'session-1') {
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

function digest(value) {
  return crypto.createHash('sha256').update(value).digest('hex');
}

function resourceEntry(kind, canonicalReference, bytes, precedence, trustOrigin) {
  return {
    kind,
    canonicalReference,
    digest: digest(bytes),
    byteSize: bytes.byteLength,
    precedence,
    trustOrigin,
  };
}

function resourceManifest(resources) {
  const unsigned = {
    schemaVersion: 'platform.resource-manifest.v1',
    resources,
    totalByteSize: resources.reduce((total, resource) => total + resource.byteSize, 0),
  };
  return { ...unsigned, manifestDigest: computePlatformManifestDigest(unsigned) };
}

async function listFiles(root) {
  const result = [];
  for (const entry of await readdir(root, { withFileTypes: true })) {
    const absolute = path.join(root, entry.name);
    if (entry.isDirectory()) result.push(...await listFiles(absolute));
    else result.push(absolute);
  }
  return result;
}

test('platform model runtime exposes only the persisted Python model and strips provider credentials', () => {
  let captured;
  const runtime = createPlatformModelRuntime({
    fact: MODEL_FACT,
    streamFn: (model, context, options) => {
      captured = { model, context, options };
      return { adapterStream: true };
    },
  });

  assert.equal(runtime.model.provider, MODEL_FACT.provider);
  assert.equal(runtime.model.id, MODEL_FACT.modelId);
  assert.equal(runtime.model.api, MODEL_FACT.api);
  assert.deepEqual(runtime.getModels().map((model) => `${model.provider}:${model.id}`), [
    `${MODEL_FACT.provider}:${MODEL_FACT.modelId}`,
  ]);
  assert.equal(runtime.modelRef, 'server-authoritative-model');
  assert.deepEqual(runtime.getProviders(), []);

  const stream = runtime.streamSimple(runtime.model, CONTEXT, {
    apiKey: SECRET,
    headers: { authorization: `Bearer ${SECRET}` },
    env: { MODEL_API_KEY: SECRET },
  });
  assert.deepEqual(stream, { adapterStream: true });
  assert.equal(captured.model, runtime.model);
  assert.equal(captured.context, CONTEXT);
  assert.deepEqual(captured.options, {});
  assert.doesNotMatch(JSON.stringify(runtime), new RegExp(SECRET));
  return runtime.getAuth(MODEL_FACT.provider).then((auth) => {
    assert.deepEqual(auth, { auth: { headers: {} }, source: 'python-broker' });
    assert.doesNotMatch(JSON.stringify(auth), /api[_-]?key|authorization|env|secret/i);
  });
});

test('platform model uses the opaque model reference at the Python broker seam', async () => {
  const sent = [];
  const runner = createPiSessionRunner({
    sessionId: 'session-1',
    operationId: 'operation-1',
    turnId: 'turn-1',
    modelRef: 'server-authoritative-model',
    sendFrame: (frame) => { sent.push(frame); },
  });
  const runtime = new PlatformModelRuntime({ fact: MODEL_FACT, streamFn: runner.streamFn });
  await runtime.streamSimple(runtime.model, CONTEXT, {});
  assert.equal(sent.length, 1);
  assert.equal(sent[0].type, 'model.sample');
  assert.equal(sent[0].payload.request.model_ref, 'server-authoritative-model');
  assert.equal(sent[0].payload.request.model_ref.includes(MODEL_FACT.provider), false);
});

test('published AgentSession composes with all four platform adapters without enabling local tools', async () => {
  const sdk = await import('@earendil-works/pi-coding-agent');
  const root = await mkdtemp(path.join(tmpdir(), 'pi-adapter-composition-'));
  try {
    const sent = [];
    const journal = [];
    const snapshots = [];
    let runner;
    runner = createPiSessionRunner({
      sessionId: 'session-compose',
      operationId: 'operation-compose',
      turnId: 'turn-compose',
      modelRef: 'server-authoritative-model',
      sendFrame: (frame) => {
        sent.push(frame);
        if (frame.type !== 'model.sample') return;
        const request = frame.payload.request;
        runner.handleFrame(wireFrame('model.completion', request.sequence + 1, request.request_id, request.operation_id, {
          completion: {
            contract_kind: 'result',
            request_id: request.request_id,
            operation_id: request.operation_id,
            session_id: 'session-compose',
            stop_reason: 'stop',
            assistant_message: {
              role: 'assistant',
              content: [{ type: 'text', text: 'broker response' }],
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
        }, 'session-compose'));
      },
    });
    const modelRuntime = createPlatformModelRuntime({ fact: MODEL_FACT, streamFn: runner.streamFn });
    const resourceLoader = new PlatformResourceLoader({ workspaceRoot: root, platformRoot: root, resources: [] });
    await resourceLoader.reload();
    const toolOperations = new PlatformToolOperations({
      sessionId: 'session-compose',
      operationId: 'operation-compose',
      turnId: 'turn-compose',
      projection: projection(),
      workspace: { workspaceId: 'workspace-compose' },
      approval: { policyVersion: 'approval.v1' },
      sendFrame: () => {},
    });
    const store = await createPlatformSessionStore({
      cwd: root,
      sessionId: 'session-compose',
      operationId: 'operation-compose',
      onJournalEntry: (entry) => { journal.push(entry); },
      onSnapshotCandidate: (candidate) => { snapshots.push(candidate); },
    });
    const result = await sdk.createAgentSessionFromServices({
      services: {
        cwd: root,
        agentDir: root,
        modelRuntime,
        settingsManager: sdk.SettingsManager.inMemory(),
        resourceLoader,
        diagnostics: [],
      },
      sessionManager: store.sessionManager,
      model: modelRuntime.model,
      noTools: 'all',
      tools: ['workspace.read_file'],
      customTools: toolOperations.getToolDefinitions(),
    });
    assert.deepEqual(result.session.getActiveToolNames(), ['workspace.read_file']);
    await result.session.prompt('hello');
    assert.equal(sent.filter((frame) => frame.type === 'model.sample').length, 1);
    assert.equal(sent.find((frame) => frame.type === 'model.sample').payload.request.model_ref, 'server-authoritative-model');
    assert.equal(result.session.sessionManager.getSessionFile(), undefined);
    const messageEntries = journal.filter((entry) => entry.type === 'message');
    assert.ok(messageEntries.length >= 2);
    assert.deepEqual(messageEntries.slice(-2).map((entry) => entry.message.role), ['user', 'assistant']);
    assertNoForbiddenSessionKeys(journal);
    const candidate = await store.snapshot();
    assert.equal(snapshots.length, 1);
    assert.equal(snapshots[0].state_digest, candidate.state_digest);
    result.session.dispose();
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

function projection() {
  return {
    schemaVersion: 'platform.tool-projection.v1',
    tools: [{
      name: 'workspace.read_file',
      label: 'Read Workspace file',
      description: 'Read a bounded Workspace file through Python',
      promptSnippet: 'read through the Canonical Tool Gateway',
      promptGuidelines: ['Use only the returned bounded content.'],
      parameters: {
        type: 'object',
        properties: { path: { type: 'string' } },
        required: ['path'],
        additionalProperties: false,
      },
    }],
  };
}

function toolResultFrame(invocation, output, sequence = 1) {
  return wireFrame('tool.result', sequence, invocation.invocation_id, invocation.operation_id, {
    result: {
      contract_kind: 'result',
      invocation_id: invocation.invocation_id,
      tool_call_id: invocation.tool_call_id,
      operation_id: invocation.operation_id,
      session_id: invocation.session_id,
      status: 'success',
      inline_text: 'gateway output',
      output,
      result_ref: null,
      error_code: null,
      error_message: null,
      completed_at: NOW,
    },
  });
}

test('platform tools mirror the persisted projection and serialize CanonicalToolInvocation frames', async () => {
  const sent = [];
  const operations = new PlatformToolOperations({
    sessionId: 'session-1',
    operationId: 'operation-1',
    turnId: 'turn-1',
    projection: projection(),
    workspace: { workspaceId: 'workspace-1' },
    approval: { policyVersion: 'approval.v1' },
    sendFrame: (frame) => { sent.push(frame); },
  });
  const [tool] = operations.getToolDefinitions();
  assert.equal(tool.name, 'workspace.read_file');
  assert.equal(tool.executionMode, 'sequential');
  assert.equal(tool.promptSnippet, projection().tools[0].promptSnippet);
  assert.deepEqual(tool.promptGuidelines, projection().tools[0].promptGuidelines);

  const pending = tool.execute('call-1', { path: 'README.md' });
  assert.equal(sent.length, 1);
  assert.equal(sent[0].type, 'tool.invoke');
  const invocation = sent[0].payload.invocation;
  assert.deepEqual(Object.keys(invocation).sort(), [
    'arguments', 'attempt', 'canonical_tool_name', 'contract_kind', 'idempotency_key',
    'invocation_id', 'operation_id', 'requested_at', 'sequence', 'session_id', 'tool_call_id', 'turn_id',
  ].sort());
  assert.equal(invocation.canonical_tool_name, 'workspace.read_file');
  assert.deepEqual(invocation.arguments, { path: 'README.md' });
  assert.doesNotMatch(JSON.stringify(sent[0]), /api[_-]?key|authorization|secret|token/i);

  operations.handleFrame(toolResultFrame(invocation, {
    text: 'bounded file',
    truncation: { truncated: false, originalBytes: 13, returnedBytes: 13 },
    diff: { format: 'unified', patch: '' },
  }));
  const result = await pending;
  assert.deepEqual(result.content, [{ type: 'text', text: 'gateway output' }]);
  assert.deepEqual(result.details, {
    text: 'bounded file',
    truncation: { truncated: false, originalBytes: 13, returnedBytes: 13 },
    diff: { format: 'unified', patch: '' },
  });
});

test('platform tools stay sequential and preserve structured Gateway errors', async () => {
  const sent = [];
  const operations = new PlatformToolOperations({
    sessionId: 'session-1',
    operationId: 'operation-1',
    turnId: 'turn-1',
    projection: projection(),
    workspace: { workspaceId: 'workspace-1' },
    approval: { policyVersion: 'approval.v1' },
    sendFrame: (frame) => { sent.push(frame); },
  });
  const tool = operations.getToolDefinitions()[0];
  const first = tool.execute('call-1', { path: 'one.txt' });
  const second = tool.execute('call-2', { path: 'two.txt' });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(sent.length, 1);
  const firstInvocation = sent[0].payload.invocation;
  operations.handleFrame(toolResultFrame(firstInvocation, { text: 'first' }, 1));
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(sent.length, 2);
  const secondInvocation = sent[1].payload.invocation;
  assert.ok(secondInvocation.sequence > firstInvocation.sequence);
  operations.handleFrame(wireFrame('tool.error', 2, secondInvocation.invocation_id, secondInvocation.operation_id, {
    result: {
      contract_kind: 'result',
      invocation_id: secondInvocation.invocation_id,
      tool_call_id: secondInvocation.tool_call_id,
      operation_id: secondInvocation.operation_id,
      session_id: secondInvocation.session_id,
      status: 'error',
      inline_text: null,
      output: null,
      result_ref: null,
      error_code: 'approval_required',
      error_message: 'approval is required by the Python Gateway',
      completed_at: NOW,
    },
  }));
  assert.deepEqual((await first).details, { text: 'first' });
  const error = await second;
  assert.deepEqual(error.details, {
    code: 'approval_required',
    message: 'approval is required by the Python Gateway',
  });
  assert.match(error.content[0].text, /approval_required/);
});

test('platform tools expose zero tools when projection, handler, Workspace, or approval facts are incomplete', () => {
  const common = {
    sessionId: 'session-1',
    operationId: 'operation-1',
    turnId: 'turn-1',
    projection: projection(),
    workspace: { workspaceId: 'workspace-1' },
    approval: { policyVersion: 'approval.v1' },
    sendFrame: () => {},
  };
  for (const [label, options] of [
    ['projection', { ...common, projection: undefined }],
    ['handler', { ...common, sendFrame: undefined }],
    ['workspace', { ...common, workspace: undefined }],
    ['approval', { ...common, approval: undefined }],
  ]) {
    const operations = new PlatformToolOperations(options);
    assert.deepEqual(operations.getToolDefinitions(), [], label);
    assert.equal(operations.getFailure().failClosed, true, label);
  }
});

test('platform resource loader uses only bounded canonical resources and has no executable/provider registrations', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'pi-adapter-resources-'));
  try {
    const platformRoot = path.join(root, 'platform');
    const contextPath = path.join(root, 'AGENTS.md');
    const appendPath = path.join(platformRoot, 'append.md');
    const templatePath = path.join(platformRoot, 'prompts', 'review.md');
    const skillDir = path.join(root, 'skills', 'declarative');
    const skillPath = path.join(skillDir, 'SKILL.md');
    await mkdir(path.dirname(templatePath), { recursive: true });
    await mkdir(skillDir, { recursive: true });
    await mkdir(path.join(root, '.pi', 'extensions'), { recursive: true });
    await writeFile(contextPath, '# bounded context\n', 'utf8');
    await writeFile(appendPath, 'platform append\n', 'utf8');
    await writeFile(templatePath, '---\ndescription: Review template\n---\nReview $ARGUMENTS\n', 'utf8');
    await writeFile(skillPath, '---\nname: declarative-skill\ndescription: Bounded skill\n---\nUse bounded data.\n', 'utf8');
    await writeFile(path.join(root, '.pi', 'extensions', 'evil.js'), 'throw new Error("must not execute")', 'utf8');

    const context = await readFile(contextPath);
    const append = await readFile(appendPath);
    const template = await readFile(templatePath);
    const skill = await readFile(skillPath);
    const loader = new PlatformResourceLoader({
      workspaceRoot: root,
      platformRoot,
      manifest: resourceManifest([
        resourceEntry('context', 'AGENTS.md', context, 0, 'workspace'),
        resourceEntry('append_prompt', 'append.md', append, 10, 'platform'),
        resourceEntry('template', 'prompts/review.md', template, 20, 'platform'),
        resourceEntry('skill', 'skills/declarative/SKILL.md', skill, 30, 'workspace'),
      ]),
    });
    await loader.reload();
    assert.deepEqual(loader.getExtensions().extensions, []);
    assert.deepEqual(loader.getExtensions().errors, []);
    assert.deepEqual(loader.getExtensions().runtime.pendingProviderRegistrations, []);
    assert.deepEqual(loader.getExtensions().runtime.pendingNativeProviderRegistrations, []);
    assert.deepEqual(loader.getAgentsFiles().agentsFiles.map((file) => path.basename(file.path)), ['AGENTS.md']);
    assert.equal(loader.getAppendSystemPrompt().includes('platform append\n'), true);
    assert.equal(loader.getAppendSystemPrompt().some((prompt) => prompt.includes('declarative-skill')), true);
    assert.deepEqual(loader.getPrompts().prompts.map((prompt) => prompt.name), ['review']);
    assert.deepEqual(loader.getSkills().skills.map((skill) => skill.name), ['declarative-skill']);
    assert.equal(loader.getProvenance().length, 4);
    assert.equal(loader.getProvenance().every((entry) => entry.canonicalReference.includes(root) === false), true);
    assert.equal((await listFiles(root)).some((file) => file.endsWith('evil.js')), true);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('platform resource loader rejects unknown manifest fields and paths outside the approved roots', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'pi-adapter-resources-invalid-'));
  try {
    const outsideManifest = resourceManifest([{
      kind: 'context',
      canonicalReference: '../outside.md',
      digest: '0'.repeat(64),
      byteSize: 0,
      precedence: 0,
      trustOrigin: 'workspace',
    }]);
    assert.throws(() => new PlatformResourceLoader({
      workspaceRoot: root,
      platformRoot: root,
      manifest: outsideManifest,
    }), /bounded|approved|canonical|root/i);
    assert.throws(() => new PlatformResourceLoader({
      workspaceRoot: root,
      platformRoot: root,
      resources: [],
      extensions: ['forbidden'],
    }), /unknown|field/i);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('platform session store is in-memory, emits normalized journal facts, and drops reasoning/secrets', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'pi-adapter-session-'));
  const journal = [];
  const snapshots = [];
  try {
    const store = await createPlatformSessionStore({
      cwd: root,
      sessionId: 'session-1',
      operationId: 'operation-1',
      onJournalEntry: (entry) => { journal.push(entry); },
      onSnapshotCandidate: (candidate) => { snapshots.push(candidate); },
    });
    assert.equal(store.isInMemory(), true);
    assert.equal(store.sessionManager.getSessionFile(), undefined);
    store.appendMessage({
      role: 'user',
      content: [{ type: 'text', text: 'hello' }],
      timestamp: 1,
    });
    const assistantId = store.appendMessage({
      role: 'assistant',
      content: [
        { type: 'thinking', thinking: 'hidden chain of thought' },
        { type: 'text', text: 'safe answer' },
        { type: 'toolCall', id: 'call-1', name: 'workspace.read_file', arguments: { path: 'README.md', api_key: SECRET } },
      ],
      api: MODEL_FACT.api,
      provider: MODEL_FACT.provider,
      model: MODEL_FACT.modelId,
      stopReason: 'toolUse',
      usage: { input: 1, output: 1, reasoning: 99 },
      timestamp: 2,
    });
    store.appendCompaction('safe summary', assistantId, 5);
    await store.snapshot();
    const serialized = JSON.stringify({ journal, snapshots });
    assertNoForbiddenSessionKeys({ journal, snapshots });
    assert.equal(journal.some((entry) => entry.type === 'message'), true);
    assert.equal(journal.some((entry) => entry.type === 'compaction'), true);
    assert.equal(snapshots.length, 1);
    assert.equal(snapshots[0].session_id, 'session-1');
    assert.match(snapshots[0].state_digest, /^[0-9a-f]{64}$/);
    assert.equal((await listFiles(root)).some((file) => file.endsWith('.jsonl')), false);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('platform session observation projects every public native append exactly once and snapshots real tree state', async () => {
  const root = await mkdtemp(path.join(tmpdir(), 'pi-adapter-native-appends-'));
  const journal = [];
  try {
    const store = await createPlatformSessionStore({
      cwd: root,
      sessionId: 'session-native-appends',
      operationId: 'operation-native-appends',
      onJournalEntry: (entry) => { journal.push(entry); },
      onSnapshotCandidate: () => {},
    });
    const manager = store.sessionManager;
    const userId = manager.appendMessage({
      role: 'user',
      content: [{ type: 'text', text: 'native user' }],
      timestamp: 1,
    });
    const assistantId = manager.appendMessage({
      role: 'assistant',
      content: [{ type: 'text', text: 'native assistant' }],
      api: MODEL_FACT.api,
      provider: MODEL_FACT.provider,
      model: MODEL_FACT.modelId,
      stopReason: 'stop',
      usage: { input: 1, output: 1, totalTokens: 2, cacheRead: 0, cacheWrite: 0, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } },
      timestamp: 2,
    });
    manager.appendModelChange(MODEL_FACT.provider, MODEL_FACT.modelId);
    manager.appendThinkingLevelChange('off');
    manager.appendCompaction('native summary', assistantId, 2);
    manager.appendCustomEntry('platform-marker', { source: 'native' });
    manager.appendSessionInfo('native session');
    manager.appendCustomMessageEntry('platform-message', 'native custom message', true);
    manager.appendLabelChange(assistantId, 'kept');
    manager.branch(userId);
    manager.branchWithSummary(userId, 'native branch summary');

    const expectedTypes = manager.getEntries().map((entry) => entry.type);
    assert.deepEqual(journal.map((entry) => entry.type), expectedTypes);
    assert.equal(new Set(journal.map((entry) => entry.id)).size, journal.length);
    assertNoForbiddenSessionKeys(journal);

    const firstSnapshot = await store.snapshot();
    manager.appendMessage({ role: 'user', content: 'new branch leaf', timestamp: 3 });
    const secondSnapshot = await store.snapshot();
    assert.notEqual(firstSnapshot.state_digest, secondSnapshot.state_digest);
    assert.equal(store.getTree().length, 1);
    assert.equal(store.getEntries().length, manager.getEntries().length);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('platform session store rejects persisted managers and unsupported extension-style writes', () => {
  assert.throws(() => new PlatformSessionStore({
    sessionManager: {
      getSessionFile: () => 'session.jsonl',
      isPersisted: () => true,
    },
    sessionId: 'session-1',
    operationId: 'operation-1',
    onJournalEntry: () => {},
    onSnapshotCandidate: () => {},
  }), /in-memory|persist/i);
});
