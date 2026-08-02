'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const test = require('node:test');

const repoRoot = path.resolve(__dirname, '..', '..');
const rootNodeModules = path.join(repoRoot, 'node_modules');
const rootPackageJson = path.join(repoRoot, 'package.json');
const electronPackageRoot = path.join(rootNodeModules, 'electron');
const electronBinary = path.join(
  electronPackageRoot,
  'dist',
  process.platform === 'win32' ? 'electron.exe' : 'Electron',
);
const piPackageRoot = path.join(rootNodeModules, '@earendil-works', 'pi-agent-core');
const piAiPackageRoot = path.join(rootNodeModules, '@earendil-works', 'pi-ai');
const productPreloadPath = path.join(repoRoot, 'electron', 'preload.js');

const PROVIDER_CREDENTIAL_ENV = /(?:API[_-]?KEY|ACCESS[_-]?KEY|SECRET|PASSWORD|CREDENTIAL|AUTH[_-]?TOKEN)/i;

function readJson(filePath) {
  return JSON.parse(fs.readFileSync(filePath, 'utf8'));
}

function assertRootProductDependencies() {
  const rootPackage = readJson(rootPackageJson);
  assert.equal(rootPackage.devDependencies.electron, '39.1.0');
  assert.equal(rootPackage.dependencies['@earendil-works/pi-agent-core'], '0.83.0');
  assert.equal(rootPackage.dependencies['@earendil-works/pi-ai'], '0.83.0');

  assert.equal(readJson(path.join(electronPackageRoot, 'package.json')).version, '39.1.0');
  assert.equal(readJson(path.join(piPackageRoot, 'package.json')).version, '0.83.0');
  assert.equal(readJson(path.join(piAiPackageRoot, 'package.json')).version, '0.83.0');
  assert.ok(fs.existsSync(electronBinary), `Root Electron binary not found: ${electronBinary}`);
  assert.ok(fs.existsSync(path.join(piPackageRoot, 'dist', 'index.js')));
  assert.ok(fs.existsSync(path.join(piAiPackageRoot, 'dist', 'index.js')));
  assert.ok(fs.existsSync(productPreloadPath));

  for (const packageRoot of [piPackageRoot, piAiPackageRoot]) {
    assert.equal(path.dirname(path.dirname(packageRoot)), rootNodeModules);
    assert.doesNotMatch(packageRoot.toLowerCase(), /[\\/]experiments[\\/]/);
    assert.doesNotMatch(packageRoot.toLowerCase(), /[\\/]pi[\\/]$/);
  }
}

