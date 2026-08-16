'use strict';

const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

const mainPath = path.join(__dirname, '..', 'main.js');
const mainSource = fs.readFileSync(mainPath, 'utf8');
const bootstrapStart = mainSource.indexOf('function piBootstrapError');
const bootstrapEnd = mainSource.indexOf('\nprotocol.registerSchemesAsPrivileged', bootstrapStart);
assert.ok(bootstrapStart >= 0 && bootstrapEnd > bootstrapStart);

function loadBootstrapFunctions({ fetchImpl, fork }) {
  const module = { exports: {} };
  const sandbox = {
    module,
    exports: module.exports,
    __dirname: path.dirname(mainPath),
    process,
    URL,
    AbortSignal,
    fetch: fetchImpl,
    crypto,
    fs,
    path,
    utilityProcess: { fork },
    PI_RUNTIME_VERSION: '0.83.0',
    PI_RUNTIME_BOOTSTRAP_PATH: '/internal/agent-runtime/bootstrap',
    PI_RUNTIME_BOOTSTRAP_TIMEOUT_MS: 5_000,
    PI_RUNTIME_CAPABILITIES: Object.freeze({ protocol_version: 'agent.pi.runtime.v1' }),
  };
  vm.runInNewContext(`${mainSource.slice(bootstrapStart, bootstrapEnd)}\nmodule.exports = { assertPiBootstrapResponse, minimalPiWorkerEnvironment, spawnPiRuntime };`, sandbox, { filename: mainPath });
  return module.exports;
}

function bootstrapPayload(sessionHost = 'coding-agent') {
  return {
    schema_version: 'agent.pi.runtime.bootstrap.v1',
    runtime_instance_id: 'runtime-1',
    process_binding_id: 'process-1',
    protocol_version: 'agent.pi.runtime.v1',
    websocket_url: 'ws://127.0.0.1:8010/internal/agent-runtime/ws/runtime-1/process-1',
    websocket_path: '/internal/agent-runtime/ws/runtime-1/process-1',
    session_host: sessionHost,
    token: 'x'.repeat(32),
  };
}

test('main bootstrap validation requires the Coding Agent SDK session_host', () => {
  const functions = loadBootstrapFunctions({ fetchImpl: async () => {}, fork: () => ({}) });
  assert.equal(functions.assertPiBootstrapResponse(bootstrapPayload(), 'runtime-1', 'process-1').session_host, 'coding-agent');
  for (const invalid of [undefined, 'core', 'deepagents']) {
    const payload = bootstrapPayload();
    if (invalid === undefined) delete payload.session_host;
    else payload.session_host = invalid;
    assert.throws(() => functions.assertPiBootstrapResponse(payload, 'runtime-1', 'process-1'), (error) => error.code === 'PI_RUNTIME_BOOTSTRAP_INVALID');
  }
});

test('production spawnPiRuntime passes only the strict bootstrap host into the minimal worker environment', async () => {
  let forkOptions;
  let fetchRequest;
  const functions = loadBootstrapFunctions({
    fetchImpl: async (url, options) => {
      fetchRequest = { url, options };
      const request = JSON.parse(options.body);
      return {
        ok: true,
        json: async () => ({ ...bootstrapPayload('coding-agent'), runtime_instance_id: request.runtime_instance_id, process_binding_id: request.process_binding_id }),
      };
    },
    fork: (_workerPath, _args, options) => {
      forkOptions = options;
      return {};
    },
  });
  await functions.spawnPiRuntime({ internalServiceKey: 'internal-service-key', runtimeInstanceId: 'runtime-1' });
  assert.equal(forkOptions.env.PI_SESSION_HOST, 'coding-agent');
  assert.equal(forkOptions.env.PI_RUNTIME_WS_URL, bootstrapPayload().websocket_url);
  assert.ok(Object.keys(forkOptions.env).every((key) => ['PATH', 'SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'PI_RUNTIME_WS_URL', 'PI_RUNTIME_TOKEN', 'PI_RUNTIME_INSTANCE_ID', 'PI_RUNTIME_PROCESS_BINDING_ID', 'PI_RUNTIME_VERSION', 'PI_SESSION_HOST'].includes(key)));
  assert.equal(fetchRequest.url, 'http://127.0.0.1:8010/internal/agent-runtime/bootstrap');
});

test('minimal worker environment rejects the legacy Core host', () => {
  const functions = loadBootstrapFunctions({ fetchImpl: async () => {}, fork: () => ({}) });
  assert.throws(
    () => functions.minimalPiWorkerEnvironment({
      websocketUrl: bootstrapPayload().websocket_url,
      token: 'x'.repeat(32),
      runtimeInstanceId: 'runtime-1',
      processBindingId: 'process-1',
      sessionHost: 'core',
    }),
    (error) => error.code === 'PI_RUNTIME_BOOTSTRAP_INVALID',
  );
});

test('production spawnPiRuntime refuses missing bootstrap host before forking', async () => {
  let forked = false;
  const functions = loadBootstrapFunctions({
    fetchImpl: async () => ({ ok: true, json: async () => {
      const payload = bootstrapPayload();
      delete payload.session_host;
      return payload;
    } }),
    fork: () => { forked = true; return {}; },
  });
  await assert.rejects(
    functions.spawnPiRuntime({ internalServiceKey: 'internal-service-key', runtimeInstanceId: 'runtime-1' }),
    (error) => error.code === 'PI_RUNTIME_BOOTSTRAP_INVALID',
  );
  assert.equal(forked, false);
});
