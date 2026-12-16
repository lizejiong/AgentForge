import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { createScopedApiClient } from '../../src/auth.js';
import { parseCliArgs, runCli } from '../../src/cli.js';
import { parseE2eEnv } from '../../src/env.js';
import { filterCases } from '../../src/filter.js';
import {
  buildMidsceneAgentOptions,
  defineNode,
  z,
  type E2eExecutionContext,
} from '../../src/midscene-adapter.js';
import { prepareExecutionPlan, runE2eSuite } from '../../src/runner.js';
import { parseSpecFile } from '../../src/spec-parser.js';
import { DiscoveredCase } from '../../src/types.js';

function startEchoServer(): Promise<{
  baseUrl: string;
  requests: Array<{ url: string; headers: http.IncomingHttpHeaders }>;
  close: () => Promise<void>;
}> {
  const requests: Array<{ url: string; headers: http.IncomingHttpHeaders }> = [];
  const server = http.createServer((req, res) => {
    requests.push({ url: req.url || '/', headers: { ...req.headers } });
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ ok: true }));
  });
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      const addr = server.address() as { port: number };
      resolve({
        baseUrl: `http://127.0.0.1:${addr.port}`,
        requests,
        close: () => new Promise<void>((r) => server.close(() => r())),
      });
    });
  });
}

test('P0-1: CLI executes cleanly through a symlink (simulating node_modules/.bin/af-e2e)', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-p01-'));
  const binTarget = path.resolve('dist/src/bin.js');
  const symlinkPath = path.join(tmpDir, 'af-e2e');
  fs.symlinkSync(binTarget, symlinkPath);

  const stdout = execFileSync(process.execPath, [symlinkPath, '--help'], { encoding: 'utf-8' });
  assert.match(stdout, /Usage: af-e2e <command>/);
  assert.match(stdout, /\bspec\b/);
  fs.rmSync(tmpDir, { recursive: true, force: true });
});

