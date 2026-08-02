const assert = require('node:assert/strict');
const test = require('node:test');

const { createPiSessionRunner } = require('../pi-runtime/dist/session-runner');
const { decodeFrame, encodeFrame } = require('../pi-runtime/dist/protocol');

const MODEL = {
  api: 'openai-completions',
  provider: 'openai',
  id: 'server-authoritative-model',
};
const CONTEXT = {
  systemPrompt: 'system prompt',
  messages: [{ role: 'user', content: 'hello', timestamp: 1 }],
  tools: [],
};

function frame(type, sequence, requestId, operationId, payload) {
  return decodeFrame(encodeFrame({
    schema_version: 'agent.pi.runtime.v1',
    frame_id: `python-${sequence}-${type}`,
    correlation_id: requestId,
    session_id: 'session-1',
    operation_id: operationId,
    sequence,
    type,
    sent_at: '2026-08-02T04:00:00Z',
    payload,
  }));
}

function delta(sequence, requestId, operationId, fields) {
  return frame('model.delta', sequence, requestId, operationId, {
    delta: {
      contract_kind: 'event',
      request_id: requestId,
      operation_id: operationId,
      session_id: 'session-1',
      sequence,
      kind: fields.kind,
      text: fields.text,
      tool_call_id: fields.tool_call_id,
      canonical_tool_name: fields.canonical_tool_name,
      arguments_text: fields.arguments_text,
      usage: fields.usage,
      occurred_at: '2026-08-02T04:00:00Z',
    },
  });
}

function completion(sequence, requestId, operationId, content, stopReason = 'stop') {
  return frame('model.completion', sequence, requestId, operationId, {
    completion: {
      contract_kind: 'result',
      request_id: requestId,
      operation_id: operationId,
      session_id: 'session-1',
      stop_reason: stopReason,
      assistant_message: { role: 'assistant', content },
      usage: {
        prompt_tokens: 4,
        completion_tokens: 3,
        total_tokens: 7,
        cache_read_tokens: 0,
        cache_write_tokens: 0,
        reasoning_tokens: 0,
      },
      completed_at: '2026-08-02T04:00:00Z',
    },
  });
}

async function openRunner(extra = {}) {
  const sent = [];
  const runner = createPiSessionRunner({
    sessionId: 'session-1',
    operationId: 'operation-1',
    turnId: 'turn-1',
    sendFrame: (value) => { sent.push(value); },
    ...extra,
  });
  const stream = await runner.streamFn(MODEL, CONTEXT, {
    apiKey: 'provider-secret',
    headers: { authorization: 'Bearer provider-secret' },
    env: { OPENAI_API_KEY: 'provider-secret' },
  });
  assert.equal(sent[0].type, 'model.sample');
  return { runner, stream, sent, request: sent[0].payload.request };
}

async function collect(stream) {
  const events = [];
  for await (const event of stream) events.push(event);
  return events;
}

test('session runner returns a real AssistantMessageEventStream and bridges text/usage without credentials', async () => {
  const { runner, stream, sent, request } = await openRunner();
  const wire = JSON.stringify(sent[0]);
  assert.doesNotMatch(wire, /provider-secret/);
  assert.doesNotMatch(wire, /api[_-]?key|authorization|headers|env/i);
  assert.equal(request.model_ref, 'openai:server-authoritative-model');

  const eventsPromise = collect(stream);
  runner.handleFrame(delta(1, request.request_id, request.operation_id, {
    kind: 'text',
    text: 'hello ',
  }));
  runner.handleFrame(delta(2, request.request_id, request.operation_id, {
    kind: 'text',
    text: 'world',
    usage: {
      prompt_tokens: 4,
      completion_tokens: 3,
      total_tokens: 7,
      cache_read_tokens: 0,
      cache_write_tokens: 0,
      reasoning_tokens: 0,
    },
  }));
  runner.handleFrame(completion(3, request.request_id, request.operation_id, 'hello world'));
  const events = await eventsPromise;
  assert.deepEqual(events.map((event) => event.type), [
    'start',
    'text_start',
    'text_delta',
    'text_delta',
    'text_end',
    'done',
  ]);
  assert.equal(events.at(-1).message.stopReason, 'stop');
  assert.equal(events.at(-1).message.content[0].text, 'hello world');
  assert.equal(events.at(-1).message.usage.totalTokens, 7);
});

test('session runner keeps interleaved tool-call content indexes and ids stable', async () => {
  const { runner, stream, request } = await openRunner();
  const eventsPromise = collect(stream);
  const common = { kind: 'tool_call_start' };
  runner.handleFrame(delta(1, request.request_id, request.operation_id, {
    ...common,
    tool_call_id: 'call-a',
    canonical_tool_name: 'read_file',
    arguments_text: '{"path":"a"}',
  }));
  runner.handleFrame(delta(2, request.request_id, request.operation_id, {
    ...common,
    tool_call_id: 'call-b',
    canonical_tool_name: 'search',
    arguments_text: '{"query":"b"}',
  }));
  runner.handleFrame(delta(3, request.request_id, request.operation_id, {
    kind: 'tool_call_delta', tool_call_id: 'call-b', arguments_text: ',"limit":2}',
  }));
  runner.handleFrame(delta(4, request.request_id, request.operation_id, {
    kind: 'tool_call_delta', tool_call_id: 'call-a', arguments_text: ',"line":3}',
  }));
  runner.handleFrame(delta(5, request.request_id, request.operation_id, {
    kind: 'tool_call_end', tool_call_id: 'call-a',
  }));
  runner.handleFrame(delta(6, request.request_id, request.operation_id, {
    kind: 'tool_call_end', tool_call_id: 'call-b',
  }));
  runner.handleFrame(completion(7, request.request_id, request.operation_id, [
    { type: 'toolCall', id: 'call-a', name: 'read_file', arguments: { path: 'a', line: 3 } },
    { type: 'toolCall', id: 'call-b', name: 'search', arguments: { query: 'b', limit: 2 } },
  ], 'tool_use'));
  const events = await eventsPromise;
  const toolEvents = events.filter((event) => event.type.startsWith('toolcall_'));
  assert.deepEqual(toolEvents.map((event) => event.type), [
    'toolcall_start', 'toolcall_start', 'toolcall_delta', 'toolcall_delta', 'toolcall_end', 'toolcall_end',
  ]);
  assert.deepEqual(toolEvents.map((event) => event.partial.content[event.contentIndex].id), [
    'call-a', 'call-b', 'call-b', 'call-a', 'call-a', 'call-b',
  ]);
  assert.equal(events.at(-1).reason, 'toolUse');
});

test('AbortSignal propagates cancellation and settles the Pi stream as aborted', async () => {
  const cancelled = [];
  const controller = new AbortController();
  const runner = createPiSessionRunner({
    sessionId: 'session-1',
    operationId: 'operation-1',
    turnId: 'turn-1',
    sendFrame: () => {},
    cancelRequest: (requestId) => { cancelled.push(requestId); },
  });
  const stream = await runner.streamFn(MODEL, CONTEXT, { signal: controller.signal });
  controller.abort();
  const events = await collect(stream);
  assert.equal(events.at(-1).type, 'error');
  assert.equal(events.at(-1).error.stopReason, 'aborted');
  assert.equal(cancelled.length, 1);
});
