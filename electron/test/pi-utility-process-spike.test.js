const test = require('node:test');

// Historical Task 0 evidence only. Product acceptance is owned by
// pi-utility-process-baseline.test.js and must never load experiments/.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');

const electronExecutableName = process.platform === 'win32' ? 'electron.exe' : 'Electron';
const isolatedElectronBinary = path.join(__dirname, '..', '..', 'experiments', 'pi-runtime-spike', 'node_modules', 'electron', 'dist', electronExecutableName);
const rootElectronBinary = path.join(__dirname, '..', '..', 'node_modules', 'electron', 'dist', electronExecutableName);
const electronBinary = process.env.FINETUNE_ELECTRON_BINARY ||
  (fs.existsSync(isolatedElectronBinary) ? isolatedElectronBinary : rootElectronBinary);

function writeHarness(directory) {
  const worker = path.join(directory, 'pi-utility-worker.js');
  const preload = path.join(directory, 'pi-renderer-preload.js');
  fs.writeFileSync(worker, [
    "const fs = require('node:fs');",
    "const path = require('node:path');",
    "const { pathToFileURL } = require('node:url');",
    "const packageRoot = process.env.PI_AGENT_PACKAGE_ROOT;",
    "const aiPackageRoot = process.env.PI_AI_PACKAGE_ROOT;",
    "const packageJson = JSON.parse(fs.readFileSync(path.join(packageRoot, 'package.json'), 'utf8'));",
    "const packageVersion = packageJson.version;",
    "const nodeEngine = packageJson.engines && packageJson.engines.node;",
    "const engineMatch = typeof nodeEngine === 'string' ? nodeEngine.match(/>=\\s*(\\d+)\\.(\\d+)\\.(\\d+)/) : null;",
    "const nodeParts = process.versions.node.split('.').map(Number);",
    "const nodeEngineSatisfied = Boolean(engineMatch && (nodeParts[0] > Number(engineMatch[1]) || (nodeParts[0] === Number(engineMatch[1]) && (nodeParts[1] > Number(engineMatch[2]) || (nodeParts[1] === Number(engineMatch[2]) && nodeParts[2] >= Number(engineMatch[3]))))));",
    "const model = { id: 'electron-spike-model', name: 'Electron Spike Model', api: 'electron-spike', provider: 'electron-spike', baseUrl: '', reasoning: false, input: ['text'], cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 1000, maxTokens: 100 };",
    "function assistantMessage(content, stopReason) { return { role: 'assistant', content, api: 'electron-spike', provider: 'electron-spike', model: 'electron-spike-model', usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0, cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 } }, stopReason, timestamp: Date.now() }; }",
    "Promise.all([import(pathToFileURL(path.join(packageRoot, 'dist', 'index.js')).href), import(pathToFileURL(path.join(aiPackageRoot, 'dist', 'index.js')).href)]).then(async ([pi, ai]) => {",
    "  const streamFn = () => { const stream = new ai.AssistantMessageEventStream(); const finalMessage = assistantMessage([{ type: 'text', text: 'electron-no-tool-complete' }], 'stop'); queueMicrotask(() => { stream.push({ type: 'start', partial: assistantMessage([], 'pending') }); stream.push({ type: 'done', reason: 'stop', message: finalMessage }); }); return stream; };",
    "  const onMessage = async (event) => {",
    "    const message = event && Object.prototype.hasOwnProperty.call(event, 'data') ? event.data : event;",
    "    if (!message || message.type !== 'probe') return;",
    "    const agent = new pi.Agent({ initialState: { model }, streamFn, toolExecution: 'sequential' });",
    "    let agentEnd = false;",
    "    agent.subscribe((event) => { if (event.type === 'agent_end') agentEnd = true; });",
    "    await agent.prompt('Run a no-tool turn.');",
    "    process.parentPort.postMessage({ type: 'probe-result', tokenReceived: process.env.PI_RUNTIME_TOKEN === message.expectedToken, piLoaded: typeof pi.Agent === 'function', piPackageVersion: packageVersion, piNodeEngine: nodeEngine, embeddedNodeVersion: process.versions.node, embeddedElectronVersion: process.versions.electron, nodeEngineSatisfied, realAgentNoToolTurn: agentEnd && agent.state.messages.some((entry) => entry.role === 'assistant' && entry.stopReason === 'stop'), agentToolExecution: agent.toolExecution });",
    "  };",
    "  process.parentPort.on('message', (event) => { void onMessage(event).catch((error) => { process.stderr.write('pi-turn-error:' + error.message + '\\n'); process.exit(1); }); });",
    "}).catch((error) => { process.stderr.write('pi-load-error:' + error.message + '\\n'); process.exit(1); });",
  ].join('\n'));
  fs.writeFileSync(preload, [
    "const { contextBridge } = require('electron');",
    "contextBridge.exposeInMainWorld('piRuntimeProbe', { preloadTokenPresent: Boolean(process.env && process.env.PI_RUNTIME_TOKEN) });",
  ].join('\n'));
  return { worker, preload };
}

