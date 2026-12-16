import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {
  E2eSummaryReportV1Schema,
  parseE2eEnv,
  runE2eSuite,
} from '../../src/index.js';
import { createOrderFixtureNodes } from '../fixtures/order-nodes.js';
import { startOrderRefundFixtureServer } from '../fixtures/order-refund-server.js';

const FULL_SPEC_YAML = `afterEach:
  - order.cleanup: {}

cases:
  - case_id: ORDER-REFUND-UI
    name: Order refund full flow with API seed and deterministic backend assert
    tags: ["@P0", "@refund"]
    kind: web_ui
    ac_ids: ["AC-REFUND-001"]
    steps:
      - order.create:
          amount: 19900
      - order.openDetail: {}
      - order.uiRefund: {}
      - order.assertStatus:
          expectedStatus: REFUNDED
          expectedRefundAmount: 19900

  - case_id: ORDER-API-ONLY
    name: Pure API order creation and status check
    tags: ["@api"]
    kind: api_flow
    ac_ids: ["AC-ORDER-API-001"]
    steps:
      - order.create:
          amount: 5000
      - order.assertStatus:
          expectedStatus: PAID
          expectedRefundAmount: 0

  - case_id: PAYMENT-SENSITIVE
    name: Sensitive payment page disables video recording
    tags: ["@sensitive"]
    kind: web_ui
    sensitive: true
    steps:
      - debug.openSensitive: {}

  - case_id: BROKEN-EVIDENCE
    name: Broken page captures failure screenshot and redacted meta before teardown
    tags: ["@failure"]
    kind: web_ui
    steps:
      - debug.openBroken: {}

  - case_id: FLAKY-RETRY
    name: Flaky case passes on attempt 2 without overwriting attempt 1 artifacts
    tags: ["@retry"]
    kind: web_ui
    retry: 1
    steps:
      - debug.callFlaky: {}
`;

