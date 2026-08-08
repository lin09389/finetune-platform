'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');

const { PiTurnHost } = require('../pi-runtime/dist/turn-host');
const { decodeFrame, encodeFrame } = require('../pi-runtime/dist/protocol');

const NOW = '2026-08-08T04:00:00Z';

function frame(type, operationId, sequence, payload, correlationId = 'turn-1') {
  return decodeFrame(encodeFrame({
    schema_version: 'agent.pi.runtime.v1',
    frame_id: `${type}-${sequence}-${Math.random().toString(16).slice(2)}`,
    correlation_id: correlationId,
    session_id: 'session-1',
    operation_id: operationId,
    sequence,
    type,
    sent_at: NOW,
    payload,
  }));
}

function startFrame(tools = []) {
  return frame('runtime.start_turn', 'turn-operation-1', 0, {
    turn: {
      contract_kind: 'command',
      operation_id: 'turn-operation-1',
      turn_id: 'turn-1',
      session_id: 'session-1',
      prompt_text: 'Inspect the repository.',
      idempotency_key: 'turn-idem-1',
      sequence: 0,
      attempt: 1,
      requested_at: NOW,
      model_ref: 'server-authoritative-model',
      system_prompt: 'You are a bounded Build agent.',
      tools,
    },
  });
}

function queueFrame(kind, text, operationId = `${kind}-operation-1`) {
  const command = {
    contract_kind: 'command',
    command_id: `${kind}-command-1`,
    queue_entry_id: `${kind}-queue-1`,
    turn_id: 'turn-1',
    operation_id: operationId,
    session_id: 'session-1',
    text,
    idempotency_key: `${kind}-idempotency-1`,
    sequence: 1,
    queued_at: NOW,
  };
  return frame(
    kind === 'steering' ? 'runtime.enqueue_steering' : 'runtime.enqueue_followup',
    operationId,
    1,
    { [kind === 'steering' ? 'steering' : 'followup']: command },
  );
}

function completion(sample, content, stopReason = 'stop') {
  return frame('model.completion', sample.operation_id, sample.sequence + 1, {
    completion: {
      contract_kind: 'result',
      request_id: sample.payload.request.request_id,
      operation_id: sample.payload.request.operation_id,
      session_id: 'session-1',
      stop_reason: stopReason,
      assistant_message: { role: 'assistant', content },
      completed_at: NOW,
    },
  }, sample.payload.request.request_id);
}

function cancelFrame(targetOperationId, correlationId = 'turn-1') {
  return frame('runtime.cancel', 'cancel-operation-1', 1, {
    cancel: {
      contract_kind: 'command',
      operation_id: 'cancel-operation-1',
      session_id: 'session-1',
      target_operation_id: targetOperationId,
      reason: 'user',
      idempotency_key: 'cancel-idempotency-1',
      requested_at: NOW,
    },
  }, correlationId);
}

async function waitFor(sent, predicate, timeoutMs = 2_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const found = sent.find(predicate);
    if (found) return found;
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
  assert.fail(`timed out waiting for Pi frame; sent=${JSON.stringify(sent)}`);
}

function modelSamples(sent) {
  return sent.filter((item) => item.type === 'model.sample');
}

test('real Pi Core consumes steering only after the current tool batch boundary', async () => {
  const sent = [];
  let finished = false;
  const host = new PiTurnHost((value) => { sent.push(value); }, () => { finished = true; });
  const start = host.start(startFrame([{
    name: 'workspace.read_file',
    description: 'Read a file',
    parameters: { type: 'object', properties: {}, additionalProperties: false },
  }]));
  const firstSample = await waitFor(sent, (item) => item.type === 'model.sample');
  await host.handleFrame(completion(firstSample, [{
    type: 'toolCall',
    id: 'call-1',
    name: 'workspace.read_file',
    arguments: {},
  }], 'toolUse'));
  const invoke = await waitFor(sent, (item) => item.type === 'tool.invoke');

  await host.handleFrame(queueFrame('steering', 'Focus on the failing test.'));
  assert.equal(modelSamples(sent).length, 1, 'steering must not start a model request mid-tool');
  assert.equal(sent.filter((item) => item.type === 'queue.consumed').length, 0);

  await host.handleFrame(frame('tool.result', 'turn-operation-1', 2, {
    result: {
      contract_kind: 'result',
      invocation_id: invoke.payload.invocation.invocation_id,
      tool_call_id: 'call-1',
      operation_id: 'turn-operation-1',
      session_id: 'session-1',
      status: 'success',
      inline_text: 'file contents',
      output: {},
      completed_at: NOW,
    },
  }, invoke.payload.invocation.invocation_id));
  const secondSample = await waitFor(sent, (item) => item.type === 'model.sample' && item !== firstSample);
  const consumedIndex = sent.findIndex((item) => item.type === 'queue.consumed');
  assert.ok(consumedIndex >= 0);
  assert.ok(consumedIndex < sent.indexOf(secondSample));
  const secondMessages = secondSample.payload.request.messages;
  assert.equal(secondMessages.at(-1).role, 'user');
  assert.equal(secondMessages.at(-1).content[0].text, 'Focus on the failing test.');

  await host.handleFrame(completion(secondSample, [{ type: 'text', text: 'done' }]));
  await start;
  assert.equal(finished, true);
  assert.equal(sent.filter((item) => item.type === 'queue.accepted').length, 1);
  assert.equal(sent.filter((item) => item.type === 'queue.consumed').length, 1);
});

test('real Pi Core drains follow-up only after an otherwise-stopped turn', async () => {
  const sent = [];
  let finished = false;
  const host = new PiTurnHost((value) => { sent.push(value); }, () => { finished = true; });
  const start = host.start(startFrame());
  const firstSample = await waitFor(sent, (item) => item.type === 'model.sample');

  await host.handleFrame(queueFrame('followup', 'Now summarize the evidence.'));
  assert.equal(modelSamples(sent).length, 1);
  await host.handleFrame(completion(firstSample, [{ type: 'text', text: 'first answer' }]));

  const secondSample = await waitFor(sent, (item) => item.type === 'model.sample' && item !== firstSample);
  const consumedIndex = sent.findIndex((item) => item.type === 'queue.consumed');
  assert.ok(consumedIndex >= 0);
  assert.ok(consumedIndex < sent.indexOf(secondSample));
  assert.equal(secondSample.payload.request.messages.at(-1).content[0].text, 'Now summarize the evidence.');

  await host.handleFrame(completion(secondSample, [{ type: 'text', text: 'summary' }]));
  await start;
  assert.equal(finished, true);
  assert.equal(sent.filter((item) => item.type === 'queue.accepted').length, 1);
  assert.equal(sent.filter((item) => item.type === 'queue.consumed').length, 1);
});

test('a stale cancellation cannot abort a newer active Pi turn', async () => {
  const sent = [];
  const host = new PiTurnHost((value) => { sent.push(value); }, () => {});
  const start = host.start(startFrame());
  const sample = await waitFor(sent, (item) => item.type === 'model.sample');

  assert.throws(
    () => host.cancel(cancelFrame('older-turn-operation')),
    /cancellation correlation is invalid/,
  );
  await host.handleFrame(completion(sample, [{ type: 'text', text: 'not cancelled' }]));
  await start;
  assert.equal(sent.some((item) => item.type === 'turn.completed'), true);
  assert.equal(sent.some((item) => item.type === 'turn.failed'), false);
});
