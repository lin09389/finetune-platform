'use strict';

/**
 * Task 16F test helpers: drive the coding-agent host through the native Pi
 * model runtime with an in-process fake provider stream instead of the old
 * model.sample / model.completion frame scripting.
 */

const { createNativeModelRuntime } = require('../pi-runtime/dist/native-model-runtime');
const http = require('node:http');

let piAiPromise;

function loadPiAi() {
  piAiPromise ??= import('@earendil-works/pi-ai');
  return piAiPromise;
}

function assistantBase(model) {
  return {
    role: 'assistant',
    content: [],
    api: model.api,
    provider: model.provider,
    model: model.id,
    usage: {
      input: 1,
      output: 2,
      cacheRead: 0,
      cacheWrite: 0,
      totalTokens: 3,
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
    },
    stopReason: 'pending',
    timestamp: Date.now(),
  };
}

/**
 * Build one SDK-native AssistantMessageEventStream shaped exactly like the
 * old runner bridge output (start / text_* / done or error).
 */
async function fakeAssistantStream(model, reply = {}, options) {
  const { createAssistantMessageEventStream } = await loadPiAi();
  const stream = createAssistantMessageEventStream();
  const partial = assistantBase(model);
  stream.push({ type: 'start', partial });

  let settled = false;
  const settleError = (reason, message) => {
    if (settled) return;
    settled = true;
    partial.stopReason = reason;
    partial.errorMessage = message;
    partial.timestamp = Date.now();
    stream.push({ type: 'error', reason, error: partial });
    stream.end();
  };

  if (options?.signal) {
    if (options.signal.aborted) {
      settleError('aborted', 'model request was cancelled');
      return stream;
    }
    options.signal.addEventListener('abort', () => settleError('aborted', 'model request was cancelled'), { once: true });
  }

  if (reply.hold) {
    // Stay open until aborted; the caller cancels through the host.
    return stream;
  }

  if (reply.gate) {
    // Hold the stream open until the caller resolves the gate promise.
    await reply.gate;
    if (settled) return stream;
  }

  if (reply.error) {
    settleError('error', reply.error);
    return stream;
  }

  const text = reply.text ?? '';
  if (text) {
    partial.content.push({ type: 'text', text: '' });
    stream.push({ type: 'text_start', contentIndex: 0, partial });
    stream.push({ type: 'text_delta', contentIndex: 0, delta: text, partial });
    stream.push({ type: 'text_end', contentIndex: 0, content: text, partial });
    partial.content[0] = { type: 'text', text };
  }
  for (const call of reply.toolCalls ?? []) {
    partial.content.push({ type: 'toolCall', id: call.id, name: call.name, arguments: call.arguments ?? {} });
  }
  partial.stopReason = (reply.toolCalls && reply.toolCalls.length) ? 'toolUse' : (reply.stopReason ?? 'stop');
  partial.timestamp = Date.now();
  stream.push({ type: 'done', reason: partial.stopReason, message: partial });
  stream.end();
  return stream;
}

/** Grant matching the secret-free model fact used across the test fixtures. */
function testGrantFor(fact, overrides = {}) {
  return {
    providerId: fact.provider,
    modelId: fact.modelId,
    api: fact.api,
    baseUrl: 'http://127.0.0.1:9/v1',
    apiKey: 'test-grant-secret',
    name: fact.name,
    reasoning: fact.reasoning,
    input: [...fact.input],
    contextWindow: fact.contextWindow,
    maxTokens: fact.maxTokens,
    ...overrides,
  };
}

/**
 * Host options wiring the grant plus a fake native provider; `requests`
 * collects every model call for assertions. `replyFor(callIndex, model,
 * context)` decides each reply (text / toolCalls / error / hold).
 */
function nativeHostHarness(fact, replyFor = () => ({ text: 'native response' })) {
  const grant = testGrantFor(fact);
  const requests = [];
  const options = {
    getGrant: () => grant,
    createModelRuntime: async (received) => createNativeModelRuntime(received, {
      streamSimple: (model, context, streamOptions) => {
        requests.push({ model, context, options: streamOptions });
        return fakeAssistantStream(model, replyFor(requests.length, model, context), streamOptions);
      },
    }),
  };
  return { options, requests, grant };
}

