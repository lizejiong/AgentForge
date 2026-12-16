import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import type { BrowserContext, Page } from 'playwright-core';
import { E2eEnvConfig } from './env.js';
import type { AttemptArtifactHooks } from './runner.js';
import { attachPageTracing, redactText } from './trace.js';
import {
  E2eSummaryReportV1,
  E2eSummaryReportV1Schema,
  E2eVideoStatus,
  FailedRequest,
} from './types.js';

export function writeFileAtomic(targetPath: string, content: string): void {
  const dir = path.dirname(targetPath);
  fs.mkdirSync(dir, { recursive: true });
  const tmpPath = path.join(
    dir,
    `.${path.basename(targetPath)}.${process.pid}.${crypto.randomBytes(4).toString('hex')}.tmp`,
  );
  try {
    fs.writeFileSync(tmpPath, content, 'utf-8');
    fs.renameSync(tmpPath, targetPath);
  } catch (err) {
    if (fs.existsSync(tmpPath)) {
      fs.rmSync(tmpPath, { force: true });
    }
    throw err;
  }
}

export function writeSummaryReportAtomic(outputDir: string, summary: E2eSummaryReportV1): void {
  const validated = E2eSummaryReportV1Schema.parse(summary);
  writeFileAtomic(path.join(outputDir, 'summary.json'), `${JSON.stringify(validated, null, 2)}\n`);
}

export async function captureFailureEvidence(args: {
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
  extraSecrets?: readonly (string | undefined)[];
}): Promise<{ screenshotPath: string | null }> {
  let screenshotPath: string | null = null;
  let screenshotSkippedReason: string | undefined;

  // P1-6: Sensitive cases disable failure screenshots by default
  if (args.sensitive) {
    screenshotSkippedReason = 'sensitive_case';
  } else if (args.page && !args.page.isClosed()) {
    const shotFile = path.join(args.attemptDir, 'failure.png');
    try {
      await args.page.screenshot({ path: shotFile, fullPage: true });
      screenshotPath = path.relative(args.outputDir, shotFile).replace(/\\/g, '/');
    } catch {
      screenshotPath = null;
    }
  }

  const meta: Record<string, unknown> = {
    case_id: args.caseId,
    attempt: args.attempt,
    trace_id: args.traceId,
    sensitive: args.sensitive,
    error_summary: redactText(args.errorSummary, 1000, args.extraSecrets),
    failed_requests: args.failedRequests,
    console_errors: args.consoleErrors,
  };
  if (screenshotSkippedReason) {
    meta.screenshot_skipped_reason = screenshotSkippedReason;
  }
  writeFileAtomic(path.join(args.attemptDir, 'meta.json'), `${JSON.stringify(meta, null, 2)}\n`);

  return { screenshotPath };
}

export async function finalizeAttemptVideo(args: {
  page: Page | null;
  browserContext: BrowserContext | null;
  attemptDir: string;
  outputDir: string;
  shouldRecordVideo: boolean;
  attemptPassed: boolean;
  videoStrategy: E2eEnvConfig['video'];
}): Promise<{ videoStatus: E2eVideoStatus; videoPath: string | null }> {
  let rawVideoPath: string | null = null;
  const video = args.page && args.shouldRecordVideo ? args.page.video() : null;
  if (args.page) {
    await args.page.close().catch(() => {});
  }
  if (args.browserContext) {
    await args.browserContext.close().catch(() => {});
  }
  if (video) {
    rawVideoPath = await video.path().catch(() => null);
  }

  if (!args.shouldRecordVideo) {
    return { videoStatus: 'not_recorded', videoPath: null };
  }

  if (!rawVideoPath || !fs.existsSync(rawVideoPath)) {
    return { videoStatus: 'record_failed', videoPath: null };
  }

  if (args.videoStrategy === 'retain-on-failure' && args.attemptPassed) {
    fs.rmSync(rawVideoPath, { force: true });
    return { videoStatus: 'not_recorded', videoPath: null };
  }

  const targetVideo = path.join(args.attemptDir, 'recording.webm');
  if (path.resolve(rawVideoPath) !== path.resolve(targetVideo)) {
    fs.renameSync(rawVideoPath, targetVideo);
  }
  const relPath = path.relative(args.outputDir, targetVideo).replace(/\\/g, '/');
  return { videoStatus: 'playable', videoPath: relPath };
}

export function createDefaultArtifactHooks(
  baseUrl: string,
  extraSecrets: readonly (string | undefined)[] = [],
): AttemptArtifactHooks {
  return {
    onPageCreated: async ({ page, traceId, failedRequests, consoleErrors }) => {
      await attachPageTracing({
        page,
        baseUrl,
        traceId,
        failedRequests,
        consoleErrors,
        extraSecrets,
      });
    },
    onFailureBeforeTeardown: async (args) =>
      captureFailureEvidence({ ...args, extraSecrets }),
    onFinalizeVideo: async (args) => finalizeAttemptVideo(args),
    onWriteReport: async (outputDir, summary) => {
      writeSummaryReportAtomic(outputDir, summary);
    },
  };
}
