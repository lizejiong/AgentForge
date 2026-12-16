import assert from 'node:assert/strict';
import http from 'node:http';
import test from 'node:test';
import {
  DiscoveredCase,
  filterCases,
  isNodeVersionSupported,
  parseCliArgs,
  parseE2eEnv,
  runPreflight,
  slugifyCaseId,
} from '../../src/index.js';

function makeCase(overrides: Partial<DiscoveredCase>): DiscoveredCase {
  const caseId = overrides.caseId ?? 'CASE-1';
  return {
    filePath: 'e2e/specs/order.spec.yaml',
    caseId,
    slug: slugifyCaseId(caseId),
    name: 'Sample case',
    acIds: [],
    tags: [],
    kind: 'web_ui',
    sensitive: false,
    retry: 0,
    usesMidsceneAi: false,
    rawCase: { name: 'Sample case', steps: [] },
    ...overrides,
  };
}

test('parseE2eEnv validates baseUrl, auth modes, and defaults', () => {
  assert.throws(() => parseE2eEnv({ env: {} }), /E2E_BASE_URL is required/);
  assert.throws(() => parseE2eEnv({ env: { E2E_BASE_URL: 'ftp://example.com' } }));
  assert.throws(() =>
    parseE2eEnv({ env: { E2E_BASE_URL: 'http://localhost:3000', E2E_LOGIN_URL: '/api/login' } }),
  );

  const cfg = parseE2eEnv({
    env: {
      E2E_BASE_URL: 'http://localhost:3000/',
      E2E_AUTH_COOKIE: 'sid=abc',
      E2E_OUTPUT_DIR: '/tmp/out',
    },
  });
  assert.equal(cfg.baseUrl, 'http://localhost:3000');
  assert.equal(cfg.authMode, 'cookie');
  assert.equal(cfg.cacheStrategy, 'read-write');
  assert.equal(cfg.video, 'on');
  assert.equal(cfg.outputDir, '/tmp/out');
});

test('filterCases supports scope, manifest required_case_ids, tags, grep, and rejects duplicates', () => {
  const cases = [
    makeCase({ caseId: 'ORDER-REFUND-UI', name: 'Refund flow', tags: ['@P0', '@refund'] }),
    makeCase({ caseId: 'ORDER-API-ONLY', name: 'API seed check', tags: ['@api'], kind: 'api_flow' }),
    makeCase({ caseId: 'PAYMENT-SENSITIVE', name: 'Payment secret', tags: ['@sensitive'], sensitive: true }),
  ];

  const byManifest = filterCases(cases, {
    scope: 'req',
    manifest: {
      schema_version: '1.0',
      requirement_id: 'REQ-042',
      repo_id: 'web',
      snapshot: { versions: { web: 'abc' }, plan_hash: 'h', revision: 1 },
      required_case_ids: ['ORDER-REFUND-UI', 'ORDER-API-ONLY'],
    },
  });
  assert.deepEqual(byManifest.map((c) => c.caseId), ['ORDER-REFUND-UI', 'ORDER-API-ONLY']);

  const byP0 = filterCases(cases, { scope: 'p0' });
  assert.deepEqual(byP0.map((c) => c.caseId), ['ORDER-REFUND-UI']);

  const byGrep = filterCases(cases, { scope: 'all', grep: 'secret' });
  assert.deepEqual(byGrep.map((c) => c.caseId), ['PAYMENT-SENSITIVE']);

  assert.throws(
    () => filterCases([makeCase({ caseId: 'DUP' }), makeCase({ caseId: 'DUP' })], { scope: 'all' }),
    /Duplicate case_id/,
  );
});

test('parseCliArgs parses run and preflight options cleanly', () => {
  const args = parseCliArgs([
    'run',
    '--scope', 'req',
    '--requirement', 'REQ-042',
    '--manifest', './m.json',
    '--tag', '@P0',
    '--case-id', 'ORDER-1',
    '--grep', 'refund',
    '--dry-run',
  ]);
  assert.equal(args.command, 'run');
  assert.equal(args.scope, 'req');
  assert.equal(args.requirement, 'REQ-042');
  assert.equal(args.manifest, './m.json');
  assert.deepEqual(args.tags, ['@P0']);
  assert.deepEqual(args.caseIds, ['ORDER-1']);
  assert.equal(args.grep, 'refund');
  assert.equal(args.dryRun, true);
});

test('runPreflight checks Node >=22.19.0, conditional vision key, and live reachability', async () => {
  assert.equal(isNodeVersionSupported('22.14.0'), false);
  assert.equal(isNodeVersionSupported('22.19.0'), true);
  assert.equal(isNodeVersionSupported('24.0.0'), true);

  const server = http.createServer((_req, res) => {
    res.writeHead(200);
    res.end('ok');
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const addr = server.address();
  const port = typeof addr === 'object' && addr ? addr.port : 0;

  try {
    const cfg = parseE2eEnv({
      env: { E2E_BASE_URL: `http://127.0.0.1:${port}`, E2E_VIDEO: 'off' },
    });

    // API-only without OPENAI_API_KEY should pass
    const apiReport = await runPreflight({
      config: cfg,
      needsBrowser: false,
      needsVisionModel: false,
      nodeVersion: '22.19.0',
    });
    assert.equal(apiReport.ok, true);

    // Vision UI without OPENAI_API_KEY should fail
    const uiReport = await runPreflight({
      config: cfg,
      needsBrowser: true,
      needsVisionModel: true,
      nodeVersion: '22.19.0',
    });
    assert.equal(uiReport.ok, false);
    assert.equal(uiReport.checks.find((c) => c.name === 'vision_model_api_key')?.ok, false);
  } finally {
    server.close();
  }
});
