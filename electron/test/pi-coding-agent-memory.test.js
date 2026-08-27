'use strict';
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const test = require('node:test');
const { CodingAgentHost, PI_RUNTIME_ADAPTER_FACTS_KEY } = require('../pi-runtime/dist/coding-agent-host');
const { decodeFrame, encodeFrame } = require('../pi-runtime/dist/protocol');
const { nativeHostHarness } = require('./pi-native-model-helpers');

const MODEL = { schemaVersion: 'platform.model.v1', provider: 'python-provider', modelId: 'persisted-model',
  api: 'openai-completions', name: 'Memory test', reasoning: false, input: ['text'], contextWindow: 32768, maxTokens: 4096 };
function canonical(v) {
  if (Array.isArray(v)) return `[${v.map(canonical).join(',')}]`;
  if (v && typeof v === 'object') return `{${Object.keys(v).sort().map(k => `${JSON.stringify(k)}:${canonical(v[k])}`).join(',')}}`;
  return JSON.stringify(v);
}
function memory(turnId, body = 'MEMORY_SENTINEL: python use pytest') {
  const result = { schemaVersion: 'platform.memory-context.v1', trust: 'untrusted', sessionId: 'session-1',
    turnId, ownerId: 'alice', workspaceId: 'workspace-1', entries: body ? [{ text: body }] : [],
    totalBytes: Buffer.byteLength(body), status: body ? 'ready' : 'empty' };
  return { ...result, digest: createHash('sha256').update(canonical(result)).digest('hex') };
}
function start(turnId, mem = memory(turnId), promptText = 'implement python tests') {
  const facts = { schemaVersion: 'platform.agent-session-facts.v1', host: 'coding-agent', model: MODEL,
    workspace: { workspaceId: 'workspace-1' }, approval: { policyVersion: 'approval.v1' },
    resources: { schemaVersion: 'platform.resource-manifest.v1', resources: [] }, memory: mem };
  return decodeFrame(encodeFrame({ schema_version: 'agent.pi.runtime.v1', frame_id: `f-${turnId}`,
    correlation_id: turnId, session_id: 'session-1', operation_id: `op-${turnId}`, sequence: 0,
    sent_at: '2026-08-27T00:00:00Z', type: 'runtime.start_turn', payload: { turn: {
      contract_kind: 'command', operation_id: `op-${turnId}`, turn_id: turnId, session_id: 'session-1',
      prompt_text: promptText, idempotency_key: `key-${turnId}`, sequence: 0,
      attempt: 1, requested_at: '2026-08-27T00:00:00Z', model_ref: 'server-authoritative-model',
      system_prompt: 'platform policy', tools: [{ [PI_RUNTIME_ADAPTER_FACTS_KEY]: facts }],
    } } }));
}

test('real AgentSession receives memory as user data without persisting or publishing it', async () => {
  const harness = nativeHostHarness(MODEL);
  const sent = [];
  const host = new CodingAgentHost(f => sent.push(f), () => {}, harness.options);
  try {
    await host.start(start('t1'));
    const context = harness.requests[0].context;
    assert.ok(context.messages.some(m => m.role === 'user' && JSON.stringify(m).includes('MEMORY_SENTINEL')));
    assert.ok(!context.systemPrompt.includes('MEMORY_SENTINEL'));
    assert.ok(!JSON.stringify(sent).includes('MEMORY_SENTINEL'));
    assert.ok(!JSON.stringify(host.getSessionManager().getEntries()).includes('MEMORY_SENTINEL'));
    assert.equal(host.settledTurn.facts.memory, undefined);
    await host.start(start('t2', memory('t2', 'FRESH_MEMORY')));
    assert.ok(JSON.stringify(harness.requests.at(-1).context).includes('FRESH_MEMORY'));
    assert.ok(!JSON.stringify(harness.requests.at(-1).context).includes('MEMORY_SENTINEL'));
    await host.start(start('t3', memory('t3', '')));
    assert.ok(!JSON.stringify(harness.requests.at(-1).context).includes('FRESH_MEMORY'));
  } finally { await host.close(); }
});

test('memory digest and scope mismatches fail before any model request', async () => {
  for (const mutate of [m => { m.turnId = 'wrong'; }, m => { m.sessionId = 'other'; },
    m => { m.workspaceId = 'other'; }, m => { m.entries[0].text = 'api_key=secret'; },
    m => { m.entries[0].text = '"api_key": "credential"'; },
    m => { m.entries[0].text = '`password` = credential'; }, null]) {
    const harness = nativeHostHarness(MODEL);
    const host = new CodingAgentHost(() => {}, () => {}, harness.options);
    try {
      const mem = memory('t1');
      if (mutate) {
        mutate(mem);
        mem.totalBytes = Buffer.byteLength(mem.entries[0].text);
        const { digest: _digest, ...unsigned } = mem;
        // Scope and sensitive-content tests must not pass on a stale digest.
        mem.digest = createHash('sha256').update(canonical(unsigned)).digest('hex');
      } else mem.digest = '0'.repeat(64);
      await assert.rejects(host.start(start('t1', mem)), /memory/i);
      assert.equal(harness.requests.length, 0);
    } finally { await host.close(); }
  }
});