function writeWorker(directory) {
  const workerPath = path.join(directory, 'pi-utility-product-worker.js');
  fs.writeFileSync(workerPath, [
    "const fs = require('node:fs');",
    "const path = require('node:path');",
    "const { pathToFileURL } = require('node:url');",
    "const packageRoot = process.env.PI_AGENT_PACKAGE_ROOT;",
    "const aiPackageRoot = process.env.PI_AI_PACKAGE_ROOT;",
    "const packageJson = JSON.parse(fs.readFileSync(path.join(packageRoot, 'package.json'), 'utf8'));",
    "const aiPackageJson = JSON.parse(fs.readFileSync(path.join(aiPackageRoot, 'package.json'), 'utf8'));",
    "const nodeEngine = packageJson.engines && packageJson.engines.node;",
    "const aiNodeEngine = aiPackageJson.engines && aiPackageJson.engines.node;",
    "function satisfiesNodeEngine(engine) {",
    "  const match = typeof engine === 'string' ? engine.match(/>=\\s*(\\d+)\\.(\\d+)\\.(\\d+)/) : null;",
    "  if (!match) return false;",
    "  const actual = process.versions.node.split('.').map(Number);",
    "  const required = match.slice(1).map(Number);",
    "  return actual[0] > required[0] || (actual[0] === required[0] && (actual[1] > required[1] || (actual[1] === required[1] && actual[2] >= required[2])));",
    "}",
    "function assistantMessage(content, stopReason) { return { role: 'assistant', content, api: 'product-baseline', provider: 'product-baseline', model: 'product-baseline-model', usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } }, stopReason, timestamp: Date.now() }; }",
    "const providerCredentialEnvKeys = Object.keys(process.env).filter((key) => key !== 'PI_RUNTIME_TOKEN' && /(?:API[_-]?KEY|ACCESS[_-]?KEY|SECRET|PASSWORD|CREDENTIAL|AUTH[_-]?TOKEN)/i.test(key));",
    "Promise.all([import(pathToFileURL(path.join(packageRoot, 'dist', 'index.js')).href), import(pathToFileURL(path.join(aiPackageRoot, 'dist', 'index.js')).href)]).then(async ([pi, ai]) => {",
    "  let modelRequestCount = 0;",
    "  let modelRequestProviderKeyPresent = false;",
    "  let modelRequestHadTools = false;",
    "  const model = { id: 'product-baseline-model', name: 'Product Baseline Model', api: 'product-baseline', provider: 'product-baseline', baseUrl: '', reasoning: false, input: ['text'], cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 1000, maxTokens: 100 };",
    "  const streamFn = (_model, context, options) => {",
    "    modelRequestCount += 1;",
    "    modelRequestProviderKeyPresent = Boolean(options && options.apiKey);",
    "    modelRequestHadTools = Array.isArray(context.tools) && context.tools.length > 0;",
    "    const stream = new ai.AssistantMessageEventStream();",
    "    const finalMessage = assistantMessage([{ type: 'text', text: 'product-baseline-no-tool-complete' }], 'stop');",
    "    queueMicrotask(() => { stream.push({ type: 'start', partial: assistantMessage([], 'pending') }); stream.push({ type: 'done', reason: 'stop', message: finalMessage }); });",
    "    return stream;",
    "  };",
    "  const onMessage = async (event) => {",
    "    const message = event && Object.prototype.hasOwnProperty.call(event, 'data') ? event.data : event;",
    "    if (!message || message.type !== 'probe') return;",
    "    const agent = new pi.Agent({ initialState: { model }, streamFn, toolExecution: 'sequential' });",
    "    let agentEnd = false;",
    "    agent.subscribe((agentEvent) => { if (agentEvent.type === 'agent_end') agentEnd = true; });",
    "    await agent.prompt('Run one no-tool product baseline turn.');",
    "    const assistantMessages = agent.state.messages.filter((entry) => entry.role === 'assistant');",
    "    process.parentPort.postMessage({ type: 'probe-result', tokenReceived: process.env.PI_RUNTIME_TOKEN === message.expectedToken, piLoaded: typeof pi.Agent === 'function', piPackageVersion: packageJson.version, piAiPackageVersion: aiPackageJson.version, piNodeEngine: nodeEngine, piAiNodeEngine: aiNodeEngine, embeddedNodeVersion: process.versions.node, embeddedElectronVersion: process.versions.electron, nodeEngineSatisfied: satisfiesNodeEngine(nodeEngine) && satisfiesNodeEngine(aiNodeEngine), realAgentNoToolTurn: agentEnd && assistantMessages.some((entry) => entry.stopReason === 'stop' && entry.content.some((part) => part.type === 'text' && part.text === 'product-baseline-no-tool-complete')), agentToolExecution: agent.toolExecution, modelRequestCount, modelRequestProviderKeyPresent, modelRequestHadTools, providerCredentialEnvKeys });",
    "    setImmediate(() => process.exit(0));",
    "  };",
    "  process.parentPort.on('message', (event) => { void onMessage(event).catch((error) => { process.stderr.write('product-baseline-turn-error:' + error.message + '\\n'); process.exit(1); }); });",
    "}).catch((error) => { process.stderr.write('product-baseline-pi-load-error:' + error.message + '\\n'); process.exit(1); });",
  ].join('\n'));
  return workerPath;
}

function safeEnvironment() {
  return Object.fromEntries(
    Object.entries(process.env).filter(([key]) => key === 'PI_RUNTIME_TOKEN' || !PROVIDER_CREDENTIAL_ENV.test(key)),
  );
}

