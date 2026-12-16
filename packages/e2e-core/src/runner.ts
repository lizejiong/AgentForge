import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import {
  chromium,
  request as pwRequest,
  type Browser,
  type BrowserContext,
  type Page,
} from 'playwright-core';
import { CookieAuthProvider, cookiesToHeader } from './auth.js';
import { E2eEnvConfig } from './env.js';
import { filterCases } from './filter.js';
import {
  E2eExecutionContext,
  MidsceneAdapter,
  type NodeDefinition,
} from './midscene-adapter.js';
import { runPreflight } from './preflight.js';
import { createDefaultArtifactHooks } from './reporter.js';
import {
  buildNormalizedSingleCaseYaml,
  discoverSpecFiles,
  parseSpecFile,
  type ParsedSpecDocument,
} from './spec-parser.js';
import {
  AcceptanceManifestV1,
  AuthProvider,
  DiscoveredCase,
  E2eCaseAttempt,
  E2eCaseResult,
  E2eCookie,
  E2eCounts,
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

export async function runE2eSuite(options: RunE2eSuiteOptions): Promise<E2eSummaryReportV1> {
  const { config, scope, manifest = null } = options;
  const hooks = options.hooks ?? createDefaultArtifactHooks(config.baseUrl);
  fs.mkdirSync(config.outputDir, { recursive: true });
  fs.mkdirSync(config.cacheDir, { recursive: true });

  // 1. Discover & parse YAML spec files
  const specFiles = options.specFiles ?? discoverSpecFiles(options.specDir ?? path.join(process.cwd(), 'e2e', 'specs'));
  const docsByFile = new Map<string, ParsedSpecDocument>();
  const allCases: DiscoveredCase[] = [];
  for (const f of specFiles) {
    const parsed = parseSpecFile(f);
    docsByFile.set(f, parsed);
    allCases.push(...parsed.cases);
  }

  // 2. Filter cases deterministically
  const selectedCases = filterCases(allCases, {
    scope,
    requirementId: config.requirementId || manifest?.requirement_id,
    manifest,
    caseIds: options.caseIds,
    tags: options.tags,
    grep: options.grep,
  });

  const needsBrowser = selectedCases.some((c) => c.kind !== 'api_flow');
  const needsVisionModel = selectedCases.some((c) => c.kind !== 'api_flow' && c.usesMidsceneAi);

  // 3. Preflight checks
  if (!options.skipPreflight) {
    const preflight = await runPreflight({
      config,
      needsBrowser,
      needsVisionModel,
    });
    if (!preflight.ok) {
      const reasons = preflight.checks.filter((c) => !c.ok).map((c) => `${c.name}: ${c.message}`).join('; ');
      throw new Error(`Preflight failed: ${reasons}`);
    }
  }

  // 4. Initialize isolated MidsceneAdapter
  const adapter = new MidsceneAdapter({ customNodes: options.customNodes });

  // 5. Authenticate via API-first AuthProvider BEFORE launching browser/recording
  const authProvider = options.authProvider ?? new CookieAuthProvider(config);
  const authResult = await authProvider.authenticate('default', config.baseUrl);
  const sharedCookies: E2eCookie[] = authResult.cookies;

  // 6. Launch Chromium lazily ONLY if at least one selected case needs a browser
  let browser: Browser | null = null;
  if (needsBrowser) {
    browser = await chromium.launch({
      headless: true,
      ...(config.chromePath ? { executablePath: config.chromePath } : {}),
    });
  }

  const startedAt = new Date().toISOString();
  const suiteStart = Date.now();
  const caseResults: E2eCaseResult[] = [];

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

        const cookieHeader = cookiesToHeader(sharedCookies);
        const caseApi = await pwRequest.newContext({
          baseURL: config.baseUrl,
          extraHTTPHeaders: {
            'X-Trace-Id': traceId,
            ...(cookieHeader ? { Cookie: cookieHeader } : {}),
          },
        });

        const shouldRecordVideo =
          c.kind !== 'api_flow' && !c.sensitive && config.video !== 'off';

        let browserContext: BrowserContext | null = null;
        let page: Page | null = null;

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

        const execContext: E2eExecutionContext = {
          baseUrl: config.baseUrl,
          traceId,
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

        const attemptStart = Date.now();
        let attemptPassed = false;
        let attemptError = '';
        let screenshotPath: string | null = null;
        let videoStatus: E2eVideoStatus = 'not_recorded';
        let videoPath: string | null = null;

        try {
          const collected = adapter.collectDocument(c.filePath, normYamlPath, process.env);
          const execRes = await adapter.runDocument(collected, execContext, {
            onBeforeTeardownFailure: async (errSummary) => {
              if (hooks.onFailureBeforeTeardown) {
                const res = await hooks.onFailureBeforeTeardown({
                  page,
                  attemptDir,
                  outputDir: config.outputDir,
                  caseId: c.caseId,
                  attempt: attemptIdx,
                  traceId,
                  errorSummary: errSummary,
                  failedRequests,
                  consoleErrors,
                });
                screenshotPath = res.screenshotPath;
              }
            },
          });
          attemptPassed = execRes.passed;
          attemptError = execRes.errorSummary;
        } finally {
          await adapter.destroyAgent(execContext);

          if (hooks.onFinalizeVideo) {
            const vidRes = await hooks.onFinalizeVideo({
              page,
              browserContext,
              attemptDir,
              outputDir: config.outputDir,
              shouldRecordVideo,
              attemptPassed,
              videoStrategy: config.video,
            });
            videoStatus = vidRes.videoStatus;
            videoPath = vidRes.videoPath;
          } else {
            if (page) await page.close().catch(() => {});
            if (browserContext) await browserContext.close().catch(() => {});
          }

          await caseApi.dispose().catch(() => {});
        }

        const attemptDurationMs = Date.now() - attemptStart;
        totalDurationMs += attemptDurationMs;

        attempts.push({
          attempt: attemptIdx,
          status: attemptPassed ? 'passed' : 'failed',
          duration_ms: attemptDurationMs,
          trace_id: traceId,
          error_summary: attemptError,
          video_status: videoStatus,
          video_path: videoPath,
          screenshot_path: screenshotPath,
        });

        finalStatus = attemptPassed ? 'passed' : 'failed';
        finalTraceId = traceId;
        finalErrorSummary = attemptError;
        finalFailedRequests = failedRequests;
        finalConsoleErrors = consoleErrors;
        finalVideoStatus = videoStatus;
        finalVideoPath = videoPath;
        finalScreenshotPath = screenshotPath;

        if (attemptPassed) break;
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
  } finally {
    if (browser) await browser.close().catch(() => {});
  }

  const counts: E2eCounts = {
    total: caseResults.length,
    passed: caseResults.filter((r) => r.status === 'passed').length,
    failed: caseResults.filter((r) => r.status === 'failed').length,
    skipped: caseResults.filter((r) => r.status === 'skipped').length,
    error: caseResults.filter((r) => r.status === 'error').length,
  };

  const summary: E2eSummaryReportV1 = E2eSummaryReportV1Schema.parse({
    schema_version: REPORT_SCHEMA_VERSION,
    e2e_run_id: config.runId,
    requirement_id: config.requirementId || manifest?.requirement_id || '',
    repo_id: manifest?.repo_id ?? null,
    scope,
    base_url: config.baseUrl,
    auth_mode: config.authMode,
    browser_launched: needsBrowser,
    snapshot: manifest?.snapshot ?? null,
    started_at: startedAt,
    finished_at: new Date().toISOString(),
    duration_ms: Date.now() - suiteStart,
    counts,
    cases: caseResults,
  });

  if (hooks.onWriteReport) {
    await hooks.onWriteReport(config.outputDir, summary);
  } else {
    fs.writeFileSync(path.join(config.outputDir, 'summary.json'), JSON.stringify(summary, null, 2), 'utf-8');
  }

  return summary;
}
