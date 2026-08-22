'use strict';

// Phase D contract test for the pinned @earendil-works/pi-coding-agent native
// tool factories. It exercises the REAL installed SDK only: no node_modules
// edits, no SDK mocking, no regex-only shortcuts. Custom `operations` objects
// are the SDK's own public injection seam — recording implementations of that
// seam are contract evidence, not mocks of the SDK.
//
// The single most important capture: createGrepToolDefinition MUST be proven
// to spawn local ripgrep even when custom GrepOperations are injected, which
// blocks the grep factory from production wiring.

const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const { existsSync } = require('node:fs');
const { mkdtemp, mkdir, readFile, rm, writeFile } = require('node:fs/promises');
const { tmpdir } = require('node:os');
const path = require('node:path');
const test = require('node:test');

// Keep the probe hermetic: if rg/fd are missing, ensureTool must fail with
// its unavailable error instead of downloading binaries from the network.
// The unavailable branch is itself seam evidence.
process.env.PI_OFFLINE = '1';

const sdkPromise = import('@earendil-works/pi-coding-agent');

const FACTORY_EXPORTS = [
  'createReadToolDefinition',
  'createWriteToolDefinition',
  'createEditToolDefinition',
  'createBashToolDefinition',
  'createGrepToolDefinition',
  'createFindToolDefinition',
  'createLsToolDefinition',
];

function sdkDistFile(relative) {
  return path.join(
    __dirname,
    '..',
    '..',
    'node_modules',
    '@earendil-works',
    'pi-coding-agent',
    'dist',
    relative,
  );
}

function toolAvailable(name) {
  try {
    const result = spawnSync(name, ['--version'], { stdio: 'pipe' });
    return !result.error;
  } catch {
    return false;
  }
}

// Windows resolves a virtual cwd by prepending the current drive and using
// backslashes (path.resolve('/virtual-ws', 'f') === 'C:\\virtual-ws\\f');
// assertions must accept every form of the same virtual absolute path.
function underVirtualRoot(root, candidate) {
  if (typeof candidate !== 'string') return false;
  const normalized = candidate.replace(/^[A-Za-z]:/, '').replace(/\\/g, '/');
  return normalized === root || normalized.startsWith(`${root}/`);
}

function parameterProperties(schema) {
  assert.ok(schema && typeof schema === 'object');
  assert.equal(schema.type, 'object');
  return Object.keys(schema.properties).sort();
}

test('the pinned SDK is exactly 0.83.0 and exports all seven factories as functions', async () => {
  const packageJson = JSON.parse(await readFile(sdkDistFile('../package.json'), 'utf8'));
  assert.equal(packageJson.name, '@earendil-works/pi-coding-agent');
  assert.equal(packageJson.version, '0.83.0');
  const sdk = await sdkPromise;
  for (const name of FACTORY_EXPORTS) {
    assert.equal(typeof sdk[name], 'function', `${name} must be a function export`);
  }
});

test('native definitions expose the exact model-facing names, labels, and schemas', async () => {
  const sdk = await sdkPromise;
  const cases = [
    [sdk.createReadToolDefinition, 'read', ['limit', 'offset', 'path']],
    [sdk.createWriteToolDefinition, 'write', ['content', 'path']],
    [sdk.createEditToolDefinition, 'edit', ['edits', 'path']],
    [sdk.createBashToolDefinition, 'bash', ['command', 'timeout']],
    [sdk.createGrepToolDefinition, 'grep', ['context', 'glob', 'ignoreCase', 'limit', 'literal', 'path', 'pattern']],
    [sdk.createFindToolDefinition, 'find', ['limit', 'path', 'pattern']],
    [sdk.createLsToolDefinition, 'ls', ['limit', 'path']],
  ];
  for (const [factory, expectedName, expectedProperties] of cases) {
    const definition = factory('/virtual-contract');
    assert.equal(definition.name, expectedName);
    assert.equal(typeof definition.label, 'string');
    assert.ok(definition.label.length > 0, `${expectedName} label`);
    assert.equal(typeof definition.description, 'string');
    assert.ok(definition.description.length > 0, `${expectedName} description`);
    assert.deepEqual(parameterProperties(definition.parameters), expectedProperties);
    assert.equal(typeof definition.execute, 'function', `${expectedName} execute`);
  }
  const editItems = sdk.createEditToolDefinition('/virtual-contract').parameters.properties.edits;
  assert.equal(editItems.type, 'array');
  assert.deepEqual(
    Object.keys(editItems.items.properties).sort(),
    ['newText', 'oldText'],
  );
});

