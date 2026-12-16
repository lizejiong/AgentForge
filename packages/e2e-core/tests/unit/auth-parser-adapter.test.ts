import assert from 'node:assert/strict';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {
  CookieAuthProvider,
  MidsceneAdapter,
  buildNormalizedSingleCaseYaml,
  defineNode,
  parseCookieString,
  parseE2eEnv,
  parseSetCookieHeader,
  parseSpecFile,
  runE2eSuite,
  z,
} from '../../src/index.js';

test('parseCookieString and parseSetCookieHeader parse cookie attributes accurately', () => {
  const cookies = parseCookieString('sid=abc123; theme=dark', 'https://staging.example.com');
  assert.equal(cookies.length, 2);
  assert.equal(cookies[0].name, 'sid');
  assert.equal(cookies[0].domain, 'staging.example.com');
  assert.equal(cookies[0].secure, true);

  const parsed = parseSetCookieHeader(
    'sid=xyz789; Domain=.example.com; Path=/app; HttpOnly; Secure; SameSite=Lax; Max-Age=3600',
    'https://staging.example.com',
  );
  assert.ok(parsed);
  assert.equal(parsed.name, 'sid');
  assert.equal(parsed.value, 'xyz789');
  assert.equal(parsed.domain, 'example.com');
  assert.equal(parsed.path, '/app');
  assert.equal(parsed.httpOnly, true);
  assert.equal(parsed.secure, true);
  assert.equal(parsed.sameSite, 'Lax');
  assert.ok(typeof parsed.expires === 'number');
});

test('CookieAuthProvider performs API-first login and returns memory cookies', async () => {
  const server = http.createServer((req, res) => {
    if (req.method === 'POST' && req.url === '/api/login') {
      res.writeHead(200, {
        'Content-Type': 'application/json',
        'Set-Cookie': 'sid=mem-cookie-1; HttpOnly; SameSite=Lax; Path=/',
      });
      res.end(JSON.stringify({ ok: true }));
      return;
    }
    res.writeHead(404);
    res.end();
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const addr = server.address();
  const port = typeof addr === 'object' && addr ? addr.port : 0;

  try {
    const cfg = parseE2eEnv({
      env: {
        E2E_BASE_URL: `http://127.0.0.1:${port}`,
        E2E_LOGIN_URL: '/api/login',
        E2E_AUTH_USER: 'tester',
        E2E_AUTH_PASS: 'secret',
      },
    });
    const provider = new CookieAuthProvider(cfg);
    const { cookies } = await provider.authenticate('default', cfg.baseUrl);
    assert.equal(cookies.length, 1);
    assert.equal(cookies[0].name, 'sid');
    assert.equal(cookies[0].value, 'mem-cookie-1');
  } finally {
    server.close();
  }
});

test('parseSpecFile extracts AgentForge metadata, detects Midscene AI steps, and strips unknown keys', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-spec-'));
  const specPath = path.join(tmpDir, 'sample.spec.yaml');
  fs.writeFileSync(
    specPath,
    `cases:
  - case_id: MIXED-1
    name: Mixed visual and custom node case
    ac_ids: ["AC-1"]
    tags: ["@P0"]
    kind: web_ui
    sensitive: false
    retry: 1
    steps:
      - act:
          prompt: "Click submit"
      - custom.verify: {}
  - case_id: API-1
    name: Pure API case
    kind: api_flow
    steps:
      - custom.verify: {}
`,
    'utf-8',
  );

  try {
    const parsed = parseSpecFile(specPath);
    assert.equal(parsed.cases.length, 2);
    assert.equal(parsed.cases[0].caseId, 'MIXED-1');
    assert.equal(parsed.cases[0].usesMidsceneAi, true);
    assert.equal(parsed.cases[0].retry, 1);
    assert.equal('case_id' in parsed.cases[0].rawCase, false);
    assert.equal(parsed.cases[1].caseId, 'API-1');
    assert.equal(parsed.cases[1].kind, 'api_flow');
    assert.equal(parsed.cases[1].usesMidsceneAi, false);

    const normalizedYaml = buildNormalizedSingleCaseYaml(parsed, parsed.cases[0]);
    assert.ok(!normalizedYaml.includes('case_id:'));
    assert.ok(!normalizedYaml.includes('sensitive:'));
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('MidsceneAdapter registers Midscene AI nodes and runs API-only + retry cases cleanly', async () => {
  let calls = 0;
  const server = http.createServer((req, res) => {
    if (req.url === '/api/ping') {
      calls += 1;
      res.writeHead(calls === 1 ? 503 : 200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: calls > 1, attempt: calls }));
      return;
    }
    res.writeHead(200);
    res.end('ok');
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const addr = server.address();
  const port = typeof addr === 'object' && addr ? addr.port : 0;

  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-run-'));
  const specPath = path.join(tmpDir, 'api-retry.spec.yaml');
  const outDir = path.join(tmpDir, 'out');
  fs.writeFileSync(
    specPath,
    `cases:
  - case_id: API-RETRY-1
    name: API retry succeeds on second attempt without browser or vision key
    kind: api_flow
    retry: 1
    steps:
      - test.ping: {}
`,
    'utf-8',
  );

  const pingNode = defineNode({
    name: 'test.ping',
    title: 'Ping local test server',
    inputSchema: z.strictObject({}),
    async execute({ context }: any) {
      const resp = await context.api.get('/api/ping');
      if (!resp.ok()) throw new Error(`HTTP ${resp.status()}`);
      return await resp.json();
    },
  });

  try {
    const adapter = new MidsceneAdapter({ customNodes: [pingNode] });
    assert.ok(adapter.midsceneNodeCount >= 40);
    assert.equal(adapter.hasNode('act'), true);
    assert.equal(adapter.hasNode('test.ping'), true);

    const cfg = parseE2eEnv({
      env: {
        E2E_BASE_URL: `http://127.0.0.1:${port}`,
        E2E_OUTPUT_DIR: outDir,
        E2E_CACHE_DIR: path.join(tmpDir, 'cache'),
        E2E_VIDEO: 'off',
      },
    });
    const summary = await runE2eSuite({
      config: cfg,
      scope: 'all',
      specFiles: [specPath],
      customNodes: [pingNode],
    });

    assert.equal(summary.browser_launched, false);
    assert.equal(summary.counts.passed, 1);
    assert.equal(summary.cases[0].attempts.length, 2);
    assert.equal(summary.cases[0].attempts[0].status, 'failed');
    assert.equal(summary.cases[0].attempts[1].status, 'passed');
  } finally {
    server.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
