import fs from 'node:fs';
import path from 'node:path';
import yaml from 'js-yaml';
import { slugifyCaseId } from './filter.js';
import { DiscoveredCase, E2eCaseKind, E2eCaseKindSchema } from './types.js';

const MIDSCENE_AI_STEP_NAMES = new Set([
  'act',
  'assert',
  'tap',
  'input',
  'query',
  'waitFor',
  'scroll',
  'dragAndDrop',
  'keyboardPress',
  'longPress',
  'pinch',
  'observe',
  'insight',
  'aiAct',
  'aiAssert',
  'aiTap',
  'aiInput',
  'aiQuery',
  'aiWaitFor',
  'aiScroll',
  'aiDragAndDrop',
  'aiKeyboardPress',
  'aiLongPress',
  'aiPinch',
]);

export interface ParsedSpecDocument {
  filePath: string;
  beforeEach?: unknown[];
  afterEach?: unknown[];
  cases: DiscoveredCase[];
}

function stepsUseMidsceneAi(steps: unknown): boolean {
  if (!Array.isArray(steps)) return false;
  for (const step of steps) {
    if (step && typeof step === 'object' && !Array.isArray(step)) {
      for (const key of Object.keys(step)) {
        if (MIDSCENE_AI_STEP_NAMES.has(key)) return true;
      }
    }
  }
  return false;
}

export function discoverSpecFiles(specDir: string): string[] {
  const resolved = path.resolve(specDir);
  if (!fs.existsSync(resolved)) return [];
  const results: string[] = [];

  const walk = (dir: string) => {
    const entries = fs.readdirSync(dir, { withFileTypes: true });
    for (const entry of entries) {
      const full = path.join(dir, entry.name);
      if (entry.isSymbolicLink()) continue; // Security: never follow symlinks
      if (entry.isDirectory()) {
        walk(full);
      } else if (
        entry.isFile() &&
        (entry.name.endsWith('.spec.yaml') || entry.name.endsWith('.spec.yml'))
      ) {
        results.push(full);
      }
    }
  };
  walk(resolved);
  return results.sort();
}

export function parseSpecFile(filePath: string): ParsedSpecDocument {
  const rawText = fs.readFileSync(filePath, 'utf-8');
  const loaded = yaml.load(rawText);
  if (!loaded || typeof loaded !== 'object' || Array.isArray(loaded)) {
    throw new Error(`Invalid E2E spec YAML (must be a mapping): ${filePath}`);
  }
  const doc = loaded as Record<string, unknown>;

  // P1-4: Explicitly reject beforeAll/afterAll instead of silently dropping them
  if (doc.beforeAll !== undefined || doc.afterAll !== undefined) {
    throw new Error(
      `Unsupported top-level hook (beforeAll/afterAll) in ${filePath}: ` +
        'isolated per-case execution does not run file-level beforeAll/afterAll; use beforeEach/afterEach instead.',
    );
  }

  const rawCases = Array.isArray(doc.cases) ? doc.cases : [];

  const cases: DiscoveredCase[] = rawCases.map((item, idx) => {
    if (!item || typeof item !== 'object' || Array.isArray(item)) {
      throw new Error(`Invalid case entry at index ${idx} in ${filePath}`);
    }
    const c = item as Record<string, unknown>;
    const name = typeof c.name === 'string' && c.name.trim() ? c.name.trim() : '';
    if (!name) {
      throw new Error(`Case at index ${idx} in ${filePath} is missing a non-empty "name"`);
    }
    const caseId =
      typeof c.case_id === 'string' && c.case_id.trim() ? c.case_id.trim() : name;
    const slug = slugifyCaseId(caseId);
    const acIds = Array.isArray(c.ac_ids) ? c.ac_ids.map(String) : [];
    const tags = Array.isArray(c.tags) ? c.tags.map(String) : [];
    const kind: E2eCaseKind = c.kind !== undefined ? E2eCaseKindSchema.parse(c.kind) : 'web_ui';
    const sensitive = Boolean(c.sensitive);
    const retry = typeof c.retry === 'number' && c.retry >= 0 ? Math.floor(c.retry) : 0;

    // Strip AgentForge metadata keys so @midscene/test strict schema accepts the normalized case
    const {
      case_id: _cid,
      ac_ids: _ac,
      kind: _kind,
      sensitive: _sens,
      retry: _ret,
      ...midsceneCase
    } = c;

    const usesMidsceneAi =
      stepsUseMidsceneAi(c.steps) ||
      stepsUseMidsceneAi(doc.beforeEach) ||
      stepsUseMidsceneAi(doc.afterEach);

    return {
      filePath,
      caseId,
      slug,
      name,
      acIds,
      tags,
      kind,
      sensitive,
      retry,
      usesMidsceneAi,
      rawCase: midsceneCase,
    };
  });

  return {
    filePath,
    beforeEach: Array.isArray(doc.beforeEach) ? doc.beforeEach : undefined,
    afterEach: Array.isArray(doc.afterEach) ? doc.afterEach : undefined,
    cases,
  };
}

export function buildNormalizedSingleCaseYaml(
  doc: ParsedSpecDocument,
  discoveredCase: DiscoveredCase,
): string {
  const payload: Record<string, unknown> = {};
  if (doc.beforeEach && doc.beforeEach.length > 0) payload.beforeEach = doc.beforeEach;
  if (doc.afterEach && doc.afterEach.length > 0) payload.afterEach = doc.afterEach;
  payload.cases = [discoveredCase.rawCase];
  return yaml.dump(payload, { lineWidth: 120 });
}