test('read delegates fully to custom operations with native offset, limit, and truncation', async () => {
  const sdk = await sdkPromise;
  const root = '/virtual-read-ws';
  assert.equal(existsSync(root), false, 'virtual root must not exist on the local disk');
  const calls = { access: [], readFile: [] };
  const lines = Array.from({ length: 3000 }, (_unused, index) => `MARKER_${index + 1}_END`);
  const definition = sdk.createReadToolDefinition(root, {
    operations: {
      access: (absolutePath) => { calls.access.push(absolutePath); },
      readFile: (absolutePath) => {
        calls.readFile.push(absolutePath);
        return Promise.resolve(Buffer.from(`${lines.join('\n')}\n`, 'utf8'));
      },
    },
  });

  const windowed = await definition.execute('call-1', { path: 'file.txt', offset: 10, limit: 5 });
  assert.equal(calls.access.length, 1);
  assert.ok(underVirtualRoot(root, calls.access[0]));
  assert.ok(calls.access[0].endsWith('file.txt'));
  assert.equal(calls.readFile.length, 1);
  const windowText = windowed.content[0].text;
  // offset is 1-indexed and inclusive: offset=10, limit=5 shows lines 10-14.
  assert.match(windowText, /MARKER_10_END/);
  assert.match(windowText, /MARKER_14_END/);
  assert.doesNotMatch(windowText, /MARKER_9_END/);
  assert.doesNotMatch(windowText, /MARKER_15_END/);
  assert.match(windowText, /\[\d+ more lines in file\. Use offset=15 to continue\.\]/);

  const truncated = await definition.execute('call-2', { path: 'file.txt' });
  const truncationText = truncated.content[0].text;
  assert.match(truncationText, /MARKER_2000_END/);
  assert.doesNotMatch(truncationText, /MARKER_2001_END/);
  assert.match(truncationText, /Showing lines 1-2000 of 3001\. Use offset=2001 to continue\./);
  assert.equal(truncated.details.truncation.truncated, true);
  assert.equal(truncated.details.truncation.truncatedBy, 'lines');

  // Abort before start: no operations call may happen.
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(
    definition.execute('call-3', { path: 'file.txt' }, controller.signal),
    /Operation aborted/,
  );
  assert.equal(calls.access.length, 2);
});

test('ls delegates fully to custom operations with native sorting and entry limits', async () => {
  const sdk = await sdkPromise;
  const root = '/virtual-ls-ws';
  assert.equal(existsSync(root), false, 'virtual root must not exist on the local disk');
  const directories = new Set(['Beta/']);
  const calls = { exists: [], stat: [], readdir: [] };
  const definition = sdk.createLsToolDefinition(root, {
    operations: {
      exists: (absolutePath) => { calls.exists.push(absolutePath); return true; },
      stat: (absolutePath) => {
        calls.stat.push(absolutePath);
        const normalized = absolutePath.replace(/^[A-Za-z]:/, '').replace(/\\/g, '/');
        const isDirectory = normalized === root || normalized.endsWith('/Beta');
        return { isDirectory: () => isDirectory };
      },
      readdir: (absolutePath) => {
        calls.readdir.push(absolutePath);
        return ['zeta.txt', 'Beta', 'alpha.txt', 'extra.txt'];
      },
    },
  });

  const limited = await definition.execute('call-1', { limit: 2 });
  assert.equal(calls.exists.length, 1);
  assert.ok(underVirtualRoot(root, calls.readdir[0]));
  const text = limited.content[0].text;
  assert.match(text, /^Beta\/$/m);
  assert.match(text, /^alpha\.txt$/m);
  assert.doesNotMatch(text, /zeta\.txt/);
  assert.equal(limited.details.entryLimitReached, 2);
  assert.match(text, /2 entries limit reached\. Use limit=4 for more/);

  const notDirectory = sdk.createLsToolDefinition(root, {
    operations: {
      exists: () => true,
      stat: () => ({ isDirectory: () => false }),
      readdir: () => [],
    },
  });
  await assert.rejects(notDirectory.execute('call-2', {}), /Not a directory/);

  const missing = sdk.createLsToolDefinition(root, {
    operations: { exists: () => false, stat: () => ({ isDirectory: () => true }), readdir: () => [] },
  });
  await assert.rejects(missing.execute('call-3', {}), /Path not found/);
});