/**
 * Local OpenAI-compatible SSE endpoint for worker-child tests: the spawned
 * worker builds the real native runtime from the grant and performs genuine
 * provider HTTP against this server. Records every request (URL, auth
 * header, body) for credential-boundary assertions.
 */
function startFakeOpenAIProvider({ replyFor = () => ({ text: 'native http response' }) } = {}) {
  const requests = [];
  const pendingResponses = new Set();
  const respond = (req, res, reply) => {
    if (reply.error) {
      res.writeHead(reply.status ?? 500, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: { message: reply.error } }));
      return;
    }
    res.writeHead(200, { 'content-type': 'text/event-stream' });
    const chunk = (obj) => res.write(`data: ${JSON.stringify(obj)}\n\n`);
    chunk({
      id: 'fake-1',
      object: 'chat.completion.chunk',
      choices: [{ index: 0, delta: { role: 'assistant', content: reply.text ?? '' }, finish_reason: null }],
    });
    for (const call of reply.toolCalls ?? []) {
      chunk({
        id: 'fake-1',
        object: 'chat.completion.chunk',
        choices: [{
          index: 0,
          delta: {
            tool_calls: [{
              index: 0,
              id: call.id,
              type: 'function',
              function: { name: call.name, arguments: JSON.stringify(call.arguments ?? {}) },
            }],
          },
          finish_reason: null,
        }],
      });
    }
    chunk({
      id: 'fake-1',
      object: 'chat.completion.chunk',
      choices: [{ index: 0, delta: {}, finish_reason: reply.toolCalls && reply.toolCalls.length ? 'tool_calls' : 'stop' }],
    });
    chunk({
      id: 'fake-1',
      object: 'chat.completion.chunk',
      choices: [],
      usage: { prompt_tokens: 1, completion_tokens: 2, total_tokens: 3 },
    });
    res.write('data: [DONE]\n\n');
    res.end();
  };
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on('data', (chunk) => chunks.push(chunk));
    req.on('end', () => {
      const body = Buffer.concat(chunks).toString('utf8');
      requests.push({ url: req.url, authorization: req.headers.authorization, body });
      const reply = replyFor(requests.length, body);
      if (reply.hold) {
        // Keep the HTTP response pending until released (or aborted).
        pendingResponses.add({ res, reply });
        return;
      }
      respond(req, res, reply);
    });
    res.on('close', () => {
      // Node emits the request's 'close' once the body is fully received, so
      // held responses cannot key off it. The response stream's 'close' is
      // the real abort signal: an aborted request must never write a late
      // response, so discard the hold only when the connection went away
      // before the response was written.
      if (res.writableEnded) return;
      for (const entry of pendingResponses) {
        if (entry.res === res) pendingResponses.delete(entry);
      }
    });
  });
  const handle = {
    server,
    requests,
    releaseHeld: () => {
      for (const entry of pendingResponses) {
        pendingResponses.delete(entry);
        respond(null, entry.res, entry.reply.hold === true ? { text: entry.reply.text ?? 'released response' } : entry.reply);
      }
    },
  };
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      resolve({ ...handle, port: server.address().port });
    });
  });
}

/** Wire-shaped model.grant frame for fake Python boundaries. */
function grantFrameFor(sessionId, baseUrl, overrides = {}) {
  return {
    schema_version: 'agent.pi.runtime.v1',
    frame_id: `grant-frame-${sessionId}`,
    correlation_id: `grant-${sessionId}`,
    session_id: sessionId,
    operation_id: `grant-${sessionId}`,
    sequence: 0,
    type: 'model.grant',
    sent_at: new Date().toISOString(),
    payload: {
      grant: {
        session_id: sessionId,
        provider_id: 'python-provider',
        model_id: 'persisted-model',
        api: 'openai-completions',
        base_url: baseUrl,
        api_key: 'boundary-grant-secret',
        name: 'Persisted model',
        reasoning: false,
        input: ['text'],
        context_window: 4096,
        max_tokens: 512,
        ...overrides,
      },
    },
  };
}

module.exports = {
  loadPiAi,
  fakeAssistantStream,
  testGrantFor,
  nativeHostHarness,
  startFakeOpenAIProvider,
  grantFrameFor,
};
