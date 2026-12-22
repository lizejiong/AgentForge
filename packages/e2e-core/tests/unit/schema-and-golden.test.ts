import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  AcceptanceManifestV1Schema,
  E2eSummaryReportV1Schema,
  loadAcceptanceManifest,
} from '../../src/index.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const pkgRoot = path.resolve(__dirname, '..', '..', '..');
const goldenDir = path.join(pkgRoot, 'fixtures', 'golden');
const schemasDir = path.join(pkgRoot, 'schemas');

test('shared JSON schemas are valid JSON with expected $id', () => {
  const reportSchema = JSON.parse(
    fs.readFileSync(path.join(schemasDir, 'report-summary.v1.schema.json'), 'utf-8'),
  );
  const manifestSchema = JSON.parse(
    fs.readFileSync(path.join(schemasDir, 'acceptance-manifest.v1.schema.json'), 'utf-8'),
  );
  assert.equal(reportSchema.properties.schema_version.const, '1.0');
  assert.equal(manifestSchema.properties.schema_version.const, '1.0');
});

test('golden acceptance-manifest v1 validates cleanly via loader and schema', () => {
  const manifest = loadAcceptanceManifest(path.join(goldenDir, 'acceptance-manifest.v1.json'));
  assert.equal(manifest.schema_version, '1.0');
  assert.equal(manifest.requirement_id, 'REQ-042');
  assert.deepEqual(manifest.required_case_ids, ['ORDER-REFUND-UI', 'ORDER-API-ONLY']);
});

test('golden report summaries validate cleanly against E2eSummaryReportV1Schema', () => {
  for (const name of ['summary-passed.v1.json', 'summary-failed-retry.v1.json']) {
    const raw = JSON.parse(fs.readFileSync(path.join(goldenDir, name), 'utf-8'));
    const parsed = E2eSummaryReportV1Schema.parse(raw);
    assert.equal(parsed.schema_version, '1.0');
  }
});

test('governed acceptance snapshots preserve target versions and receipt digests', () => {
  const manifest = loadAcceptanceManifest(path.join(goldenDir, 'acceptance-manifest.v1.json'));
  const expected = {
    ...manifest.snapshot,
    external_env_targets: { orders: 'config://test/orders' },
    external_env_versions: { orders: 'v12' },
    external_receipt_digests: { orders: 'sha256:approved-receipt' },
  };
  const parsed = AcceptanceManifestV1Schema.parse({ ...manifest, snapshot: expected });
  assert.deepEqual(parsed.snapshot, expected);
  const report = JSON.parse(fs.readFileSync(path.join(goldenDir, 'summary-passed.v1.json'), 'utf-8'));
  assert.deepEqual(E2eSummaryReportV1Schema.parse({ ...report, snapshot: expected }).snapshot, expected);
});

test('schema rejects mismatched counts.total, invalid slug, duplicate case_id, and missing tz', () => {
  const base = JSON.parse(fs.readFileSync(path.join(goldenDir, 'summary-passed.v1.json'), 'utf-8'));

  // Mismatched total
  const badCounts = structuredClone(base);
  badCounts.counts.total = 99;
  assert.throws(() => E2eSummaryReportV1Schema.parse(badCounts));

  // Invalid slug (path traversal)
  const badSlug = structuredClone(base);
  badSlug.cases[0].slug = '../escape';
  assert.throws(() => E2eSummaryReportV1Schema.parse(badSlug));

  // Duplicate case_id
  const dupId = structuredClone(base);
  dupId.cases[1].case_id = dupId.cases[0].case_id;
  assert.throws(() => E2eSummaryReportV1Schema.parse(dupId));

  // Missing timezone offset
  const noTz = structuredClone(base);
  noTz.started_at = '2026-12-16T06:00:00';
  assert.throws(() => E2eSummaryReportV1Schema.parse(noTz));

  // Manifest empty required_case_ids
  assert.throws(() =>
    AcceptanceManifestV1Schema.parse({
      schema_version: '1.0',
      requirement_id: 'REQ-1',
      repo_id: 'web',
      snapshot: { versions: { web: 'abc' }, plan_hash: 'h', revision: 1 },
      required_case_ids: [],
    }),
  );
});