test('find delegates fully through custom glob and never touches fd when glob is injected', async () => {
  const sdk = await sdkPromise;
  const root = '/virtual-find-ws';
  assert.equal(existsSync(root), false, 'virtual root must not exist on the local disk');
  const calls = { exists: [], glob: [] };
  const definition = sdk.createFindToolDefinition(root, {
    operations: {
      exists: (absolutePath) => { calls.exists.push(absolutePath); return true; },
      glob: (pattern, searchPath, options) => {
        calls.glob.push({ pattern, searchPath, options });
        return [
          `${root}/src/one.ts`,
          `${root}/src/deep/two.ts`,
        ];
      },
    },
  });

  const result = await definition.execute('call-1', { pattern: '**/*.ts' });
  assert.ok(calls.glob.length >= 1);
  const globCall = calls.glob[0];
  assert.equal(globCall.pattern, '**/*.ts');
  assert.ok(underVirtualRoot(root, globCall.searchPath));
  assert.deepEqual(globCall.options.ignore, ['**/node_modules/**', '**/.git/**']);
  const text = result.content[0].text;
  assert.match(text, /src\/one\.ts/);
  assert.match(text, /src\/deep\/two\.ts/);
  assert.doesNotMatch(text, /node_modules/);

  const bounded = sdk.createFindToolDefinition(root, {
    operations: {
      exists: () => true,
      glob: (_pattern, _searchPath, options) => {
        assert.ok(options.limit >= 1);
        return Array.from({ length: options.limit }, (_unused, index) => `${root}/hit-${index}.ts`);
      },
    },
  });
  const limited = await bounded.execute('call-2', { pattern: '**/*.ts', limit: 3 });
  assert.equal(limited.details.resultLimitReached, 3);
  assert.match(limited.content[0].text, /3 results limit reached/);
});

test('write delegates fully to custom operations including recursive mkdir', async () => {
  const sdk = await sdkPromise;
  const root = '/virtual-write-ws';
  assert.equal(existsSync(root), false, 'virtual root must not exist on the local disk');
  const calls = { mkdir: [], writeFile: [] };
  const definition = sdk.createWriteToolDefinition(root, {
    operations: {
      mkdir: (dir) => { calls.mkdir.push(dir); },
      writeFile: (absolutePath, content) => { calls.writeFile.push({ absolutePath, content }); },
    },
  });

  const result = await definition.execute('call-1', {
    path: 'deep/dir/file.txt',
    content: 'written-by-contract\n',
  });
  assert.equal(calls.writeFile.length, 1);
  assert.ok(calls.writeFile[0].absolutePath.endsWith('file.txt'));
  assert.ok(underVirtualRoot(root, calls.writeFile[0].absolutePath));
  assert.equal(calls.writeFile[0].content, 'written-by-contract\n');
  assert.ok(calls.mkdir.length >= 1, 'nested parents must be created through the mkdir seam');
  assert.ok(calls.mkdir.every((dir) => underVirtualRoot(root, dir) || dir === root));
  assert.match(result.content[0].text, /deep\/dir\/file\.txt/);
});

