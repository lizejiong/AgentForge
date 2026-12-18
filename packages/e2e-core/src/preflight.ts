import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createRequire } from 'node:module';
import { chromium } from 'playwright-core';
import { E2eEnvConfig } from './env.js';

export interface PreflightOptions {
  config: E2eEnvConfig;
  needsBrowser: boolean;
  needsVisionModel: boolean;
  timeoutMs?: number;
  nodeVersion?: string;
  skipReachability?: boolean;
}

export interface PreflightCheckResult {
  name: string;
  ok: boolean;
  message: string;
}

export interface PreflightReport {
  ok: boolean;
  checks: PreflightCheckResult[];
}

export function isNodeVersionSupported(version: string): boolean {
  const cleaned = version.replace(/^v/, '');
  const [major, minor] = cleaned.split('.').map((n) => Number.parseInt(n, 10));
  if (Number.isNaN(major) || Number.isNaN(minor)) return false;
  if (major > 22) return true;
  if (major === 22 && minor >= 19) return true;
  return false;
}

export function hasPlaywrightFfmpeg(): boolean {
  const require = createRequire(import.meta.url);
  const root = path.dirname(require.resolve('playwright-core/package.json'));
  const configured = process.env.PLAYWRIGHT_BROWSERS_PATH;
  const fallback = process.platform === 'win32'
    ? path.join(process.env.LOCALAPPDATA || path.join(os.homedir(), 'AppData', 'Local'), 'ms-playwright')
    : process.platform === 'darwin'
      ? path.join(os.homedir(), 'Library', 'Caches', 'ms-playwright')
      : path.join(process.env.XDG_CACHE_HOME || path.join(os.homedir(), '.cache'), 'ms-playwright');
  const cacheDir = configured === '0' ? path.join(root, '.local-browsers') : (configured || fallback);
  const metadata = require(path.join(root, 'browsers.json')) as {
    browsers: { name: string; revision: string }[];
  };
  const ffmpeg = metadata.browsers.find((x) => x.name === 'ffmpeg');
  if (!ffmpeg) return false;
  const dir = path.join(cacheDir, `ffmpeg-${ffmpeg.revision}`);
  try {
    return fs.readdirSync(dir, { withFileTypes: true }).some((item) =>
      item.isFile() && /^ffmpeg-(win64\.exe|linux|mac)$/.test(item.name));
  } catch {
    return false;
  }
}

export async function runPreflight(options: PreflightOptions): Promise<PreflightReport> {
  const checks: PreflightCheckResult[] = [];
  const nodeVer = options.nodeVersion ?? process.versions.node;

  // 1. Node engine version check (>=22.19.0)
  const nodeOk = isNodeVersionSupported(nodeVer);
  checks.push({
    name: 'node_version',
    ok: nodeOk,
    message: nodeOk
      ? `Node v${nodeVer} satisfies >=22.19.0`
      : `Node v${nodeVer} is below required >=22.19.0 (required by @midscene/web & undici)`,
  });

  // 2. Conditional OPENAI_API_KEY check (only required when Midscene AI UI steps are selected)
  if (options.needsVisionModel) {
    const hasKey = Boolean(options.config.openaiApiKey);
    checks.push({
      name: 'vision_model_api_key',
      ok: hasKey,
      message: hasKey
        ? 'OPENAI_API_KEY is configured for Midscene vision steps'
        : 'OPENAI_API_KEY is required when executing Midscene AI visual steps',
    });
  } else {
    checks.push({
      name: 'vision_model_api_key',
      ok: true,
      message: 'Skipped (no Midscene AI visual steps selected)',
    });
  }

  if (options.needsBrowser) {
    const executable = options.config.chromePath ?? chromium.executablePath();
    const installed = fs.existsSync(executable);
    checks.push({
      name: 'chromium',
      ok: installed,
      message: installed ? `Chromium found at ${executable}` : 'Run af e2e setup to install Chromium.',
    });
  }

  // 3. Playwright ffmpeg check when browser video recording is enabled
  if (options.needsBrowser && options.config.video !== 'off') {
    const ffmpegOk = hasPlaywrightFfmpeg();
    checks.push({
      name: 'playwright_ffmpeg',
      ok: ffmpegOk,
      message: ffmpegOk
        ? 'Playwright ffmpeg binary detected for video recording'
        : 'Playwright ffmpeg binary not found; run `npx playwright-core install ffmpeg` or set E2E_VIDEO=off',
    });
  } else {
    checks.push({
      name: 'playwright_ffmpeg',
      ok: true,
      message: 'Skipped (browser video recording not needed)',
    });
  }

  // 4. Base URL reachability check
  if (!options.skipReachability) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), options.timeoutMs ?? 5000);
    try {
      const resp = await fetch(options.config.baseUrl, {
        method: 'GET',
        redirect: 'manual',
        signal: controller.signal,
      });
      checks.push({
        name: 'base_url_reachable',
        ok: true,
        message: `Reachable (${options.config.baseUrl} -> HTTP ${resp.status})`,
      });
    } catch (err) {
      checks.push({
        name: 'base_url_reachable',
        ok: false,
        message: `Failed to reach ${options.config.baseUrl}: ${(err as Error).message}`,
      });
    } finally {
      clearTimeout(timer);
    }
  }

  return {
    ok: checks.every((c) => c.ok),
    checks,
  };
}