test('full integration: Order/Refund UI+API, video, sensitive opt-out, failure redaction, retry, manifest, repeatability', async () => {
  const fixture = await startOrderRefundFixtureServer();
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-int-'));
  const specFile = path.join(tmpDir, 'order-refund.spec.yaml');
  fs.writeFileSync(specFile, FULL_SPEC_YAML, 'utf-8');
  const customNodes = createOrderFixtureNodes();

  try {
    // 1. Pure API run without OPENAI_API_KEY and without launching browser
    const outApi = path.join(tmpDir, 'out-api');
    const apiCfg = parseE2eEnv({
      env: {
        E2E_BASE_URL: fixture.baseUrl,
        E2E_LOGIN_URL: '/api/login',
        E2E_AUTH_USER: 'tester',
        E2E_AUTH_PASS: 'secret123',
        E2E_OUTPUT_DIR: outApi,
        E2E_CACHE_DIR: path.join(tmpDir, 'cache'),
        E2E_RUN_ID: 'int-api-001',
        E2E_REQUIREMENT_ID: 'REQ-042',
      },
    });
    const apiSummary = await runE2eSuite({
      config: apiCfg,
      scope: 'all',
      specFiles: [specFile],
      tags: ['@api'],
      customNodes,
    });
    assert.equal(apiSummary.browser_launched, false);
    assert.equal(apiSummary.counts.passed, 1);
    assert.equal(apiSummary.cases[0].video_status, 'not_recorded');

    // 2. Full suite with manifest passthrough
    const outFull = path.join(tmpDir, 'out-full');
    const fullCfg = parseE2eEnv({
      env: {
        E2E_BASE_URL: fixture.baseUrl,
        E2E_LOGIN_URL: '/api/login',
        E2E_AUTH_USER: 'tester',
        E2E_AUTH_PASS: 'secret123',
        E2E_OUTPUT_DIR: outFull,
        E2E_CACHE_DIR: path.join(tmpDir, 'cache'),
        E2E_RUN_ID: 'int-full-001',
        E2E_REQUIREMENT_ID: 'REQ-042',
        E2E_VIDEO: 'on',
      },
    });
    const manifest = {
      schema_version: '1.0' as const,
      requirement_id: 'REQ-042',
      repo_id: 'demo-web',
      snapshot: {
        versions: { 'demo-web': 'abc1234' },
        plan_hash: 'sha256:test',
        revision: 1,
      },
      required_case_ids: ['ORDER-REFUND-UI', 'ORDER-API-ONLY'],
    };

    const summary = await runE2eSuite({
      config: fullCfg,
      scope: 'all',
      specFiles: [specFile],
      manifest,
      customNodes,
    });

    // Validate persisted atomic summary.json against v1 schema
    const diskSummary = E2eSummaryReportV1Schema.parse(
      JSON.parse(fs.readFileSync(path.join(outFull, 'summary.json'), 'utf-8')),
    );
    assert.equal(diskSummary.counts.total, 5);
    assert.equal(diskSummary.counts.passed, 4);
    assert.equal(diskSummary.counts.failed, 1);
    assert.deepEqual(diskSummary.snapshot, manifest.snapshot);

    // Order refund UI + deterministic API assert + video
    const refund = diskSummary.cases.find((c) => c.case_id === 'ORDER-REFUND-UI')!;
    assert.equal(refund.status, 'passed');
    assert.equal(refund.video_status, 'playable');
    assert.ok(refund.video_path && fs.statSync(path.join(outFull, refund.video_path)).size > 1000);

    // Sensitive case opt-out
    const sensitive = diskSummary.cases.find((c) => c.case_id === 'PAYMENT-SENSITIVE')!;
    assert.equal(sensitive.status, 'passed');
    assert.equal(sensitive.video_status, 'not_recorded');
    assert.equal(sensitive.video_path, null);

    // Failure screenshot + redacted meta.json + zero credential leakage
    const broken = diskSummary.cases.find((c) => c.case_id === 'BROKEN-EVIDENCE')!;
    assert.equal(broken.status, 'failed');
    assert.ok(broken.screenshot_path && fs.statSync(path.join(outFull, broken.screenshot_path)).size > 1000);
    assert.ok(broken.failed_requests.some((r) => r.status === 500));
    const metaRaw = fs.readFileSync(path.join(outFull, 'cases', broken.slug, 'meta.json'), 'utf-8');
    assert.ok(!metaRaw.includes('super_secret_jwt_123'));
    assert.ok(!metaRaw.includes('url_secret_xyz'));
    assert.ok(!metaRaw.includes('leaked_secret_value'));
    assert.ok(!metaRaw.includes('should_be_stripped'));
    assert.ok(!metaRaw.includes('top_secret_abc'));
    assert.ok(metaRaw.includes('[REDACTED]'));

    // Retry attempt-1 & attempt-2 isolated artifacts
    const flaky = diskSummary.cases.find((c) => c.case_id === 'FLAKY-RETRY')!;
    assert.equal(flaky.status, 'passed');
    assert.equal(flaky.attempts.length, 2);
    assert.equal(flaky.attempts[0].status, 'failed');
    assert.equal(flaky.attempts[1].status, 'passed');
    assert.ok(flaky.attempts[0].screenshot_path && fs.existsSync(path.join(outFull, flaky.attempts[0].screenshot_path)));
    assert.ok(flaky.attempts[0].video_path && fs.existsSync(path.join(outFull, flaky.attempts[0].video_path)));
    assert.ok(flaky.attempts[1].video_path && fs.existsSync(path.join(outFull, flaky.attempts[1].video_path)));
    assert.notEqual(flaky.attempts[0].video_path, flaky.attempts[1].video_path);

    // Repeatability: active orders cleaned up to 0 and second run passes identically
    assert.equal(fixture.getActiveOrderCount(), 0);
    const outRepeat = path.join(tmpDir, 'out-repeat');
    const repeatSummary = await runE2eSuite({
      config: { ...fullCfg, runId: 'int-repeat-002', outputDir: outRepeat },
      scope: 'req',
      specFiles: [specFile],
      manifest,
      customNodes,
    });
    assert.equal(repeatSummary.counts.total, 2);
    assert.equal(repeatSummary.counts.passed, 2);
    assert.equal(fixture.getActiveOrderCount(), 0);
  } finally {
    await fixture.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test(
  'live vision model test (opt-in via E2E_LIVE_VISION_TEST=1 and OPENAI_API_KEY)',
  { skip: !(process.env.E2E_LIVE_VISION_TEST === '1' && process.env.OPENAI_API_KEY) },
  async () => {
    const fixture = await startOrderRefundFixtureServer();
    const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-e2e-live-'));
    const specFile = path.join(tmpDir, 'live-vision.spec.yaml');
    fs.writeFileSync(
      specFile,
      `afterEach:
  - order.cleanup: {}
cases:
  - case_id: ORDER-REFUND-LIVE-VISION
    name: Refund order using Midscene visual act and deterministic API assert
    kind: web_ui
    steps:
      - order.create:
          amount: 19900
      - order.openDetail: {}
      - act:
          prompt: "Click the '申请退款' button, then click the '确认退款' button in the dialog"
      - order.assertStatus:
          expectedStatus: REFUNDED
          expectedRefundAmount: 19900
`,
      'utf-8',
    );
    try {
      const cfg = parseE2eEnv({
        env: {
          ...process.env,
          E2E_BASE_URL: fixture.baseUrl,
          E2E_LOGIN_URL: '/api/login',
          E2E_AUTH_USER: 'tester',
          E2E_AUTH_PASS: 'secret123',
          E2E_OUTPUT_DIR: path.join(tmpDir, 'out-live'),
          E2E_CACHE_DIR: path.join(tmpDir, 'cache'),
        },
      });
      const summary = await runE2eSuite({
        config: cfg,
        scope: 'all',
        specFiles: [specFile],
        customNodes: createOrderFixtureNodes(),
      });
      assert.equal(summary.counts.passed, 1);
    } finally {
      await fixture.close();
      fs.rmSync(tmpDir, { recursive: true, force: true });
    }
  },
);
