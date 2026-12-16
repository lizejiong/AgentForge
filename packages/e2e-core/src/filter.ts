import path from 'node:path';
import {
  AcceptanceManifestV1,
  DiscoveredCase,
  E2eScope,
  SLUG_REGEX,
} from './types.js';

export interface CaseFilterOptions {
  scope: E2eScope;
  requirementId?: string;
  manifest?: AcceptanceManifestV1 | null;
  caseIds?: string[];
  tags?: string[];
  grep?: string;
}

export function slugifyCaseId(caseId: string): string {
  const cleaned = caseId.trim().replace(/[^A-Za-z0-9._-]+/g, '-').replace(/^-+|-+$/g, '');
  if (!cleaned || cleaned === '.' || cleaned === '..' || !SLUG_REGEX.test(cleaned)) {
    throw new Error(`Cannot derive safe slug from case_id: "${caseId}"`);
  }
  return cleaned;
}

export function assertUniqueCases(cases: readonly DiscoveredCase[]): void {
  const seenIds = new Map<string, string>();
  const seenSlugs = new Map<string, string>();
  for (const c of cases) {
    const prevId = seenIds.get(c.caseId);
    if (prevId) {
      throw new Error(`Duplicate case_id "${c.caseId}" in ${c.filePath} and ${prevId}`);
    }
    const prevSlug = seenSlugs.get(c.slug);
    if (prevSlug) {
      throw new Error(`Conflicting slug "${c.slug}" for case_id "${c.caseId}" (collides with "${prevSlug}")`);
    }
    seenIds.set(c.caseId, c.filePath);
    seenSlugs.set(c.slug, c.caseId);
  }
}

function matchesRequirementExact(c: DiscoveredCase, requirementId: string): boolean {
  const reqId = requirementId.trim();
  if (!reqId) return false;

  // 1. Exact case_id or strict prefix `<REQ-ID>-`
  if (c.caseId === reqId || c.caseId.startsWith(`${reqId}-`)) return true;

  // 2. Exact requirement tag `@<REQ-ID>`
  if (c.tags.includes(`@${reqId}`)) return true;

  // 3. Exact spec filename stem (`<REQ-ID>.spec.yaml` or `<REQ-ID>-*.spec.yaml`)
  const baseName = path.basename(c.filePath);
  if (
    baseName === `${reqId}.spec.yaml` ||
    baseName === `${reqId}.spec.yml` ||
    baseName.startsWith(`${reqId}-`)
  ) {
    return true;
  }

  return false;
}

export function filterCases(
  allCases: readonly DiscoveredCase[],
  options: CaseFilterOptions,
): DiscoveredCase[] {
  assertUniqueCases(allCases);

  const explicitCaseIds = new Set((options.caseIds ?? []).map((id) => id.trim()).filter(Boolean));
  const manifestCaseIds = new Set(options.manifest?.required_case_ids ?? []);
  const reqId = options.requirementId?.trim() || '';
  const explicitTags = (options.tags ?? []).map((t) => t.trim()).filter(Boolean);
  const grepRegex = options.grep ? new RegExp(options.grep, 'i') : null;

  // P0-2: scope=req MUST NOT silently degrade to running all cases when no selector is provided
  if (options.scope === 'req' && manifestCaseIds.size === 0 && !reqId && explicitCaseIds.size === 0) {
    throw new Error(
      'scope="req" requires --manifest, --requirement, or at least one --case-id (refusing to fall back to all cases)',
    );
  }

  return allCases.filter((c) => {
    // 1. Scope filtering
    if (options.scope === 'p0') {
      if (!c.tags.includes('@P0')) return false;
    } else if (options.scope === 'req') {
      if (manifestCaseIds.size > 0) {
        if (!manifestCaseIds.has(c.caseId)) return false;
      } else if (reqId) {
        if (!matchesRequirementExact(c, reqId) && !explicitCaseIds.has(c.caseId)) {
          return false;
        }
      } else if (explicitCaseIds.size > 0) {
        if (!explicitCaseIds.has(c.caseId)) return false;
      }
    }

    // 2. Explicit case_id filter
    if (explicitCaseIds.size > 0 && !explicitCaseIds.has(c.caseId)) {
      return false;
    }

    // 3. Explicit tag filter (matches if case has any requested tag)
    if (explicitTags.length > 0 && !explicitTags.some((t) => c.tags.includes(t))) {
      return false;
    }

    // 4. Regex grep filter on case_id + name
    if (grepRegex && !grepRegex.test(`${c.caseId} ${c.name}`)) {
      return false;
    }

    return true;
  });
}
