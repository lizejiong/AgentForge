import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import {
  chromium,
  type Browser,
  type BrowserContext,
  type Page,
} from 'playwright-core';
import { CookieAuthProvider, createScopedApiClient, type ScopedApiClient } from './auth.js';
import { E2eEnvConfig } from './env.js';
import { filterCases } from './filter.js';
import {
  E2eExecutionContext,
  MidsceneAdapter,
  type NodeDefinition,
} from './midscene-adapter.js';
import { runPreflight } from './preflight.js';
import { createDefaultArtifactHooks, writeSummaryReportAtomic } from './reporter.js';
import { runtimeVersions } from './runtime.js';
import {
  buildNormalizedSingleCaseYaml,
  discoverSpecFiles,
  parseSpecFile,
  type ParsedSpecDocument,
} from './spec-parser.js';
import { collectSecretsFromEnv, redactText } from './trace.js';
import {
  AcceptanceManifestV1,
  AuthProvider,
  DiscoveredCase,
  E2eCaseAttempt,
  E2eCaseResult,
  E2eCookie,
  E2eCounts,
  E2eExecutionStatus,
  E2eScope,
  E2eSummaryReportV1,
  E2eSummaryReportV1Schema,
  E2eVideoStatus,
  FailedRequest,
  REPORT_SCHEMA_VERSION,
} from './types.js';

export interface AttemptArtifactHooks {
  onPageCreated?: (args: {
    page: Page;
    traceId: string;
    failedRequests: FailedRequest[];
    consoleErrors: string[];
  }) => Promise<void>;
  onFailureBeforeTeardown?: (args: {
    page: Page | null;
    attemptDir: string;
    outputDir: string;
    caseId: string;
    attempt: number;
    traceId: string;
    sensitive: boolean;
    errorSummary: string;
    failedRequests: FailedRequest[];
    consoleErrors: string[];
  }) => Promise<{ screenshotPath: string | null }>;
  onFinalizeVideo?: (args: {
    page: Page | null;
    browserContext: BrowserContext | null;
    attemptDir: string;
    outputDir: string;
    shouldRecordVideo: boolean;
    attemptPassed: boolean;
    videoStrategy: E2eEnvConfig['video'];
  }) => Promise<{ videoStatus: E2eVideoStatus; videoPath: string | null }>;
  onWriteReport?: (outputDir: string, summary: E2eSummaryReportV1) => Promise<void>;
}

export interface ExecutionPlanOptions {
  scope: E2eScope;
  requirementId?: string;
  manifest?: AcceptanceManifestV1 | null;
  specFiles?: string[];
  specDir?: string;
  caseIds?: string[];
  tags?: string[];
  grep?: string;
}

export interface ExecutionPlan {
  specFiles: string[];
  docsByFile: Map<string, ParsedSpecDocument>;
  allCases: DiscoveredCase[];
  selectedCases: DiscoveredCase[];
  effectiveRequirementId: string;
  needsBrowser: boolean;
  needsVisionModel: boolean;
  missingRequiredCaseIds: string[];
  unselectedRequiredCaseIds: string[];
}

export interface RunE2eSuiteOptions {
  config: E2eEnvConfig;
  scope: E2eScope;
  specFiles?: string[];
  specDir?: string;
  manifest?: AcceptanceManifestV1 | null;
  caseIds?: string[];
  tags?: string[];
  grep?: string;
  customNodes?: readonly NodeDefinition<any, any, any>[];
  authProvider?: AuthProvider;
  skipPreflight?: boolean;
  hooks?: AttemptArtifactHooks;
}

function makeTraceId(runId: string, slug: string, attempt: number): string {
  const rand = crypto.randomBytes(3).toString('hex');
  return `af-${runId}-${slug}-a${attempt}-${rand}`;
}

export function validateManifestConsistency(
  manifest: AcceptanceManifestV1 | null | undefined,
  explicitRequirementId?: string,
): void {
  if (!manifest) return;
  const reqId = explicitRequirementId?.trim();
  if (reqId && manifest.requirement_id && reqId !== manifest.requirement_id) {
    throw new Error(
      `Manifest requirement_id "${manifest.requirement_id}" does not match requested requirement "${reqId}".`,
    );
  }
}