test('edit delegates fully to custom operations and owns diff, patch, and firstChangedLine', async () => {
  const sdk = await sdkPromise;
  const root = '/virtual-edit-ws';
  assert.equal(existsSync(root), false, 'virtual root must not exist on the local disk');
  const calls = { access: [], readFile: [], writeFile: [] };
  const original = 'L1\nL2\nL3\nL4\nL5\n';
  const definition = sdk.createEditToolDefinition(root, {
    operations: {
      access: (absolutePath) => { calls.access.push(absolutePath); },
      readFile: (absolutePath) => {
        calls.readFile.push(absolutePath);
        return Promise.resolve(Buffer.from(original, 'utf8'));
      },
      writeFile: (absolutePath, content) => { calls.writeFile.push({ absolutePath, content }); },
    },
  });

  const result = await definition.execute('call-1', {
    path: 'file.txt',
    edits: [
      { oldText: 'L2', newText: 'L2-EDITED' },
      { oldText: 'L4', newText: 'L4-EDITED' },
    ],
  });
  assert.equal(calls.access.length, 1);
  assert.ok(underVirtualRoot(root, calls.access[0]));
  assert.equal(calls.writeFile.length, 1);
  assert.equal(calls.writeFile[0].content, 'L1\nL2-EDITED\nL3\nL4-EDITED\nL5\n');
  assert.equal(typeof result.details.diff, 'string');
  assert.ok(result.details.diff.length > 0);
  assert.match(result.details.patch, /-L2/);
  assert.match(result.details.patch, /\+L2-EDITED/);
  assert.equal(result.details.firstChangedLine, 2);

  await assert.rejects(
    definition.execute('call-2', {
      path: 'file.txt',
      edits: [{ oldText: 'NOT-PRESENT', newText: 'x' }],
    }),
    Error,
  );

  const unreadable = sdk.createEditToolDefinition(root, {
    operations: {
      access: () => { throw Object.assign(new Error('missing'), { code: 'ENOENT' }); },
      readFile: () => Promise.resolve(Buffer.from('', 'utf8')),
      writeFile: () => {},
    },
  });
  await assert.rejects(
    unreadable.execute('call-3', { path: 'gone.txt', edits: [{ oldText: 'a', newText: 'b' }] }),
    /Could not edit file/,
  );
});