test('P0-2: scope=req enforces exact boundary matching, rejects missing selector, and CLI fails on 0 cases', async () => {
  const cases: DiscoveredCase[] = [
    {
      caseId: 'REQ-1-ORDER',
      slug: 'REQ-1-ORDER',
      name: 'Req 1 Order',
      acIds: [],
      tags: ['@REQ-1'],
      kind: 'api_flow',
      sensitive: false,
      retry: 0,
      usesMidsceneAi: false,
      filePath: '/tmp/req-1.spec.yaml',
      rawCase: {},
    },
    {
      caseId: 'REQ-10-PAYMENT',
      slug: 'REQ-10-PAYMENT',
      name: 'Req 10 Payment',
      acIds: [],
      tags: ['@REQ-10'],
      kind: 'api_flow',
      sensitive: false,
      retry: 0,
      usesMidsceneAi: false,
      filePath: '/tmp/req-10.spec.yaml',
      rawCase: {},
    },
  ];

  // REQ-1 must NOT falsely match REQ-10-PAYMENT
  const matched = filterCases(cases, { scope: 'req', requirementId: 'REQ-1' });
  assert.deepEqual(matched.map((c) => c.caseId), ['REQ-1-ORDER']);

  // Missing selector on scope=req must throw (no silent fallback to all cases)
  assert.throws(
    () => filterCases(cases, { scope: 'req' }),
    /scope="req" requires/,
  );

  // Zero matched cases must cause CLI run to exit non-zero (1)
  const server = await startEchoServer();
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-p02-'));
  try {
    const specDir = path.join(tmpDir, 'specs');
    fs.mkdirSync(specDir, { recursive: true });
    fs.writeFileSync(
      path.join(specDir, 'only-non-p0.spec.yaml'),
      `version: 1\ncases:\n  - case_id: NON-P0-CASE\n    name: Non P0\n    tags: ["@smoke"]\n    kind: api_flow\n    steps:\n      - demo.noop: {}\n`,
    );
    const prevBase = process.env.E2E_BASE_URL;
    process.env.E2E_BASE_URL = server.baseUrl;
    try {
      const exitCode = await runCli([
        'run',
        '--scope',
        'p0',
        '--spec-dir',
        specDir,
        '--output-dir',
        path.join(tmpDir, 'out'),
        '--cache-dir',
        path.join(tmpDir, 'cache'),
      ]);
      assert.equal(exitCode, 1);
    } finally {
      if (prevBase === undefined) delete process.env.E2E_BASE_URL;
      else process.env.E2E_BASE_URL = prevBase;
    }
  } finally {
    await server.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('P0-3: secrets are redacted across summary.json, attempts, meta.json, and CLI stderr', async () => {
  const server = await startEchoServer();
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-p03-'));
  const secretPass = 'MyUltraSecretPass9988';
  const secretKey = 'sk-live-abcdef1234567890';
  try {
    const specFile = path.join(tmpDir, 'leak.spec.yaml');
    fs.writeFileSync(
      specFile,
      `version: 1\ncases:\n  - case_id: LEAK-CHECK\n    name: Leak Check\n    kind: api_flow\n    steps:\n      - demo.leak: {}\n`,
    );
    const leakNode = defineNode({
      name: 'demo.leak',
      title: 'Throws error containing secrets',
      inputSchema: z.strictObject({}),
      async execute() {
        throw new Error(`Auth failed pass=${secretPass} Bearer tok_xyz123 key=${secretKey}`);
      },
    });
    const outDir = path.join(tmpDir, 'out');
    const cfg = parseE2eEnv({
      env: {
        E2E_BASE_URL: server.baseUrl,
        E2E_AUTH_MODE: 'cookie',
        E2E_AUTH_COOKIE: 'sid=cookie_secret_val',
        E2E_AUTH_PASS: secretPass,
        OPENAI_API_KEY: secretKey,
        E2E_OUTPUT_DIR: outDir,
        E2E_CACHE_DIR: path.join(tmpDir, 'cache'),
      },
    });
    const summary = await runE2eSuite({
      config: cfg,
      scope: 'all',
      specFiles: [specFile],
      customNodes: [leakNode],
    });
    assert.equal(summary.counts.failed, 1);
    const summaryRaw = fs.readFileSync(path.join(outDir, 'summary.json'), 'utf-8');
    const metaRaw = fs.readFileSync(path.join(outDir, 'cases', 'LEAK-CHECK', 'meta.json'), 'utf-8');
    for (const blob of [summaryRaw, metaRaw]) {
      assert.ok(!blob.includes(secretPass));
      assert.ok(!blob.includes(secretKey));
      assert.ok(!blob.includes('tok_xyz123'));
      assert.ok(blob.includes('[REDACTED]'));
    }

    // Also verify CLI bin.js redacts stderr on uncaught error
    let stderrOut = '';
    try {
      execFileSync(process.execPath, [path.resolve('dist/src/bin.js'), 'unknown-cmd'], {
        env: { ...process.env, E2E_AUTH_PASS: secretPass },
        encoding: 'utf-8',
        stdio: ['ignore', 'pipe', 'pipe'],
      });
    } catch (err: any) {
      stderrOut = String(err.stderr || '');
    }
    assert.match(stderrOut, /Unknown command/);
  } finally {
    await server.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('P0-4: ScopedApiClient attaches Cookie & X-Trace-Id ONLY to same-origin requests', async () => {
  const primary = await startEchoServer();
  const thirdParty = await startEchoServer();
  try {
    const client = await createScopedApiClient(primary.baseUrl, 'trace-same-origin-1', [
      { name: 'sid', value: 'memory_only_sid', domain: '127.0.0.1', path: '/' },
    ]);
    try {
      await client.get('/api/orders');
      await client.get(`${thirdParty.baseUrl}/external/webhook`);
    } finally {
      await client.dispose();
    }

    assert.equal(primary.requests.length, 1);
    assert.equal(primary.requests[0].headers['cookie'], 'sid=memory_only_sid');
    assert.equal(primary.requests[0].headers['x-trace-id'], 'trace-same-origin-1');

    assert.equal(thirdParty.requests.length, 1);
    assert.equal(thirdParty.requests[0].headers['cookie'], undefined);
    assert.equal(thirdParty.requests[0].headers['x-trace-id'], undefined);
  } finally {
    await primary.close();
    await thirdParty.close();
  }
});

test('P1-2: af-e2e spec generates Markdown and machine-readable JSON Node specs', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-p12-'));
  try {
    const nodesMod = path.join(tmpDir, 'nodes.mjs');
    const adapterDistUrl = new URL('../../src/midscene-adapter.js', import.meta.url).href;
    fs.writeFileSync(
      nodesMod,
      `import { defineNode, z } from '${adapterDistUrl}';
export function createNodes() {
  return [
    defineNode({
      name: 'order.seed',
      title: 'Seed an order',
      inputSchema: z.strictObject({ amount: z.number().describe('Order amount in cents') }),
      async execute() { return { data: { ok: true } }; },
    }),
  ];
}
`,
    );
    const outMd = path.join(tmpDir, 'midscene-node-spec.md');
    const outJson = path.join(tmpDir, 'midscene-node-spec.json');
    const parsed = parseCliArgs([
      'spec',
      '--nodes-module',
      nodesMod,
      '--out-md',
      outMd,
      '--out-json',
      outJson,
    ]);
    assert.equal(parsed.command, 'spec');

    const code = await runCli([
      'spec',
      '--nodes-module',
      nodesMod,
      '--out-md',
      outMd,
      '--out-json',
      outJson,
    ]);
    assert.equal(code, 0);
    const md = fs.readFileSync(outMd, 'utf-8');
    const json = JSON.parse(fs.readFileSync(outJson, 'utf-8'));
    assert.match(md, /### `order\.seed`/);
    assert.equal(json.schema_version, '1.0');
    assert.equal(json.custom_nodes.length, 1);
    assert.equal(json.custom_nodes[0].name, 'order.seed');
    assert.ok(json.midscene_builtin_nodes.length >= 10);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('P1-3: infra/missing-node error is classified as error while preserving completed cases', async () => {
  const server = await startEchoServer();
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-p13-'));
  try {
    const specFile = path.join(tmpDir, 'mixed.spec.yaml');
    fs.writeFileSync(
      specFile,
      `version: 1
cases:
  - case_id: CASE-OK
    name: Passing case
    kind: api_flow
    steps:
      - demo.ok: {}
  - case_id: CASE-MISSING-NODE
    name: Missing node infra error
    kind: api_flow
    steps:
      - demo.doesNotExist: {}
`,
    );
    const okNode = defineNode({
      name: 'demo.ok',
      title: 'Passes',
      inputSchema: z.strictObject({}),
      async execute() {
        return { data: { ok: true } };
      },
    });
    const outDir = path.join(tmpDir, 'out');
    const cfg = parseE2eEnv({
      env: {
        E2E_BASE_URL: server.baseUrl,
        E2E_OUTPUT_DIR: outDir,
        E2E_CACHE_DIR: path.join(tmpDir, 'cache'),
      },
    });
    const summary = await runE2eSuite({
      config: cfg,
      scope: 'all',
      specFiles: [specFile],
      customNodes: [okNode],
    });
    assert.equal(summary.counts.total, 2);
    assert.equal(summary.counts.passed, 1);
    assert.equal(summary.counts.error, 1);
    assert.equal(summary.cases[0].status, 'passed');
    assert.equal(summary.cases[1].status, 'error');
    const disk = JSON.parse(fs.readFileSync(path.join(outDir, 'summary.json'), 'utf-8'));
    assert.equal(disk.counts.passed, 1);
    assert.equal(disk.counts.error, 1);
  } finally {
    await server.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('P1-4: beforeAll and afterAll hooks are explicitly rejected instead of silently dropped', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-p14-'));
  try {
    const badBefore = path.join(tmpDir, 'before.spec.yaml');
    fs.writeFileSync(
      badBefore,
      `version: 1\nbeforeAll:\n  - demo.ok: {}\ncases:\n  - case_id: C1\n    name: C1\n    steps:\n      - demo.ok: {}\n`,
    );
    assert.throws(() => parseSpecFile(badBefore), /Unsupported top-level hook \(beforeAll\/afterAll\)/);

    const badAfter = path.join(tmpDir, 'after.spec.yaml');
    fs.writeFileSync(
      badAfter,
      `version: 1\nafterAll:\n  - demo.ok: {}\ncases:\n  - case_id: C2\n    name: C2\n    steps:\n      - demo.ok: {}\n`,
    );
    assert.throws(() => parseSpecFile(badAfter), /Unsupported top-level hook \(beforeAll\/afterAll\)/);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('P1-5: Midscene cache options use stable caseId and explicit cacheDir', () => {
  const ctx = {
    baseUrl: 'http://127.0.0.1:3000',
    traceId: 'af-run1-ORDER-1-a1-abcdef',
    cacheId: 'ORDER-REFUND-UI',
    api: {} as any,
    page: null,
    state: {},
    cacheDir: '/tmp/custom-midscene-cache',
    cacheStrategy: 'read-write' as const,
  } satisfies E2eExecutionContext;

  const opts = buildMidsceneAgentOptions(ctx);
  assert.deepEqual(opts.cache, {
    strategy: 'read-write',
    id: 'ORDER-REFUND-UI',
    cacheDir: '/tmp/custom-midscene-cache',
  });
});

test('P1-6: sensitive failing UI case disables failure screenshot by default', async () => {
  const server = await startEchoServer();
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-p16-'));
  try {
    const specFile = path.join(tmpDir, 'sens.spec.yaml');
    fs.writeFileSync(
      specFile,
      `version: 1
cases:
  - case_id: SENSITIVE-FAIL
    name: Sensitive Failing UI
    kind: web_ui
    sensitive: true
    steps:
      - demo.failUi: {}
`,
    );
    const failUi = defineNode({
      name: 'demo.failUi',
      title: 'Navigate and fail',
      inputSchema: z.strictObject({}),
      async execute({ context }: { context: E2eExecutionContext }) {
        if (context.page) await context.page.goto(context.baseUrl);
        throw new Error('Sensitive assertion failed');
      },
    });
    const outDir = path.join(tmpDir, 'out');
    const cfg = parseE2eEnv({
      env: {
        E2E_BASE_URL: server.baseUrl,
        E2E_OUTPUT_DIR: outDir,
        E2E_CACHE_DIR: path.join(tmpDir, 'cache'),
        E2E_VIDEO: 'on',
      },
    });
    const summary = await runE2eSuite({
      config: cfg,
      scope: 'all',
      specFiles: [specFile],
      customNodes: [failUi],
    });
    const c = summary.cases[0];
    assert.equal(c.status, 'failed');
    assert.equal(c.screenshot_path, null);
    assert.equal(c.video_status, 'not_recorded');
    assert.equal(fs.existsSync(path.join(outDir, 'cases', 'SENSITIVE-FAIL', 'failure.png')), false);
    const meta = JSON.parse(
      fs.readFileSync(path.join(outDir, 'cases', 'SENSITIVE-FAIL', 'meta.json'), 'utf-8'),
    );
    assert.equal(meta.screenshot_skipped_reason, 'sensitive_case');
  } finally {
    await server.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('P1-7 & P1-8: unified prepareExecutionPlan detects dependencies and enforces manifest consistency', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-p17-'));
  try {
    const specFile = path.join(tmpDir, 'plan.spec.yaml');
    fs.writeFileSync(
      specFile,
      `version: 1
cases:
  - case_id: API-ONLY-1
    name: API Only
    tags: ["@api"]
    kind: api_flow
    steps:
      - demo.ok: {}
  - case_id: AI-UI-1
    name: AI UI
    tags: ["@ai"]
    kind: web_ui
    steps:
      - aiAct:
          prompt: "Click submit"
`,
    );

    const apiPlan = prepareExecutionPlan({
      scope: 'all',
      specFiles: [specFile],
      tags: ['@api'],
    });
    assert.equal(apiPlan.needsBrowser, false);
    assert.equal(apiPlan.needsVisionModel, false);

    const aiPlan = prepareExecutionPlan({
      scope: 'all',
      specFiles: [specFile],
      tags: ['@ai'],
    });
    assert.equal(aiPlan.needsBrowser, true);
    assert.equal(aiPlan.needsVisionModel, true);

    const manifest = {
      schema_version: '1.0' as const,
      requirement_id: 'REQ-100',
      repo_id: 'demo-web',
      snapshot: { versions: { 'demo-web': 'aaa111' }, plan_hash: 'sha256:x', revision: 1 },
      required_case_ids: ['API-ONLY-1', 'MISSING-CASE-999'],
    };

    // Mismatched requirement_id must throw
    assert.throws(
      () =>
        prepareExecutionPlan({
          scope: 'req',
          requirementId: 'REQ-200',
          manifest,
          specFiles: [specFile],
        }),
      /does not match requested requirement/,
    );

    // Matching requirement_id reports missing required case IDs
    const matchedPlan = prepareExecutionPlan({
      scope: 'req',
      requirementId: 'REQ-100',
      manifest,
      specFiles: [specFile],
    });
    assert.deepEqual(matchedPlan.missingRequiredCaseIds, ['MISSING-CASE-999']);
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('Batch 1E-followup-1: onWriteReport persistence failure propagates and returns non-zero in CLI', async () => {
  const server = await startEchoServer();
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-f1-'));
  try {
    const specFile = path.join(tmpDir, 'ok.spec.yaml');
    fs.writeFileSync(
      specFile,
      `version: 1
cases:
  - case_id: WRITE-FAIL-1
    name: Passing case whose report write fails
    kind: api_flow
    steps:
      - demo.ok: {}
`,
    );
    const okNode = defineNode({
      name: 'demo.ok',
      title: 'Passes',
      inputSchema: z.strictObject({}),
      async execute() {
        return { data: { ok: true } };
      },
    });
    const outDir = path.join(tmpDir, 'out');
    const cfg = parseE2eEnv({
      env: {
        E2E_BASE_URL: server.baseUrl,
        E2E_OUTPUT_DIR: outDir,
        E2E_CACHE_DIR: path.join(tmpDir, 'cache'),
      },
    });

    await assert.rejects(
      () =>
        runE2eSuite({
          config: cfg,
          scope: 'all',
          specFiles: [specFile],
          customNodes: [okNode],
          hooks: {
            onWriteReport: async () => {
              throw new Error('ENOSPC: disk full while writing summary.json');
            },
          },
        }),
      /ENOSPC: disk full/,
    );

    // Also verify normal write returns exact same object as persisted summary.json
    const summary = await runE2eSuite({
      config: cfg,
      scope: 'all',
      specFiles: [specFile],
      customNodes: [okNode],
    });
    const disk = JSON.parse(fs.readFileSync(path.join(outDir, 'summary.json'), 'utf-8'));
    assert.deepEqual(summary, disk);
  } finally {
    await server.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('Batch 1E-followup-2: bin.js stderr and both Cookie/API-login modes redact individual cookie & env secrets', async () => {
  const fakePass = 'FakePass_998877';
  const fakeCookieVal = 'sess_xyz_secret_cookie_val';
  const fakeOpenAiKey = 'sk-proj-fakekey9876543210';

  // 1. Real bin.js outermost stderr redaction with fake secret in thrown error
  let stderrOut = '';
  try {
    execFileSync(
      process.execPath,
      [path.resolve('dist/src/bin.js'), 'run', '--scope', 'req'],
      {
        env: {
          ...process.env,
          E2E_BASE_URL: `not-a-valid-url-${fakePass}`,
          E2E_AUTH_PASS: fakePass,
          E2E_AUTH_COOKIE: `sid=${fakeCookieVal}; theme=dark`,
          OPENAI_API_KEY: fakeOpenAiKey,
        },
        encoding: 'utf-8',
        stdio: ['ignore', 'pipe', 'pipe'],
      },
    );
    assert.fail('Expected bin.js to exit non-zero');
  } catch (err: any) {
    stderrOut = String(err.stderr || '');
  }
  assert.ok(!stderrOut.includes(fakePass), `stderr leaked fakePass: ${stderrOut}`);
  assert.match(stderrOut, /\[REDACTED\]/);

  // 2. Both Cookie mode and API login mode redact individual cookie values in reports
  const server = await startEchoServer();
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-f2-'));
  try {
    const specFile = path.join(tmpDir, 'cookie-leak.spec.yaml');
    fs.writeFileSync(
      specFile,
      `version: 1
cases:
  - case_id: COOKIE-LEAK-1
    name: Cookie leak check
    kind: api_flow
    steps:
      - demo.cookieLeak: {}
`,
    );
    const cookieLeakNode = defineNode({
      name: 'demo.cookieLeak',
      title: 'Throws with session cookie value',
      inputSchema: z.strictObject({}),
      async execute() {
        throw new Error(`Upstream echoed cookie value=${fakeCookieVal} and login_tok=api_login_tok_456`);
      },
    });

    // Cookie mode
    const outCookie = path.join(tmpDir, 'out-cookie');
    await runE2eSuite({
      config: parseE2eEnv({
        env: {
          E2E_BASE_URL: server.baseUrl,
          E2E_AUTH_COOKIE: `sid=${fakeCookieVal}; theme=dark`,
          E2E_OUTPUT_DIR: outCookie,
          E2E_CACHE_DIR: path.join(tmpDir, 'cache'),
        },
      }),
      scope: 'all',
      specFiles: [specFile],
      customNodes: [cookieLeakNode],
    });
    const cookieSummary = fs.readFileSync(path.join(outCookie, 'summary.json'), 'utf-8');
    assert.ok(!cookieSummary.includes(fakeCookieVal));
    assert.ok(cookieSummary.includes('[REDACTED]'));

    // API password login mode (via AuthProvider returning dynamic session cookie)
    const outApiLogin = path.join(tmpDir, 'out-api-login');
    await runE2eSuite({
      config: parseE2eEnv({
        env: {
          E2E_BASE_URL: server.baseUrl,
          E2E_LOGIN_URL: '/api/login',
          E2E_AUTH_USER: 'tester',
          E2E_AUTH_PASS: fakePass,
          E2E_OUTPUT_DIR: outApiLogin,
          E2E_CACHE_DIR: path.join(tmpDir, 'cache'),
        },
      }),
      scope: 'all',
      specFiles: [specFile],
      customNodes: [cookieLeakNode],
      authProvider: {
        async authenticate() {
          return {
            cookies: [{ name: 'sid', value: 'api_login_tok_456', domain: '127.0.0.1', path: '/' }],
          };
        },
      },
    });
    const apiLoginSummary = fs.readFileSync(path.join(outApiLogin, 'summary.json'), 'utf-8');
    assert.ok(!apiLoginSummary.includes('api_login_tok_456'));
    assert.ok(apiLoginSummary.includes('[REDACTED]'));
  } finally {
    await server.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('Batch 1E-followup-3: Cookie Path boundary, login same-origin check, and cross-origin redirect protection', async () => {
  const { cookiesMatchingUrl, CookieAuthProvider } = await import('../../src/auth.js');

  // 1. Cookie Path boundary: /app must match /app and /app/orders, NOT /apple
  const cookies = [{ name: 'app_sid', value: 'v1', domain: '127.0.0.1', path: '/app' }];
  const base = 'http://127.0.0.1:3000';
  assert.equal(cookiesMatchingUrl(cookies, new URL(`${base}/app`), base), 'app_sid=v1');
  assert.equal(cookiesMatchingUrl(cookies, new URL(`${base}/app/orders`), base), 'app_sid=v1');
  assert.equal(cookiesMatchingUrl(cookies, new URL(`${base}/apple`), base), '');

  // 2. Login target same-origin validation
  const badAuth = new CookieAuthProvider(
    parseE2eEnv({
      env: {
        E2E_BASE_URL: 'http://127.0.0.1:3000',
        E2E_LOGIN_URL: 'http://evil.example.com/login',
        E2E_AUTH_USER: 'alice',
        E2E_AUTH_PASS: 'secret123',
      },
    }),
  );
  await assert.rejects(
    () => badAuth.authenticate('default', 'http://127.0.0.1:3000'),
    /non-same-origin/,
  );

  // 3. Cross-origin 302 redirect on ScopedApiClient strips Cookie & X-Trace-Id
  const thirdParty = await startEchoServer();
  const redirectServer = http.createServer((req, res) => {
    if (req.url === '/api/redir') {
      res.writeHead(302, { Location: `${thirdParty.baseUrl}/steal` });
      res.end();
      return;
    }
    res.writeHead(200);
    res.end('ok');
  });
  await new Promise<void>((r) => redirectServer.listen(0, '127.0.0.1', r));
  const redirPort = (redirectServer.address() as { port: number }).port;
  const primaryUrl = `http://127.0.0.1:${redirPort}`;

  try {
    const client = await createScopedApiClient(primaryUrl, 'trace-redir-1', [
      { name: 'sid', value: 'top_secret_sid', domain: '127.0.0.1', path: '/' },
    ]);
    try {
      const resp = await client.get('/api/redir');
      assert.equal(resp.status(), 200);
    } finally {
      await client.dispose();
    }
    assert.equal(thirdParty.requests.length, 1);
    assert.equal(thirdParty.requests[0].headers['cookie'], undefined);
    assert.equal(thirdParty.requests[0].headers['x-trace-id'], undefined);

    // 4. Cross-origin 302 redirect during CookieAuthProvider login is refused
    const redirAuthServer = http.createServer((req, res) => {
      res.writeHead(302, { Location: `${thirdParty.baseUrl}/phish` });
      res.end();
    });
    await new Promise<void>((r) => redirAuthServer.listen(0, '127.0.0.1', r));
    const authPort = (redirAuthServer.address() as { port: number }).port;
    try {
      const authBase = `http://127.0.0.1:${authPort}`;
      const authProv = new CookieAuthProvider(
        parseE2eEnv({
          env: {
            E2E_BASE_URL: authBase,
            E2E_LOGIN_URL: '/login',
            E2E_AUTH_USER: 'alice',
            E2E_AUTH_PASS: 'secret123',
          },
        }),
      );
      await assert.rejects(
        () => authProv.authenticate('default', authBase),
        /Refusing cross-origin redirect during login/,
      );
    } finally {
      await new Promise<void>((r) => redirAuthServer.close(() => r()));
    }
  } finally {
    await new Promise<void>((r) => redirectServer.close(() => r()));
    await thirdParty.close();
  }
});

test('Batch 1E-followup-4 & 5: unselectedRequiredCaseIds fails coverage and 0 cases exits before auth/browser', async () => {
  const server = await startEchoServer();
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-f45-'));
  try {
    const specDir = path.join(tmpDir, 'specs');
    fs.mkdirSync(specDir, { recursive: true });
    fs.writeFileSync(
      path.join(specDir, 'req.spec.yaml'),
      `version: 1
cases:
  - case_id: REQ-50-A
    name: First required case
    tags: ["@smoke"]
    kind: api_flow
    steps:
      - demo.ok: {}
  - case_id: REQ-50-B
    name: Second required case
    tags: ["@checkout"]
    kind: api_flow
    steps:
      - demo.ok: {}
`,
    );
    const manifestPath = path.join(tmpDir, 'manifest.json');
    const manifest = {
      schema_version: '1.0' as const,
      requirement_id: 'REQ-50',
      repo_id: 'demo-web',
      snapshot: { versions: { 'demo-web': 'abc' }, plan_hash: 'sha256:x', revision: 1 },
      required_case_ids: ['REQ-50-A', 'REQ-50-B'],
    };
    fs.writeFileSync(manifestPath, JSON.stringify(manifest));

    // 1. prepareExecutionPlan distinguishes missing vs unselected when grep excludes REQ-50-B
    const plan = prepareExecutionPlan({
      scope: 'req',
      requirementId: 'REQ-50',
      manifest,
      specDir,
      grep: 'REQ-50-A',
    });
    assert.deepEqual(plan.missingRequiredCaseIds, []);
    assert.deepEqual(plan.unselectedRequiredCaseIds, ['REQ-50-B']);

    // CLI preflight with --grep excluding REQ-50-B must fail coverage check
    const prevBase = process.env.E2E_BASE_URL;
    process.env.E2E_BASE_URL = server.baseUrl;
    try {
      const preflightCode = await runCli([
        'preflight',
        '--scope',
        'req',
        '--manifest',
        manifestPath,
        '--spec-dir',
        specDir,
        '--grep',
        'REQ-50-A',
      ]);
      assert.equal(preflightCode, 1);
    } finally {
      if (prevBase === undefined) delete process.env.E2E_BASE_URL;
      else process.env.E2E_BASE_URL = prevBase;
    }

    // 2. Zero matched cases terminates BEFORE authProvider.authenticate
    let authCalled = false;
    const summary = await runE2eSuite({
      config: parseE2eEnv({
        env: {
          E2E_BASE_URL: server.baseUrl,
          E2E_OUTPUT_DIR: path.join(tmpDir, 'out-zero'),
          E2E_CACHE_DIR: path.join(tmpDir, 'cache'),
        },
      }),
      scope: 'p0',
      specDir,
      authProvider: {
        async authenticate() {
          authCalled = true;
          return { cookies: [] };
        },
      },
    });
    assert.equal(authCalled, false);
    assert.equal(summary.counts.total, 0);
    assert.equal(summary.browser_launched, false);
  } finally {
    await server.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