/**
 * Unified discovery, manifest consistency validation, filtering, and dependency detection
 * shared by `run`, `preflight`, and `run --dry-run` (P1-7, P1-8).
 */
export function prepareExecutionPlan(options: ExecutionPlanOptions): ExecutionPlan {
  const { scope, manifest = null } = options;
  validateManifestConsistency(manifest, options.requirementId);

  const effectiveRequirementId = options.requirementId?.trim() || manifest?.requirement_id || '';
  const specFiles =
    options.specFiles ?? discoverSpecFiles(options.specDir ?? path.join(process.cwd(), 'e2e', 'specs'));
  const docsByFile = new Map<string, ParsedSpecDocument>();
  const allCases: DiscoveredCase[] = [];

  for (const f of specFiles) {
    const parsed = parseSpecFile(f);
    docsByFile.set(f, parsed);
    allCases.push(...parsed.cases);
  }

  const allCaseIdSet = new Set(allCases.map((c) => c.caseId));
  const missingRequiredCaseIds: string[] = [];
  if (manifest) {
    for (const requiredId of manifest.required_case_ids) {
      if (!allCaseIdSet.has(requiredId)) {
        missingRequiredCaseIds.push(requiredId);
      }
    }
  }

  const selectedCases = filterCases(allCases, {
    scope,
    requirementId: effectiveRequirementId || undefined,
    manifest,
    caseIds: options.caseIds,
    tags: options.tags,
    grep: options.grep,
  });

  const selectedCaseIdSet = new Set(selectedCases.map((c) => c.caseId));
  const unselectedRequiredCaseIds: string[] = [];
  if (manifest) {
    for (const requiredId of manifest.required_case_ids) {
      if (allCaseIdSet.has(requiredId) && !selectedCaseIdSet.has(requiredId)) {
        unselectedRequiredCaseIds.push(requiredId);
      }
    }
  }

  const needsBrowser = selectedCases.some((c) => c.kind !== 'api_flow');
  const needsVisionModel = selectedCases.some((c) => c.kind !== 'api_flow' && c.usesMidsceneAi);

  return {
    specFiles,
    docsByFile,
    allCases,
    selectedCases,
    effectiveRequirementId,
    needsBrowser,
    needsVisionModel,
    missingRequiredCaseIds,
    unselectedRequiredCaseIds,
  };
}

function buildSummaryReport(args: {
  config: E2eEnvConfig;
  effectiveRequirementId: string;
  manifest: AcceptanceManifestV1 | null;
  scope: E2eScope;
  needsBrowser: boolean;
  browserVersion: string | null;
  executionStatus: E2eExecutionStatus;
  plannedCaseCount: number;
  startedAt: string;
  suiteStart: number;
  caseResults: E2eCaseResult[];
}): E2eSummaryReportV1 {
  const {
    config,
    effectiveRequirementId,
    manifest,
    scope,
    needsBrowser,
    browserVersion,
    executionStatus,
    plannedCaseCount,
    startedAt,
    suiteStart,
    caseResults,
  } = args;
  const counts: E2eCounts = {
    total: caseResults.length,
    passed: caseResults.filter((r) => r.status === 'passed').length,
    failed: caseResults.filter((r) => r.status === 'failed').length,
    skipped: caseResults.filter((r) => r.status === 'skipped').length,
    error: caseResults.filter((r) => r.status === 'error').length,
  };

  return E2eSummaryReportV1Schema.parse({
    schema_version: REPORT_SCHEMA_VERSION,
    e2e_run_id: config.runId,
    requirement_id: effectiveRequirementId,
    repo_id: manifest?.repo_id ?? null,
    scope,
    base_url: config.baseUrl,
    auth_mode: config.authMode,
    browser_launched: needsBrowser,
    runtime_versions: runtimeVersions(browserVersion, !config.chromePath),
    snapshot: manifest?.snapshot ?? null,
    execution_status: executionStatus,
    planned_case_count: plannedCaseCount,
    started_at: startedAt,
    finished_at: new Date().toISOString(),
    duration_ms: Date.now() - suiteStart,
    counts,
    cases: caseResults,
  });
}