test('bash delegates fully to custom exec with command, cwd, timeout, stream updates, and exit codes', async () => {
  const sdk = await sdkPromise;
  const root = '/virtual-bash-ws';
  assert.equal(existsSync(root), false, 'virtual root must not exist on the local disk');
  const calls = { exec: [] };
  const updates = [];
  const SESSION_ENV_KEYS = ['PI_SESSION_ID', 'PI_SESSION_FILE', 'PI_PROVIDER', 'PI_MODEL', 'PI_REASONING_LEVEL'];
  const definition = sdk.createBashToolDefinition(root, {
    exposeSessionEnvironment: false,
    operations: {
      exec: (command, cwd, options) => {
        calls.exec.push({ command, cwd, timeout: options.timeout, hasSignal: Boolean(options.signal), sessionEnvKeys: Object.keys(options.env || {}).filter((key) => SESSION_ENV_KEYS.includes(key)) });
        options.onData(Buffer.from('stream-one\n'));
        options.onData(Buffer.from('stream-two\n'));
        return Promise.resolve({ exitCode: 0 });
      },
    },
  });

  const result = await definition.execute('call-1', { command: 'echo contract', timeout: 30 }, undefined, (update) => updates.push(update));
  assert.equal(calls.exec.length, 1);
  assert.equal(calls.exec[0].command, 'echo contract');
  assert.equal(calls.exec[0].timeout, 30);
  assert.ok(underVirtualRoot(root, calls.exec[0].cwd) || calls.exec[0].cwd === root);
  assert.equal(calls.exec[0].hasSignal, false);
  assert.deepEqual(calls.exec[0].sessionEnvKeys, [],
    'exposeSessionEnvironment:false must not leak PI_* session facts');
  assert.match(result.content[0].text, /stream-one/);
  assert.match(result.content[0].text, /stream-two/);
  assert.ok(updates.length >= 1, 'bash must surface throttled onUpdate snapshots');
  assert.deepEqual(updates[0].content, [], 'first update is the explicit empty start marker');

  const failing = sdk.createBashToolDefinition(root, {
    exposeSessionEnvironment: false,
    operations: {
      exec: (command, _cwd, options) => {
        options.onData(Buffer.from('partial failure output\n'));
        return Promise.resolve({ exitCode: 3 });
      },
    },
  });
  await assert.rejects(
    failing.execute('call-2', { command: 'exit 3' }),
    (error) => {
      assert.match(error.message, /partial failure output/);
      assert.match(error.message, /Command exited with code 3/);
      return true;
    },
  );

  const timing = sdk.createBashToolDefinition(root, {
    exposeSessionEnvironment: false,
    operations: {
      exec: (_command, _cwd, options) => {
        options.onData(Buffer.from('slow\n'));
        throw new Error('timeout:30');
      },
    },
  });
  await assert.rejects(timing.execute('call-3', { command: 'sleep 60' }), /Command timed out after 30 seconds/);

  const controller = new AbortController();
  const aborting = sdk.createBashToolDefinition(root, {
    exposeSessionEnvironment: false,
    operations: {
      exec: (_command, _cwd, options) => new Promise((_resolve, reject) => {
        options.signal?.addEventListener('abort', () => reject(new Error('aborted')), { once: true });
      }),
    },
  });
  const pendingAbort = assert.rejects(aborting.execute('call-4', { command: 'hang' }, controller.signal), /Command aborted/);
  controller.abort();
  await pendingAbort;
});