function runElectronHarness({ token, workerPath, preloadPath, piPackageRoot, piAiPackageRoot, runIndex }) {
  const entry = path.join(path.dirname(workerPath), 'electron-utility-entry.js');
  fs.writeFileSync(entry, [
    "const { app, BrowserWindow, utilityProcess } = require('electron');",
    "const workerPath = process.env.PI_UTILITY_WORKER_PATH;",
    "const token = process.env.PI_RUNTIME_TOKEN;",
    "const preloadPath = process.env.PI_PRELOAD_PATH;",
    "let rendererWindow;",
    "let finished = false;",
    "let utilityExited = false;",
    "function finish(child, rendererProbe) {",
    "  if (finished) return;",
    "  const output = () => {",
    "    if (finished) return;",
    "    finished = true;",
    "    const browser = rendererProbe.browser;",
    "    const bridge = browser.bridge;",
    "    process.stdout.write(JSON.stringify({ type: 'probe-result', tokenReceived: rendererProbe.utility.tokenReceived, piLoaded: rendererProbe.utility.piLoaded, piPackageVersion: rendererProbe.utility.piPackageVersion, piNodeEngine: rendererProbe.utility.piNodeEngine, embeddedNodeVersion: rendererProbe.utility.embeddedNodeVersion, embeddedElectronVersion: rendererProbe.utility.embeddedElectronVersion, nodeEngineSatisfied: rendererProbe.utility.nodeEngineSatisfied, realAgentNoToolTurn: rendererProbe.utility.realAgentNoToolTurn, agentToolExecution: rendererProbe.utility.agentToolExecution, utilityExited, rendererProbeLoaded: Boolean(bridge), rendererCanReadToken: Boolean(bridge && bridge.token), rendererPreloadTokenPresent: Boolean(bridge && bridge.preloadTokenPresent), rendererProcessType: browser.processType, rendererRequireType: browser.requireType, rendererBridgeKeys: bridge ? bridge.keys : [] }) + '\\n');",
    "    if (rendererWindow && !rendererWindow.isDestroyed()) rendererWindow.close();",
    "    app.quit();",
    "  };",
    "  child.once('exit', () => { utilityExited = true; output(); });",
    "  child.kill();",
    "}",
    "async function probeRenderer(child, utility) {",
    "  rendererWindow = new BrowserWindow({ show: false, webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true, preload: preloadPath } });",
    "  await rendererWindow.loadURL('data:text/html,<html><body>Pi runtime renderer probe</body></html>');",
    "  const browser = await rendererWindow.webContents.executeJavaScript(\"(() => ({ processType: typeof process, requireType: typeof require, bridge: window.piRuntimeProbe ? { keys: Object.keys(window.piRuntimeProbe), token: window.piRuntimeProbe.token, preloadTokenPresent: window.piRuntimeProbe.preloadTokenPresent } : null }))()\", true);",
    "  finish(child, { utility, browser });",
    "}",
    "app.whenReady().then(() => {",
    "  try {",
    "    const child = utilityProcess.fork(workerPath, [], { stdio: 'pipe', env: { ...process.env, PI_RUNTIME_TOKEN: token, PI_AGENT_PACKAGE_ROOT: process.env.PI_AGENT_PACKAGE_ROOT, PI_AI_PACKAGE_ROOT: process.env.PI_AI_PACKAGE_ROOT } });",
    "    child.on('spawn', () => child.postMessage({ type: 'probe', expectedToken: token }));",
    "    child.on('error', (error) => { process.stderr.write('utility-error:' + error.message + '\\n'); app.exit(1); });",
    "    child.on('message', async (message) => {",
    "      if (message && message.type === 'probe-result') {",
    "        try { await probeRenderer(child, message); } catch (error) { process.stderr.write('renderer-probe-error:' + error.message + '\\n'); child.kill(); app.exit(1); }",
    "      }",
    "    });",
    "  } catch (error) { process.stderr.write('fork-error:' + error.message + '\\n'); app.exit(1); }",
    "});",
  ].join('\n'));

  const userDataDirectory = path.join(path.dirname(workerPath), `user-data-${runIndex}`);
  const child = spawn(electronBinary, ['--no-sandbox', '--disable-gpu', '--enable-logging=stderr', `--user-data-dir=${userDataDirectory}`, entry], {
    cwd: path.dirname(workerPath),
    env: { ...process.env, PI_RUNTIME_TOKEN: token, PI_UTILITY_WORKER_PATH: workerPath, PI_PRELOAD_PATH: preloadPath, PI_AGENT_PACKAGE_ROOT: piPackageRoot, PI_AI_PACKAGE_ROOT: piAiPackageRoot, ELECTRON_ENABLE_LOGGING: '1' },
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
      reject(new Error(`Electron utility process timed out. stderr=${stderr}`));
    }, 15_000);
    child.on('error', (error) => {
      clearTimeout(timeout);
      reject(error);
    });
    child.on('exit', (code, signal) => {
      clearTimeout(timeout);
      if (code !== 0) {
        reject(new Error(`Electron exited with code=${code}, signal=${signal}, stderr=${stderr}`));
        return;
      }
      resolve({ stdout, stderr });
    });
  });
}