function writeElectronEntry(directory) {
  const entryPath = path.join(directory, 'electron-product-baseline-entry.js');
  fs.writeFileSync(entryPath, [
    "const { app, BrowserWindow, utilityProcess } = require('electron');",
    "const workerPath = process.env.PI_UTILITY_WORKER_PATH;",
    "const token = process.env.PI_RUNTIME_TOKEN;",
    "const preloadPath = process.env.PI_PRELOAD_PATH;",
    "delete process.env.PI_RUNTIME_TOKEN;",
    "const rendererPreferences = { contextIsolation: true, nodeIntegration: false, sandbox: true, preload: preloadPath };",
    "let rendererWindow;",
    "let utilityResult = null;",
    "let utilityExit = null;",
    "let finished = false;",
    "function maybeProbeRenderer() {",
    "  if (!utilityResult || !utilityExit || finished) return;",
    "  void probeRenderer().catch((error) => { process.stderr.write('product-baseline-renderer-error:' + error.message + '\\n'); app.exit(1); });",
    "}",
    "async function probeRenderer() {",
    "  rendererWindow = new BrowserWindow({ show: false, webPreferences: rendererPreferences });",
    "  await rendererWindow.loadURL('data:text/html,<html><body>Pi product baseline renderer probe</body></html>');",
    "  const browser = await rendererWindow.webContents.executeJavaScript(\"(() => { const bridge = window.electronAPI; const bridgeKeys = bridge ? Object.keys(bridge) : []; const secretFields = ['token', 'runtimeToken', 'runtime_token', 'apiKey', 'api_key', 'providerKey', 'provider_key', 'secret']; const rendererCanReadToken = secretFields.some((field) => window[field] !== undefined || (bridge && bridge[field] !== undefined)); return { bridgeLoaded: Boolean(bridge), bridgeKeys, rendererCanReadToken, processType: typeof process, requireType: typeof require }; })()\", true);",
    "  const actualPreferences = typeof rendererWindow.webContents.getLastWebPreferences === 'function' ? rendererWindow.webContents.getLastWebPreferences() : rendererPreferences;",
    "  finished = true;",
    "  process.stdout.write(JSON.stringify({ type: 'product-baseline-result', tokenReceived: utilityResult.tokenReceived, piLoaded: utilityResult.piLoaded, piPackageVersion: utilityResult.piPackageVersion, piAiPackageVersion: utilityResult.piAiPackageVersion, piNodeEngine: utilityResult.piNodeEngine, piAiNodeEngine: utilityResult.piAiNodeEngine, embeddedNodeVersion: utilityResult.embeddedNodeVersion, embeddedElectronVersion: utilityResult.embeddedElectronVersion, nodeEngineSatisfied: utilityResult.nodeEngineSatisfied, realAgentNoToolTurn: utilityResult.realAgentNoToolTurn, agentToolExecution: utilityResult.agentToolExecution, modelRequestCount: utilityResult.modelRequestCount, modelRequestProviderKeyPresent: utilityResult.modelRequestProviderKeyPresent, modelRequestHadTools: utilityResult.modelRequestHadTools, providerCredentialEnvKeys: utilityResult.providerCredentialEnvKeys, utilityExitCode: utilityExit.code, utilityExitSignal: utilityExit.signal, rendererProbeLoaded: browser.bridgeLoaded, rendererCanReadToken: browser.rendererCanReadToken, rendererProcessType: browser.processType, rendererRequireType: browser.requireType, rendererBridgeKeys: browser.bridgeKeys, rendererContextIsolation: actualPreferences.contextIsolation, rendererNodeIntegration: actualPreferences.nodeIntegration, rendererSandbox: actualPreferences.sandbox }) + '\\n');",
    "  if (rendererWindow && !rendererWindow.isDestroyed()) rendererWindow.close();",
    "  app.quit();",
    "}",
    "app.whenReady().then(() => {",
    "  try {",
    "    const child = utilityProcess.fork(workerPath, [], { stdio: 'pipe', env: { ...process.env, PI_RUNTIME_TOKEN: token, PI_AGENT_PACKAGE_ROOT: process.env.PI_AGENT_PACKAGE_ROOT, PI_AI_PACKAGE_ROOT: process.env.PI_AI_PACKAGE_ROOT } });",
    "    child.on('spawn', () => child.postMessage({ type: 'probe', expectedToken: token }));",
    "    child.on('error', (error) => { process.stderr.write('product-baseline-utility-error:' + error.message + '\\n'); app.exit(1); });",
    "    child.on('message', (message) => { if (message && message.type === 'probe-result') { utilityResult = message; maybeProbeRenderer(); } });",
    "    child.on('exit', (code, signal) => { utilityExit = { code, signal: signal || null }; maybeProbeRenderer(); });",
    "  } catch (error) { process.stderr.write('product-baseline-fork-error:' + error.message + '\\n'); app.exit(1); }",
    "});",
  ].join('\n'));
  return entryPath;
}

