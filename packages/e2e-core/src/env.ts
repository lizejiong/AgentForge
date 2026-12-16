import crypto from 'node:crypto';
import path from 'node:path';
import { E2eAuthMode } from './types.js';

export type CacheStrategy = 'read-write' | 'read-only' | 'off';
export type VideoStrategy = 'on' | 'retain-on-failure' | 'off';

export interface E2eEnvConfig {
  baseUrl: string;
  runId: string;
  requirementId: string;
  outputDir: string;
  cacheDir: string;
  cacheStrategy: CacheStrategy;
  video: VideoStrategy;
  authMode: E2eAuthMode;
  authCookie?: string;
  loginUrl?: string;
  authUser?: string;
  authPass?: string;
  openaiApiKey?: string;
  openaiBaseUrl?: string;
  midsceneModelName?: string;
  chromePath?: string;
}

export interface ParseEnvOptions {
  env?: NodeJS.ProcessEnv;
  cwd?: string;
  overrides?: {
    baseUrl?: string;
    runId?: string;
    requirementId?: string;
    outputDir?: string;
    cacheDir?: string;
  };
}

function parseCacheStrategy(raw?: string): CacheStrategy {
  if (!raw || raw === 'read-write') return 'read-write';
  if (raw === 'read-only' || raw === 'off') return raw;
  throw new Error(`Invalid E2E_CACHE_STRATEGY: ${raw}`);
}

function parseVideoStrategy(raw?: string): VideoStrategy {
  if (!raw || raw === 'on') return 'on';
  if (raw === 'retain-on-failure' || raw === 'off') return raw;
  throw new Error(`Invalid E2E_VIDEO: ${raw}`);
}

export function generateRunId(now: Date = new Date()): string {
  const stamp = now.toISOString().replace(/[-:T.Z]/g, '').slice(0, 14);
  const rand = crypto.randomBytes(3).toString('hex');
  return `e2e-${stamp}-${rand}`;
}

export function parseE2eEnv(options: ParseEnvOptions = {}): E2eEnvConfig {
  const env = options.env ?? process.env;
  const cwd = options.cwd ?? process.cwd();
  const ov = options.overrides ?? {};

  const baseUrl = (ov.baseUrl ?? env.E2E_BASE_URL ?? '').trim();
  if (!baseUrl) {
    throw new Error('E2E_BASE_URL is required');
  }
  let parsedUrl: URL;
  try {
    parsedUrl = new URL(baseUrl);
  } catch {
    throw new Error(`Invalid E2E_BASE_URL: ${baseUrl}`);
  }
  if (!['http:', 'https:'].includes(parsedUrl.protocol)) {
    throw new Error(`E2E_BASE_URL must use http or https protocol: ${baseUrl}`);
  }

  const runId = (ov.runId ?? env.E2E_RUN_ID ?? '').trim() || generateRunId();
  const requirementId = (ov.requirementId ?? env.E2E_REQUIREMENT_ID ?? '').trim();

  const rawOutputDir = (ov.outputDir ?? env.E2E_OUTPUT_DIR ?? '').trim();
  const outputDir = rawOutputDir
    ? path.resolve(cwd, rawOutputDir)
    : path.resolve(cwd, 'e2e', 'reports', runId);

  const rawCacheDir = (ov.cacheDir ?? env.E2E_CACHE_DIR ?? '').trim();
  const cacheDir = rawCacheDir
    ? path.resolve(cwd, rawCacheDir)
    : path.resolve(cwd, 'e2e', '.midscene_cache');

  const authCookie = env.E2E_AUTH_COOKIE?.trim() || undefined;
  const loginUrl = env.E2E_LOGIN_URL?.trim() || undefined;
  const authUser = env.E2E_AUTH_USER?.trim() || undefined;
  const authPass = env.E2E_AUTH_PASS || undefined;

  let authMode: E2eAuthMode = 'none';
  if (authCookie) {
    authMode = 'cookie';
  } else if (loginUrl && authUser && authPass) {
    authMode = 'password';
  } else if (loginUrl || authUser || authPass) {
    throw new Error('Password auth requires E2E_LOGIN_URL, E2E_AUTH_USER, and E2E_AUTH_PASS');
  }

  return {
    baseUrl: baseUrl.replace(/\/+$/, ''),
    runId,
    requirementId,
    outputDir,
    cacheDir,
    cacheStrategy: parseCacheStrategy(env.E2E_CACHE_STRATEGY?.trim()),
    video: parseVideoStrategy(env.E2E_VIDEO?.trim()),
    authMode,
    authCookie,
    loginUrl,
    authUser,
    authPass,
    openaiApiKey: env.OPENAI_API_KEY?.trim() || undefined,
    openaiBaseUrl: env.OPENAI_BASE_URL?.trim() || undefined,
    midsceneModelName: env.MIDSCENE_MODEL_NAME?.trim() || undefined,
    chromePath: env.E2E_CHROME_PATH?.trim() || undefined,
  };
}