function readProbe(stdout) {
  const line = stdout.split(/\r?\n/).find((candidate) => candidate.includes('"type":"probe-result"'));
  assert.ok(line, `Electron probe output missing: ${stdout}`);
  return JSON.parse(line);
}

function assertProbe(result, token) {
  const probe = readProbe(result.stdout);
  console.log(`pi-utility-spike-evidence=${JSON.stringify(probe)}`);
  assert.equal(probe.tokenReceived, true);
  assert.equal(probe.piLoaded, true);
  assert.equal(probe.piPackageVersion, '0.83.0');
  assert.equal(probe.piNodeEngine, '>=22.19.0');
  assert.match(probe.embeddedNodeVersion, /^22\./);
  assert.equal(probe.embeddedElectronVersion, '39.1.0');
  assert.equal(probe.nodeEngineSatisfied, true);
  assert.equal(probe.realAgentNoToolTurn, true);
  assert.equal(probe.agentToolExecution, 'sequential');
  assert.equal(probe.utilityExited, true);
  assert.equal(probe.rendererProbeLoaded, true);
  assert.equal(probe.rendererCanReadToken, false);
  assert.equal(probe.rendererProcessType, 'undefined');
  assert.equal(probe.rendererRequireType, 'undefined');
  assert.deepEqual(probe.rendererBridgeKeys, ['preloadTokenPresent']);
  assert.doesNotMatch(result.stdout, new RegExp(token));
  assert.doesNotMatch(result.stderr, new RegExp(token));
  return probe;
}

test('historical isolated Spike: Windows Electron utility process runs pinned Pi Agent', async (t) => {
  if (process.platform !== 'win32') {
    t.skip('Task 0 desktop proof is Windows-specific.');
    return;
  }
  if (!fs.existsSync(electronBinary)) {
    t.skip(`Electron binary not found: ${electronBinary}`);
    return;
  }

  const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'pi-utility-spike-'));
  t.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const harness = writeHarness(directory);
  const piPackageRoot = path.resolve(__dirname, '..', '..', 'experiments', 'pi-runtime-spike', 'node_modules', '@earendil-works', 'pi-agent-core');
  const piAiPackageRoot = path.resolve(__dirname, '..', '..', 'experiments', 'pi-runtime-spike', 'node_modules', '@earendil-works', 'pi-ai');
  if (!fs.existsSync(path.join(piPackageRoot, 'dist', 'index.js')) || !fs.existsSync(path.join(piAiPackageRoot, 'dist', 'index.js'))) {
    t.skip(`Pinned Pi packages are not installed: ${piPackageRoot}, ${piAiPackageRoot}`);
    return;
  }
  const token = 'process-scoped-token-for-spike';

  const first = await runElectronHarness({ token, workerPath: harness.worker, preloadPath: harness.preload, piPackageRoot, piAiPackageRoot, runIndex: 1 });
  assertProbe(first, token);

  const second = await runElectronHarness({ token, workerPath: harness.worker, preloadPath: harness.preload, piPackageRoot, piAiPackageRoot, runIndex: 2 });
  assertProbe(second, token);
});