test('grep BLOCKED: it spawns local ripgrep for matching even when custom GrepOperations are injected', async () => {
  const sdk = await sdkPromise;
  const rgAvailable = toolAvailable('rg');
  const root = await mkdtemp(path.join(tmpdir(), 'pi-grep-contract-'));
  try {
    const diskNeedle = 'CONTRACT-DISK-ONLY-NEEDLE-9f1a';
    const opsNeedle = 'CONTRACT-OPS-ONLY-NEEDLE-2b7c';
    await mkdir(path.join(root, 'pkg'), { recursive: true });
    await writeFile(path.join(root, 'pkg', 'disk.txt'), `${diskNeedle}\n`, 'utf8');

    const opsCalls = { isDirectory: [], readFile: [] };
    const definition = sdk.createGrepToolDefinition(root, {
      operations: {
        isDirectory: (absolutePath) => { opsCalls.isDirectory.push(absolutePath); return true; },
        readFile: (absolutePath) => {
          opsCalls.readFile.push(absolutePath);
          return `${opsNeedle}\n`;
        },
      },
    });

    if (rgAvailable) {
      // The disk needle is matched even though custom operations return a
      // DIFFERENT virtual content model: matching ran locally via rg against
      // the real filesystem, and the operations seam only served context-line
      // reads for the match that rg already produced.
      const diskMatch = await definition.execute('call-1', { pattern: diskNeedle });
      assert.match(diskMatch.content[0].text, new RegExp(diskNeedle));
      assert.match(diskMatch.content[0].text, /pkg\/disk\.txt/);

      // The operations-provided content is invisible to matching: no rg hit
      // can ever come from the custom readFile model.
      const opsMatch = await definition.execute('call-2', { pattern: opsNeedle });
      assert.doesNotMatch(opsMatch.content[0].text, new RegExp(opsNeedle));

      // Corroboration (secondary to the behavior above): the shipped source
      // resolves rg via ensureTool with download enabled before any
      // operations call, and never delegates the search itself.
      const source = await readFile(sdkDistFile('core/tools/grep.js'), 'utf8');
      assert.match(source, /ensureTool\("rg",\s*true\)/);
      assert.match(source, /spawn\(rgPath/);
      assert.match(source, /const ops = customOps \?\? defaultGrepOperations/);
    } else {
      // Hermetic branch (PI_OFFLINE=1): grep cannot run at all without a
      // local/downloaded rg binary. The error itself proves the seam: the
      // factory resolves rg through ensureTool before delegating anything.
      await assert.rejects(
        definition.execute('call-1', { pattern: diskNeedle }),
        /ripgrep \(rg\) is not available and could not be downloaded/,
      );
    }
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('find without custom glob and bash without custom exec prove why delegation is mandatory', async () => {
  const sdk = await sdkPromise;
  const root = await mkdtemp(path.join(tmpdir(), 'pi-default-ops-'));
  try {
    await writeFile(path.join(root, 'default-ops-proof.txt'), 'x', 'utf8');

    // Default find runs the local fd binary (when present) against the real
    // filesystem. With PI_OFFLINE=1 and fd missing it fails closed on the
    // ensureTool seam instead. Either outcome documents the default path.
    const defaultFind = sdk.createFindToolDefinition(root);
    if (toolAvailable('fd')) {
      const found = await defaultFind.execute('call-1', { pattern: 'default-ops-proof.txt' });
      assert.match(found.content[0].text, /default-ops-proof\.txt/);
    } else {
      await assert.rejects(defaultFind.execute('call-1', { pattern: '*.txt' }), /fd is not available/);
    }

    // Default bash runs a real local shell in the real working directory.
    const defaultBash = sdk.createBashToolDefinition(root);
    const shellRun = await defaultBash.execute('call-2', { command: 'echo default-bash-shell-proof' });
    assert.match(shellRun.content[0].text, /default-bash-shell-proof/);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('source seam scan: operations injection exists for all seven and the local backends stay reachable', async () => {
  // Corroborating static evidence for the behavioral tests above. The scan
  // documents WHERE the local backend lives per family; the behavioral tests
  // prove which paths custom operations actually cover.
  const expectations = [
    ['core/tools/read.js', /const ops = options\?\.operations \?\? defaultReadOperations/, null, null],
    ['core/tools/ls.js', /const ops = options\?\.operations \?\? defaultLsOperations/, null, null],
    ['core/tools/find.js', /const ops = customOps \?\? defaultFindOperations/, /ensureTool\("fd",\s*true\)/, /spawn\(fdPath/],
    ['core/tools/grep.js', /const ops = customOps \?\? defaultGrepOperations/, /ensureTool\("rg",\s*true\)/, /spawn\(rgPath/],
    ['core/tools/write.js', /const ops = options\?\.operations \?\? defaultWriteOperations/, null, null],
    ['core/tools/edit.js', /const ops = options\?\.operations \?\? defaultEditOperations/, null, null],
    ['core/tools/bash.js', /options\?\.operations \?\? createLocalBashOperations/, /export function createLocalBashOperations/, null],
  ];
  for (const [file, seam, localTool, spawnPattern] of expectations) {
    const source = await readFile(sdkDistFile(file), 'utf8');
    assert.match(source, seam, `${file} must keep the operations injection seam`);
    if (localTool) assert.match(source, localTool, `${file} local backend marker`);
    if (spawnPattern) assert.match(source, spawnPattern, `${file} local spawn marker`);
  }
  // GrepOperations has no search seam at all: the interface only covers
  // isDirectory and readFile context reads.
  const grepTypes = await readFile(sdkDistFile('core/tools/grep.d.ts'), 'utf8');
  assert.match(grepTypes, /export interface GrepOperations[\s\S]*?isDirectory[\s\S]*?readFile[\s\S]*?\}/);
  assert.doesNotMatch(grepTypes, /search\s*:/);
});