function runElectronHarness({ directory, token, workerPath, entryPath, runIndex }) {
  const userDataDirectory = path.join(directory, `user-data-${runIndex}`);
  const child = spawn(electronBinary, [
    '--no-sandbox',
    '--disable-gpu',
    '--enable-logging=stderr',
    `--user-data-dir=${userDataDirectory}`,
    entryPath,
  ], {
    cwd: repoRoot,
    env: {
      ...safeEnvironment(),
      PI_RUNTIME_TOKEN: token,
      PI_UTILITY_WORKER_PATH: workerPath,
      PI_PRELOAD_PATH: productPreloadPath,
      PI_AGENT_PACKAGE_ROOT: piPackageRoot,
      PI_AI_PACKAGE_ROOT: piAiPackageRoot,
      ELECTRON_ENABLE_LOGGING: '1',
    },
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let stdout = '';
  let stderr = '';
  child.stdout.setEncoding('utf8');
  child.stderr.setEncoding('utf8');
  child.stdout.on('data', (chunk) => { stdout += chunk; });
  child.stderr.on('data', (chunk) => { stderr += chunk; });
  return new Promise((resolve, reject) => {
    const timeout = setTimeout(() => {
      child.kill();
      reject(new Error(`Product Electron baseline timed out. stdout=${stdout}\nstderr=${stderr}`));
    }, 30_000);
    child.on('error', (error) => {
      clearTimeout(timeout);
      reject(error);
    });
    child.on('exit', (code, signal) => {
      clearTimeout(timeout);
      if (code !== 0) {
        reject(new Error(`Electron product baseline exited with code=${code}, signal=${signal}, stdout=${stdout}, stderr=${stderr}`));
        return;
      }
      resolve({ stdout, stderr });
    });
  });
}

function readProbe(stdout) {
  const line = stdout.split(/\r?\n/).find((candidate) => candidate.includes('"type":"product-baseline-result"'));
  assert.ok(line, `Product baseline output missing: ${stdout}`);
  return JSON.parse(line);
}

function assertProbe(result, token) {
  const probe = readProbe(result.stdout);
  console.log(`pi-utility-product-baseline=${JSON.stringify(probe)}`);
  assert.equal(probe.tokenReceived, true);
  assert.equal(probe.piLoaded, true);
  assert.equal(probe.piPackageVersion, '0.83.0');
  assert.equal(probe.piAiPackageVersion, '0.83.0');
  assert.equal(probe.piNodeEngine, '>=22.19.0');
  assert.equal(probe.piAiNodeEngine, '>=22.19.0');
  assert.equal(probe.embeddedElectronVersion, '39.1.0');
  assert.ok(compareVersions(probe.embeddedNodeVersion, '22.19.0') >= 0, probe.embeddedNodeVersion);
  assert.equal(probe.nodeEngineSatisfied, true);
  assert.equal(probe.realAgentNoToolTurn, true);
  assert.equal(probe.agentToolExecution, 'sequential');
  assert.equal(probe.modelRequestCount, 1);
  assert.equal(probe.modelRequestProviderKeyPresent, false);
  assert.equal(probe.modelRequestHadTools, false);
  assert.deepEqual(probe.providerCredentialEnvKeys, []);
  assert.equal(probe.utilityExitCode, 0);
  assert.equal(probe.utilityExitSignal, null);
  assert.equal(probe.rendererProbeLoaded, true);
  assert.equal(probe.rendererCanReadToken, false);
  assert.equal(probe.rendererProcessType, 'undefined');
  assert.equal(probe.rendererRequireType, 'undefined');
  assert.equal(probe.rendererContextIsolation, true);
  assert.equal(probe.rendererNodeIntegration, false);
  assert.equal(probe.rendererSandbox, true);
  assert.equal(probe.rendererBridgeKeys.some((key) => /token|key|secret|credential/i.test(key)), false);
  assert.doesNotMatch(result.stdout, new RegExp(token));
  assert.doesNotMatch(result.stderr, new RegExp(token));
}

function compareVersions(left, right) {
  const parse = (value) => String(value).split('.').map((part) => Number.parseInt(part, 10));
  const actual = parse(left);
  const expected = parse(right);
  for (let index = 0; index < 3; index += 1) {
    if ((actual[index] || 0) !== (expected[index] || 0)) return (actual[index] || 0) - (expected[index] || 0);
  }
  return 0;
}

test('product Electron baseline loads root Pi 0.83.0 in a real utility process', async (t) => {
  assertRootProductDependencies();
  if (process.platform !== 'win32') {
    t.skip('The product Electron utility baseline is currently Windows-specific.');
    return;
  }

  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'pi-utility-product-baseline-'));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const workerPath = writeWorker(directory);
  const entryPath = writeElectronEntry(directory);
  const token = 'process-scoped-product-baseline-token';

  const first = await runElectronHarness({ directory, token, workerPath, entryPath, runIndex: 1 });
  assertProbe(first, token);
  const second = await runElectronHarness({ directory, token, workerPath, entryPath, runIndex: 2 });
  assertProbe(second, token);
});