test('native retry reuses the same request-only memory image', async () => {
  const harness = nativeHostHarness(MODEL, n => n === 1 ? { error: '429 rate limit exceeded' } : { text: 'retry complete' });
  const sent = [];
  const host = new CodingAgentHost(f => sent.push(f), () => {}, harness.options);
  try {
    await host.start(start('t1'));
    assert.equal(harness.requests.length, 2);
    const extracts = harness.requests.map(r => r.context.messages.filter(m => JSON.stringify(m).includes('MEMORY_SENTINEL')));
    assert.equal(extracts[0].length, 1);
    assert.deepEqual(extracts[0], extracts[1]);
    assert.ok(!JSON.stringify(sent).includes('MEMORY_SENTINEL'));
  } finally { await host.close(); }
});

test('injection preserves system messages and tool pairs and is not duplicated', () => {
  const { withMemoryContext } = require('../pi-runtime/dist/platform-memory-context');
  const context = { systemPrompt: 'policy', messages: [{ role: 'system', content: 'policy' },
    { role: 'user', content: 'task', timestamp: 1 }, { role: 'assistant', content: [] }, { role: 'toolResult', content: [] }] };
  const once = withMemoryContext(context, memory('t1'));
  const twice = withMemoryContext(once, memory('t1'));
  assert.equal(twice.messages.length, 5);
  assert.equal(twice.messages[0].role, 'system');
  assert.deepEqual(twice.messages.slice(2), context.messages.slice(1));
  assert.equal(context.messages.length, 4);
});

test('UTF-8 memory digest agrees with the Python golden', () => {
  const { parseMemoryContext } = require('../pi-runtime/dist/platform-memory-context');
  const value = memory('t1', '记忆: 使用 pytest');
  assert.equal(value.totalBytes, 21);
  assert.equal(value.digest, 'd4dbd4cf50e634a68074914d59e286ac73877e2964f4095c1c6f7f90691e31a0');
  assert.deepEqual(parseMemoryContext(value), value);
});

test('native compaction does not receive or persist raw retrieved memory', async () => {
  const harness = nativeHostHarness(MODEL);
  const sent = [];
  const host = new CodingAgentHost(f => sent.push(f), () => {}, harness.options);
  try {
    await host.start(start('t1'));
    await host.start(start('t2', memory('t2'), 'context '.repeat(2000)));
    await host.start(start('t3'));
    const before = harness.requests.length;
    await host.compact();
    assert.ok(harness.requests.length > before, 'must execute an actual SDK summary request');
    for (const request of harness.requests.slice(before)) {
      assert.ok(!JSON.stringify(request.context).includes('MEMORY_SENTINEL'));
    }
    assert.ok(!JSON.stringify(host.getSessionManager().getEntries()).includes('MEMORY_SENTINEL'));
    assert.ok(!JSON.stringify(sent).includes('MEMORY_SENTINEL'));
  } finally { await host.close(); }
});

test('active-turn overflow compaction excludes memory then restores it for native retry', async () => {
  const harness = nativeHostHarness(MODEL, n => n === 3
    ? { error: 'maximum context length exceeded' }
    : { text: 'ordinary response or summary' });
  const sent = [];
  const host = new CodingAgentHost(f => sent.push(f), () => {}, harness.options);
  try {
    await host.start(start('t1'));
    await host.start(start('t2', memory('t2'), 'context '.repeat(2000)));
    await host.start(start('t3'));
    assert.ok(harness.requests.length >= 5, 'overflow must drive real compaction and a continuation request');
    const afterOverflow = harness.requests.slice(3);
    assert.ok(!JSON.stringify(afterOverflow[0].context).includes('MEMORY_SENTINEL'), 'summary must exclude current-turn memory');
    assert.ok(JSON.stringify(afterOverflow.at(-1).context).includes('MEMORY_SENTINEL'), 'continuation must use the same frozen memory');
    assert.ok(host.getSessionManager().getEntries().some(e => e.type === 'compaction'));
    assert.ok(!JSON.stringify(host.getSessionManager().getEntries()).includes('MEMORY_SENTINEL'));
    assert.ok(!JSON.stringify(sent).includes('MEMORY_SENTINEL'));
  } finally { await host.close(); }
});
