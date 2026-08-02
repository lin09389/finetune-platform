'use strict';

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const test = require('node:test');
const { ProcessSupervisor, terminateOwnedProcess } = require('../process-supervisor');

function fakeChild(id, pid) {
  const child = new EventEmitter();
  child.id = id;
  child.pid = pid;
  child.killed = false;
  child.exitCode = null;
  child.stdout = new EventEmitter();
  child.stderr = new EventEmitter();
  return child;
}

function descriptors() {
  const base = {
    cwd: 'C:\\runtime',
    args: [],
    restart: { maxAttempts: 2, windowMs: 60_000, delayMs: 60_000 },
    startupTimeoutMs: 100,
    healthIntervalMs: 60_000,
    stopTimeoutMs: 10,
  };
  return [
    { ...base, id: 'control-plane', label: 'Control', healthUrl: 'http://control/health' },
    { ...base, id: 'pi-runtime', label: 'Pi', healthUrl: 'http://pi/status', runtimeKind: 'pi-websocket' },
    { ...base, id: 'inference-service', label: 'Inference', healthUrl: 'http://inference/health' },
    { ...base, id: 'training-worker', label: 'Training', healthUrl: null, processReadyDelayMs: 0 },
  ];
}

test('supervisor starts in dependency order and stops only owned processes in required order', async () => {
  const started = [];
  const stopped = [];
  let pid = 100;
  const supervisor = new ProcessSupervisor({
    descriptors: descriptors(),
    python: { command: 'python', prefixArgs: [] },
    environment: {},
    probe: async () => true,
    sleep: async () => {},
    spawnProcess: (_python, descriptor) => {
      started.push(descriptor.id);
      return fakeChild(descriptor.id, pid += 1);
    },
    terminateProcess: async (child) => {
      stopped.push(child.id);
      child.exitCode = 0;
      child.emit('exit', 0, null);
    },
    log: {},
  });
  await supervisor.startAll();
  assert.deepEqual(started, ['control-plane', 'pi-runtime', 'inference-service', 'training-worker']);
  assert.ok(supervisor.listStatuses().every((status) => status.state === 'ready'));
  await supervisor.stopAll();
  assert.deepEqual(stopped, ['training-worker', 'inference-service', 'pi-runtime', 'control-plane']);
  assert.ok(supervisor.listStatuses().every((status) => status.state === 'stopped'));
});

test('supervisor gives Pi a graceful close opportunity before forced termination', async () => {
  const graceful = [];
  const forced = [];
  const supervisor = new ProcessSupervisor({
    descriptors: descriptors().filter((descriptor) => descriptor.id === 'pi-runtime'),
    python: { command: 'python', prefixArgs: [] },
    environment: {},
    probe: async () => true,
    sleep: async () => {},
    spawnProcess: (_python, descriptor) => fakeChild(descriptor.id, 200),
    gracefulStop: async (id, child) => {
      graceful.push(id);
      child.exitCode = 0;
      child.emit('exit', 0, null);
    },
    terminateProcess: async (child, { force }) => {
      if (force) forced.push(child.id);
    },
    log: {},
  });

  await supervisor.startService('pi-runtime');
  await supervisor.stopService('pi-runtime');
  assert.deepEqual(graceful, ['pi-runtime']);
  assert.deepEqual(forced, []);
});

test('supervisor waits for an asynchronous Pi graceful close before terminating it', async () => {
  const events = [];
  const child = fakeChild('pi-runtime', 203);
  const supervisor = new ProcessSupervisor({
    descriptors: descriptors().filter((descriptor) => descriptor.id === 'pi-runtime'),
    python: { command: 'python', prefixArgs: [] },
    environment: {},
    probe: async () => true,
    sleep: async (milliseconds) => { events.push(`sleep:${milliseconds}`); },
    spawnProcess: () => child,
    gracefulStop: async () => { events.push('graceful'); return true; },
    terminateProcess: async (_child, { force }) => {
      events.push(`terminate:${force}`);
      child.exitCode = 0;
      child.emit('exit', 0, null);
    },
    log: {},
  });

  await supervisor.startService('pi-runtime');
  await supervisor.stopService('pi-runtime');
  assert.deepEqual(events, ['graceful', 'sleep:10', 'terminate:false']);
});

test('owned Electron utility processes terminate through their process adapter', async () => {
  let kills = 0;
  const child = { pid: 204, __finetuneUtilityProcess: true, kill: () => { kills += 1; } };
  await terminateOwnedProcess(child, { force: false });
  assert.equal(kills, 1);
});

test('supervisor passes per-service probe headers without putting them in public status', async () => {
  let seenHeaders;
  const supervisor = new ProcessSupervisor({
    descriptors: descriptors().filter((descriptor) => descriptor.id === 'pi-runtime'),
    python: { command: 'python', prefixArgs: [] },
    environment: {},
    probe: async (_url, _timeout, _validator, headers) => {
      seenHeaders = headers;
      return true;
    },
    probeHeaders: () => ({ Authorization: 'Bearer internal-only' }),
    sleep: async () => {},
    spawnProcess: (_python, descriptor) => fakeChild(descriptor.id, 201),
    log: {},
  });

  await supervisor.startService('pi-runtime');
  assert.deepEqual(seenHeaders, { Authorization: 'Bearer internal-only' });
  assert.equal('internal-only' in supervisor.getStatus('pi-runtime'), false);
});

test('supervisor treats an Electron utilityProcess without exitCode as alive', async () => {
  const child = fakeChild('pi-runtime', 202);
  child.exitCode = undefined;
  const supervisor = new ProcessSupervisor({
    descriptors: descriptors().filter((descriptor) => descriptor.id === 'pi-runtime'),
    python: { command: 'python', prefixArgs: [] },
    environment: {},
    probe: async () => true,
    sleep: async () => {},
    spawnProcess: () => child,
    log: {},
  });

  await supervisor.startService('pi-runtime');
  assert.equal(supervisor.getStatus('pi-runtime').state, 'ready');
});

test('restart budget fails closed after the configured number of crashes', () => {
  const supervisor = new ProcessSupervisor({
    descriptors: descriptors(),
    python: { command: 'python', prefixArgs: [] },
    environment: {},
    spawnProcess: () => fakeChild('unused', 1),
    log: {},
  });
  supervisor.scheduleRestart('control-plane', new Error('first'));
  supervisor.clearRestartTimer(supervisor.requireRecord('control-plane'));
  supervisor.scheduleRestart('control-plane', new Error('second'));
  supervisor.clearRestartTimer(supervisor.requireRecord('control-plane'));
  supervisor.scheduleRestart('control-plane', new Error('third'));
  assert.equal(supervisor.getStatus('control-plane').state, 'failed');
  assert.equal(supervisor.getStatus('control-plane').restarts, 2);
});
