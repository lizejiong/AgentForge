import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {
  NoopLogFetcher,
  redactText,
  sanitizeHeaders,
  writeFileAtomic,
} from '../../src/index.js';

test('redactText masks Bearer tokens, credentials, cookies, and query secrets', () => {
  const raw = 'Authorization: Bearer eyJhbGci.12345.abc; password=my_pw; url=http://x/a?token=sec99&ok=1';
  const redacted = redactText(raw);
  assert.ok(!redacted.includes('eyJhbGci.12345.abc'));
  assert.ok(!redacted.includes('my_pw'));
  assert.ok(!redacted.includes('sec99'));
  assert.ok(redacted.includes('[REDACTED]'));
});

test('sanitizeHeaders strictly allows only safe response headers', () => {
  const safe = sanitizeHeaders({
    'Content-Type': 'application/json',
    'X-Trace-Id': 'trace-123',
    'Set-Cookie': 'sid=secret_val; HttpOnly',
    Authorization: 'Bearer top_secret',
    'X-Api-Key': 'k123',
  });
  assert.deepEqual(safe, {
    'content-type': 'application/json',
    'x-trace-id': 'trace-123',
  });
});

test('writeFileAtomic writes target file cleanly without leftover tmp files', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'af-atomic-'));
  try {
    const target = path.join(dir, 'summary.json');
    writeFileAtomic(target, '{"ok":true}\n');
    assert.equal(fs.readFileSync(target, 'utf-8'), '{"ok":true}\n');
    assert.deepEqual(fs.readdirSync(dir), ['summary.json']);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('NoopLogFetcher returns null in Phase 1', async () => {
  const fetcher = new NoopLogFetcher();
  assert.equal(await fetcher.fetchByTraceId('trace-1'), null);
});
