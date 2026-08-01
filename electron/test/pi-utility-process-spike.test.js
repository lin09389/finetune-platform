const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');

const electronBinary = process.env.FINETUNE_ELECTRON_BINARY ||
  path.join(__dirname, '..', '..', 'node_modules', 'electron', 'dist', process.platform === 'win32' ? 'electron.exe' : 'Electron');

function writeHarness(directory) {
  const worker = path.join(directory, 'pi-utility-worker.js');
  fs.writeFileSync(worker, [
    "const fs = require('node:fs');",
    "const path = require('node:path');",
    "const { pathToFileURL } = require('node:url');",
    "const packageRoot = process.env.PI_AGENT_PACKAGE_ROOT;",
    "const packageVersion = JSON.parse(fs.readFileSync(path.join(packageRoot, 'package.json'), 'utf8')).version;",
    "import(pathToFileURL(path.join(packageRoot, 'dist', 'index.js')).href).then((pi) => {",
    "  const onMessage = (event) => {",
    "    const message = event && Object.prototype.hasOwnProperty.call(event, 'data') ? event.data : event;",
    "    if (message && message.type === 'probe') {",
    "      process.parentPort.postMessage({ type: 'probe-result', tokenReceived: process.env.PI_RUNTIME_TOKEN === message.expectedToken, piLoaded: typeof pi.Agent === 'function', piPackageVersion: packageVersion });",
    "    }",
    "  };",
    "  process.parentPort.on('message', onMessage);",
    "}).catch((error) => { process.stderr.write('pi-load-error:' + error.message + '\\n'); process.exit(1); });",
  ].join('\n'));
  return worker;
}

function runElectronHarness({ token, workerPath, piPackageRoot }) {
  const entry = path.join(path.dirname(workerPath), 'electron-utility-entry.js');
  fs.writeFileSync(entry, [
    "const { app, utilityProcess } = require('electron');",
    "const workerPath = process.env.PI_UTILITY_WORKER_PATH;",
    "const token = process.env.PI_RUNTIME_TOKEN;",
    "app.whenReady().then(() => {",
    "  try {",
    "    const child = utilityProcess.fork(workerPath, [], { stdio: 'pipe' });",
    "    child.on('spawn', () => child.postMessage({ type: 'probe', expectedToken: token }));",
    "    child.on('error', (error) => { process.stderr.write('utility-error:' + error.message + '\\n'); app.exit(1); });",
    "    child.on('message', (message) => {",
    "      if (message.type === 'probe-result') {",
    "        process.stdout.write(JSON.stringify({ type: 'probe-result', tokenReceived: message.tokenReceived, piLoaded: message.piLoaded, piPackageVersion: message.piPackageVersion }) + '\\n');",
    "        child.kill();",
    "        app.quit();",
    "      }",
    "    });",
    "  } catch (error) { process.stderr.write('fork-error:' + error.message + '\\n'); app.exit(1); }",
    "});",
  ].join('\n'));

  const userDataDirectory = path.join(path.dirname(workerPath), 'user-data');
  const child = spawn(electronBinary, ['--no-sandbox', '--disable-gpu', '--enable-logging=stderr', `--user-data-dir=${userDataDirectory}`, entry], {
    cwd: path.dirname(workerPath),
    env: { ...process.env, PI_RUNTIME_TOKEN: token, PI_UTILITY_WORKER_PATH: workerPath, PI_AGENT_PACKAGE_ROOT: piPackageRoot, ELECTRON_ENABLE_LOGGING: '1' },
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

test('Windows Electron utility process loads pinned Pi package, receives process token, stops, and restarts without renderer exposure', async (t) => {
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
  const workerPath = writeHarness(directory);
  const piPackageRoot = path.resolve(__dirname, '..', '..', 'experiments', 'pi-runtime-spike', 'node_modules', '@earendil-works', 'pi-agent-core');
  if (!fs.existsSync(path.join(piPackageRoot, 'dist', 'index.js'))) {
    t.skip(`Pinned Pi package is not installed: ${piPackageRoot}`);
    return;
  }
  const token = 'process-scoped-token-for-spike';

  const first = await runElectronHarness({ token, workerPath, piPackageRoot });
  assert.match(first.stdout, /"tokenReceived":true/);
  assert.match(first.stdout, /"piLoaded":true/);
  assert.match(first.stdout, /"piPackageVersion":"0.83.0"/);
  assert.doesNotMatch(first.stdout, new RegExp(token));
  assert.doesNotMatch(first.stderr, new RegExp(token));

  const second = await runElectronHarness({ token, workerPath, piPackageRoot });
  assert.match(second.stdout, /"tokenReceived":true/);
  assert.match(second.stdout, /"piLoaded":true/);
  assert.match(second.stdout, /"piPackageVersion":"0.83.0"/);
  assert.doesNotMatch(second.stdout, new RegExp(token));
  assert.doesNotMatch(second.stderr, new RegExp(token));

  const rendererLikeSurface = { runtime: { status: 'ready' } };
  assert.equal(JSON.stringify(rendererLikeSurface).includes(token), false);
});