async function persistSummaryReport(
  outputDir: string,
  summary: E2eSummaryReportV1,
  hooks: AttemptArtifactHooks,
): Promise<void> {
  if (hooks.onWriteReport) {
    await hooks.onWriteReport(outputDir, summary);
  } else {
    writeSummaryReportAtomic(outputDir, summary);
  }
}

export async function runE2eSuite(options: RunE2eSuiteOptions): Promise<E2eSummaryReportV1> {
  const { config, scope, manifest = null } = options;
  const extraSecrets: string[] = Array.from(
    new Set(
      [
        config.authPass,
        config.authCookie,
        config.openaiApiKey,
        ...collectSecretsFromEnv({
          E2E_AUTH_PASS: config.authPass,
          E2E_AUTH_COOKIE: config.authCookie,
          OPENAI_API_KEY: config.openaiApiKey ?? process.env.OPENAI_API_KEY,
        }),
      ].filter((s): s is string => Boolean(s && s.length >= 4)),
    ),
  );
  const hooks = options.hooks ?? createDefaultArtifactHooks(config.baseUrl, extraSecrets);
  fs.mkdirSync(config.outputDir, { recursive: true });
  fs.mkdirSync(config.cacheDir, { recursive: true });

  // 1. Unified discovery, manifest validation, filtering & dependency detection
  const plan = prepareExecutionPlan({
    scope,
    requirementId: config.requirementId,
    manifest,
    specFiles: options.specFiles,
    specDir: options.specDir,
    caseIds: options.caseIds,
    tags: options.tags,
    grep: options.grep,
  });

  if (plan.missingRequiredCaseIds.length > 0) {
    throw new Error(
      `Manifest requires missing case_id(s) not found in specs: ${plan.missingRequiredCaseIds.join(', ')}`,
    );
  }

  const { docsByFile, selectedCases, needsBrowser, needsVisionModel, effectiveRequirementId } = plan;
  const startedAt = new Date().toISOString();
  const suiteStart = Date.now();

  // Terminate BEFORE login & browser launch when 0 cases match
  if (selectedCases.length === 0) {
    const emptySummary = buildSummaryReport({
      config,
      effectiveRequirementId,
      manifest,
      scope,
      needsBrowser: false,
      browserVersion: null,
      executionStatus: 'completed',
      plannedCaseCount: 0,
      startedAt,
      suiteStart,
      caseResults: [],
    });
    await persistSummaryReport(config.outputDir, emptySummary, hooks);
    return emptySummary;
  }

  // 2. Preflight checks
  if (!options.skipPreflight) {
    const preflight = await runPreflight({
      config,
      needsBrowser,
      needsVisionModel,
    });
    if (!preflight.ok) {
      const reasons = preflight.checks
        .filter((c) => !c.ok)
        .map((c) => `${c.name}: ${c.message}`)
        .join('; ');
      throw new Error(redactText(`Preflight failed: ${reasons}`, 1000, extraSecrets));
    }
  }

  // 3. Initialize isolated MidsceneAdapter
  const adapter = new MidsceneAdapter({ customNodes: options.customNodes });

  // 4. Authenticate via API-first AuthProvider BEFORE launching browser/recording
  const authProvider = options.authProvider ?? new CookieAuthProvider(config);
  const authResult = await authProvider.authenticate('default', config.baseUrl);
  const sharedCookies: E2eCookie[] = authResult.cookies;

  // Register every individual cookie value (from both Cookie mode and API login mode) for redaction
  for (const cookie of sharedCookies) {
    if (cookie.value && cookie.value.length >= 4 && !extraSecrets.includes(cookie.value)) {
      extraSecrets.push(cookie.value);
    }
  }

  // 5. Launch Chromium lazily ONLY if at least one selected case needs a browser
  let browser: Browser | null = null;
  if (needsBrowser) {
    browser = await chromium.launch({
      headless: true,
      chromiumSandbox: process.platform === "win32",
      ...(config.chromePath ? { executablePath: config.chromePath } : {}),
    });
  }

  const browserVersion = browser?.version() ?? null;
  const caseResults: E2eCaseResult[] = [];
  let suiteError: unknown = null;

  try {
    for (const c of selectedCases) {
      const doc = docsByFile.get(c.filePath)!;
      const caseDir = path.join(config.outputDir, 'cases', c.slug);
      fs.mkdirSync(caseDir, { recursive: true });

      const maxAttempts = 1 + c.retry;
      const attempts: E2eCaseAttempt[] = [];

      let finalStatus: E2eCaseResult['status'] = 'failed';
      let finalTraceId = '';
      let finalErrorSummary = '';
      let finalFailedRequests: FailedRequest[] = [];
      let finalConsoleErrors: string[] = [];
      let finalVideoStatus: E2eVideoStatus = 'not_recorded';
      let finalVideoPath: string | null = null;
      let finalScreenshotPath: string | null = null;
      let totalDurationMs = 0;

      for (let attemptIdx = 1; attemptIdx <= maxAttempts; attemptIdx++) {
        const attemptDir =
          maxAttempts > 1 ? path.join(caseDir, 'attempts', `attempt-${attemptIdx}`) : caseDir;
        fs.mkdirSync(attemptDir, { recursive: true });

        const traceId = makeTraceId(config.runId, c.slug, attemptIdx);
        const failedRequests: FailedRequest[] = [];
        const consoleErrors: string[] = [];
        const shouldRecordVideo =
          c.kind !== 'api_flow' && !c.sensitive && config.video !== 'off';

        let caseApi: ScopedApiClient | null = null;
        let browserContext: BrowserContext | null = null;
        let page: Page | null = null;
        let execContext: E2eExecutionContext | null = null;

        const attemptStart = Date.now();
        let attemptStatus: 'passed' | 'failed' | 'error' = 'failed';
        let attemptError = '';
        let screenshotPath: string | null = null;
        let videoStatus: E2eVideoStatus = 'not_recorded';
        let videoPath: string | null = null;

        try {
          caseApi = await createScopedApiClient(config.baseUrl, traceId, sharedCookies);

          if (c.kind !== 'api_flow' && browser) {
            browserContext = await browser.newContext({
              ...(shouldRecordVideo ? { recordVideo: { dir: attemptDir } } : {}),
            });
            if (sharedCookies.length > 0) {
              await browserContext.addCookies(sharedCookies);
            }
            page = await browserContext.newPage();

            if (hooks.onPageCreated) {
              await hooks.onPageCreated({ page, traceId, failedRequests, consoleErrors });
            }
          }

          execContext = {
            baseUrl: config.baseUrl,
            traceId,
            cacheId: c.caseId,
            api: caseApi,
            page,
            state: {},
            cacheDir: config.cacheDir,
            cacheStrategy: config.cacheStrategy,
            openaiApiKey: config.openaiApiKey,
          };

          // Write normalized single-case YAML into attemptDir (never touches business repo)
          const normalizedYaml = buildNormalizedSingleCaseYaml(doc, c);
          const normYamlPath = path.join(attemptDir, '.normalized.spec.yaml');
          fs.writeFileSync(normYamlPath, normalizedYaml, 'utf-8');

          const collected = adapter.collectDocument(c.filePath, normYamlPath, process.env);
          const execRes = await adapter.runDocument(collected, execContext, {
            onBeforeTeardownFailure: async (errSummary) => {
              const safeErr = redactText(errSummary, 1000, extraSecrets);
              if (hooks.onFailureBeforeTeardown) {
                const res = await hooks.onFailureBeforeTeardown({
                  page,
                  attemptDir,
                  outputDir: config.outputDir,
                  caseId: c.caseId,
                  attempt: attemptIdx,
                  traceId,
                  sensitive: c.sensitive,
                  errorSummary: safeErr,
                  failedRequests,
                  consoleErrors,
                });
                screenshotPath = res.screenshotPath;
              }
            },
          });
          attemptStatus = execRes.status;
          attemptError = redactText(execRes.errorSummary, 1000, extraSecrets);
        } catch (err) {
          // P1-3: Classify setup/parse/infrastructure errors as 'error' and preserve completed cases
          attemptStatus = 'error';
          const rawMsg = (err as Error)?.message || String(err);
          attemptError = redactText(rawMsg, 1000, extraSecrets);
          if (hooks.onFailureBeforeTeardown) {
            const res = await hooks
              .onFailureBeforeTeardown({
                page,
                attemptDir,
                outputDir: config.outputDir,
                caseId: c.caseId,
                attempt: attemptIdx,
                traceId,
                sensitive: c.sensitive,
                errorSummary: attemptError,
                failedRequests,
                consoleErrors,
              })
              .catch(() => ({ screenshotPath: null }));
            screenshotPath = res.screenshotPath;
          }
        } finally {
          if (execContext) {
            await adapter.destroyAgent(execContext).catch(() => {});
          }

          if (hooks.onFinalizeVideo) {
            const vidRes = await hooks
              .onFinalizeVideo({
                page,
                browserContext,
                attemptDir,
                outputDir: config.outputDir,
                shouldRecordVideo,
                attemptPassed: attemptStatus === 'passed',
                videoStrategy: config.video,
              })
              .catch(() => ({ videoStatus: 'record_failed' as E2eVideoStatus, videoPath: null }));
            videoStatus = vidRes.videoStatus;
            videoPath = vidRes.videoPath;
          } else {
            if (page) await page.close().catch(() => {});
            if (browserContext) await browserContext.close().catch(() => {});
          }

          if (caseApi) {
            await caseApi.dispose().catch(() => {});
          }
        }

        const attemptDurationMs = Date.now() - attemptStart;
        totalDurationMs += attemptDurationMs;

        attempts.push({
          attempt: attemptIdx,
          status: attemptStatus,
          duration_ms: attemptDurationMs,
          trace_id: traceId,
          error_summary: attemptError,
          video_status: videoStatus,
          video_path: videoPath,
          screenshot_path: screenshotPath,
        });

        finalStatus = attemptStatus;
        finalTraceId = traceId;
        finalErrorSummary = attemptError;
        finalFailedRequests = failedRequests;
        finalConsoleErrors = consoleErrors;
        finalVideoStatus = videoStatus;
        finalVideoPath = videoPath;
        finalScreenshotPath = screenshotPath;

        if (attemptStatus === 'passed') break;
      }

      caseResults.push({
        case_id: c.caseId,
        slug: c.slug,
        name: c.name,
        ac_ids: c.acIds,
        tags: c.tags,
        kind: c.kind,
        sensitive: c.sensitive,
        status: finalStatus,
        duration_ms: totalDurationMs,
        trace_id: finalTraceId,
        error_summary: finalErrorSummary,
        failed_requests: finalFailedRequests,
        console_errors: finalConsoleErrors,
        video_status: finalVideoStatus,
        video_path: finalVideoPath,
        screenshot_path: finalScreenshotPath,
        attempts,
      });
    }
  } catch (err) {
    suiteError = err;
  } finally {
    if (browser) await browser.close().catch(() => {});
  }

  // Construct summary ONCE so returned object and persisted file are identical,
  // and propagate persistence errors instead of swallowing them.
  const summary = buildSummaryReport({
    config,
    effectiveRequirementId,
    manifest,
    scope,
    needsBrowser,
    browserVersion,
    executionStatus: suiteError ? 'interrupted' : 'completed',
    plannedCaseCount: selectedCases.length,
    startedAt,
    suiteStart,
    caseResults,
  });

  await persistSummaryReport(config.outputDir, summary, hooks);

  if (suiteError) {
    throw suiteError;
  }

  return summary;
}
