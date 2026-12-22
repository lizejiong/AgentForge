import { z } from 'zod';

export const REPORT_SCHEMA_VERSION = '1.0' as const;
export const SLUG_REGEX = /^[A-Za-z0-9._-]+$/;

export const E2eExecutionStatusSchema = z.enum(['completed', 'interrupted']);
export type E2eExecutionStatus = z.infer<typeof E2eExecutionStatusSchema>;

export const E2eScopeSchema = z.enum(['req', 'p0', 'all']);
export type E2eScope = z.infer<typeof E2eScopeSchema>;

export const E2eAuthModeSchema = z.enum(['none', 'cookie', 'password']);
export type E2eAuthMode = z.infer<typeof E2eAuthModeSchema>;

export const E2eCaseKindSchema = z.enum(['api_flow', 'web_ui']);
export type E2eCaseKind = z.infer<typeof E2eCaseKindSchema>;

export const E2eCaseStatusSchema = z.enum(['passed', 'failed', 'skipped', 'error']);
export type E2eCaseStatus = z.infer<typeof E2eCaseStatusSchema>;

export const E2eVideoStatusSchema = z.enum([
  'playable',
  'expired',
  'not_recorded',
  'record_failed',
]);
export type E2eVideoStatus = z.infer<typeof E2eVideoStatusSchema>;

export const E2eAcceptanceSnapshotSchema = z.object({
  versions: z.record(z.string(), z.string().min(1)),
  plan_hash: z.string().min(1),
  revision: z.number().int().min(1),
  external_env_targets: z.record(z.string(), z.string().min(1)).optional(),
  external_env_versions: z.record(z.string(), z.string().min(1)).optional(),
  external_receipt_digests: z.record(z.string(), z.string().min(1)).optional(),
}).strict();
export type E2eAcceptanceSnapshot = z.infer<typeof E2eAcceptanceSnapshotSchema>;

export const E2eRuntimeVersionsSchema = z.object({
  runner: z.string().min(1),
  playwright: z.string().min(1),
  browser: z.string().nullable().optional(),
  browser_revision: z.string().nullable().optional(),
}).strict();
export type E2eRuntimeVersions = z.infer<typeof E2eRuntimeVersionsSchema>;

export const AcceptanceManifestV1Schema = z.object({
  schema_version: z.literal(REPORT_SCHEMA_VERSION),
  requirement_id: z.string().min(1),
  repo_id: z.string().min(1),
  snapshot: E2eAcceptanceSnapshotSchema,
  expected_versions: E2eRuntimeVersionsSchema.nullable().optional(),
  required_case_ids: z.array(z.string().min(1)).min(1).refine(
    (ids) => new Set(ids).size === ids.length,
    { message: 'required_case_ids must be unique' },
  ),
}).strict();
export type AcceptanceManifestV1 = z.infer<typeof AcceptanceManifestV1Schema>;

export const E2eCountsSchema = z.object({
  total: z.number().int().min(0),
  passed: z.number().int().min(0),
  failed: z.number().int().min(0),
  skipped: z.number().int().min(0),
  error: z.number().int().min(0),
}).strict().refine(
  (c) => c.total === c.passed + c.failed + c.skipped + c.error,
  { message: 'counts.total must equal passed + failed + skipped + error' },
);
export type E2eCounts = z.infer<typeof E2eCountsSchema>;

export const FailedRequestSchema = z.object({
  method: z.string().min(1),
  url: z.string().min(1),
  status: z.number().int().nullable(),
  trace_id: z.string(),
  duration_ms: z.number().int().min(0),
  headers: z.record(z.string(), z.string()).optional(),
  response_snippet: z.string(),
}).strict();
export type FailedRequest = z.infer<typeof FailedRequestSchema>;

export const E2eCaseAttemptSchema = z.object({
  attempt: z.number().int().min(1),
  status: E2eCaseStatusSchema,
  duration_ms: z.number().int().min(0),
  trace_id: z.string(),
  error_summary: z.string(),
  video_status: E2eVideoStatusSchema,
  video_path: z.string().nullable(),
  screenshot_path: z.string().nullable(),
}).strict();
export type E2eCaseAttempt = z.infer<typeof E2eCaseAttemptSchema>;

export const SlugSchema = z.string().regex(SLUG_REGEX, 'invalid case slug').refine(
  (s) => s !== '.' && s !== '..',
  { message: 'slug cannot be . or ..' },
);

export const E2eCaseResultSchema = z.object({
  case_id: z.string().min(1),
  slug: SlugSchema,
  name: z.string().min(1),
  ac_ids: z.array(z.string()),
  tags: z.array(z.string()),
  kind: E2eCaseKindSchema,
  sensitive: z.boolean(),
  status: E2eCaseStatusSchema,
  duration_ms: z.number().int().min(0),
  trace_id: z.string(),
  error_summary: z.string(),
  failed_requests: z.array(FailedRequestSchema),
  console_errors: z.array(z.string()),
  video_status: E2eVideoStatusSchema,
  video_path: z.string().nullable(),
  screenshot_path: z.string().nullable(),
  attempts: z.array(E2eCaseAttemptSchema),
}).strict();
export type E2eCaseResult = z.infer<typeof E2eCaseResultSchema>;

export const E2eSummaryReportV1Schema = z.object({
  schema_version: z.literal(REPORT_SCHEMA_VERSION),
  e2e_run_id: z.string().min(1),
  requirement_id: z.string(),
  repo_id: z.string().nullable().optional(),
  scope: E2eScopeSchema.optional(),
  base_url: z.string().optional(),
  auth_mode: E2eAuthModeSchema.optional(),
  browser_launched: z.boolean().optional(),
  runtime_versions: E2eRuntimeVersionsSchema.nullable().optional(),
  snapshot: E2eAcceptanceSnapshotSchema.nullable().optional(),
  execution_status: E2eExecutionStatusSchema.optional(),
  planned_case_count: z.number().int().min(0).optional(),
  started_at: z.string().datetime({ offset: true }),
  finished_at: z.string().datetime({ offset: true }),
  duration_ms: z.number().int().min(0),
  counts: E2eCountsSchema,
  cases: z.array(E2eCaseResultSchema),
}).strict().superRefine((report, ctx) => {
  const seenIds = new Set<string>();
  const seenSlugs = new Set<string>();
  for (const c of report.cases) {
    if (seenIds.has(c.case_id)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: `duplicate case_id in report: ${c.case_id}`,
      });
    }
    if (seenSlugs.has(c.slug)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        message: `conflicting slug in report: ${c.slug}`,
      });
    }
    seenIds.add(c.case_id);
    seenSlugs.add(c.slug);
  }
});
export type E2eSummaryReportV1 = z.infer<typeof E2eSummaryReportV1Schema>;

export interface E2eCookie {
  name: string;
  value: string;
  url?: string;
  domain?: string;
  path?: string;
  httpOnly?: boolean;
  secure?: boolean;
  sameSite?: 'Strict' | 'Lax' | 'None';
  expires?: number;
}

export interface AuthProvider {
  authenticate(role: string, baseUrl: string): Promise<{
    cookies: E2eCookie[];
  }>;
}

export interface LogFetcher {
  /** Phase 2 extension hook for company log systems; Phase 1 returns null. */
  fetchByTraceId(traceId: string, windowMs?: number): Promise<string | null>;
}

export interface DiscoveredCase {
  filePath: string;
  caseId: string;
  slug: string;
  name: string;
  acIds: string[];
  tags: string[];
  kind: E2eCaseKind;
  sensitive: boolean;
  retry: number;
  usesMidsceneAi: boolean;
  rawCase: Record<string, unknown>;
}
