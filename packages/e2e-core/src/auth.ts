import {
  request as pwRequest,
  type APIRequestContext,
  type APIResponse,
} from 'playwright-core';
import { E2eEnvConfig } from './env.js';
import { AuthProvider, E2eCookie } from './types.js';

const REDIRECT_STATUSES = new Set([301, 302, 303, 307, 308]);
const MAX_REDIRECTS = 5;

export function parseCookieString(rawCookie: string, baseUrl: string): E2eCookie[] {
  const origin = new URL(baseUrl);
  const cookies: E2eCookie[] = [];
  for (const part of rawCookie.split(';')) {
    const trimmed = part.trim();
    if (!trimmed) continue;
    const eq = trimmed.indexOf('=');
    if (eq <= 0) continue;
    const name = trimmed.slice(0, eq).trim();
    const value = trimmed.slice(eq + 1).trim();
    if (!name) continue;
    cookies.push({
      name,
      value,
      domain: origin.hostname,
      path: '/',
      secure: origin.protocol === 'https:',
    });
  }
  return cookies;
}

export function parseSetCookieHeader(setCookieHeader: string, baseUrl: string): E2eCookie | null {
  const origin = new URL(baseUrl);
  const segments = setCookieHeader.split(';').map((s) => s.trim()).filter(Boolean);
  if (segments.length === 0) return null;

  const [pair, ...attrs] = segments;
  const eq = pair.indexOf('=');
  if (eq <= 0) return null;

  const cookie: E2eCookie = {
    name: pair.slice(0, eq).trim(),
    value: pair.slice(eq + 1).trim(),
    domain: origin.hostname,
    path: '/',
    httpOnly: false,
    secure: origin.protocol === 'https:',
  };

  for (const attr of attrs) {
    const [rawKey, ...rest] = attr.split('=');
    const key = rawKey.trim().toLowerCase();
    const val = rest.join('=').trim();
    if (key === 'httponly') {
      cookie.httpOnly = true;
    } else if (key === 'secure') {
      cookie.secure = true;
    } else if (key === 'path' && val) {
      cookie.path = val;
    } else if (key === 'domain' && val) {
      const normalizedDomain = val.replace(/^\./, '');
      if (
        origin.hostname === normalizedDomain ||
        origin.hostname.endsWith(`.${normalizedDomain}`)
      ) {
        cookie.domain = normalizedDomain;
      }
    } else if (key === 'samesite' && val) {
      const lower = val.toLowerCase();
      if (lower === 'strict') cookie.sameSite = 'Strict';
      else if (lower === 'lax') cookie.sameSite = 'Lax';
      else if (lower === 'none') cookie.sameSite = 'None';
    } else if (key === 'max-age' && val) {
      const sec = Number.parseInt(val, 10);
      if (!Number.isNaN(sec)) {
        cookie.expires = Math.floor(Date.now() / 1000) + sec;
      }
    }
  }

  return cookie;
}

export function matchesCookiePath(targetPath: string, cookiePath: string): boolean {
  const normalizedCookiePath = cookiePath || '/';
  if (targetPath === normalizedCookiePath) {
    return true;
  }
  if (normalizedCookiePath.endsWith('/')) {
    return targetPath.startsWith(normalizedCookiePath);
  }
  return targetPath.startsWith(`${normalizedCookiePath}/`);
}

export function cookiesMatchingUrl(cookies: readonly E2eCookie[], targetUrl: URL, baseOrigin: string): string {
  // Strict same-origin guard: never attach auth cookies to third-party origins
  if (targetUrl.origin !== baseOrigin) {
    return '';
  }
  const nowSec = Math.floor(Date.now() / 1000);
  const matched = cookies.filter((c) => {
    if (c.expires !== undefined && c.expires < nowSec) return false;
    if (c.secure && targetUrl.protocol !== 'https:') return false;
    if (!matchesCookiePath(targetUrl.pathname, c.path || '/')) return false;
    if (c.domain) {
      const host = targetUrl.hostname;
      if (host !== c.domain && !host.endsWith(`.${c.domain}`)) return false;
    }
    return true;
  });
  return matched.map((c) => `${c.name}=${c.value}`).join('; ');
}

export interface ScopedApiRequestOptions {
  data?: unknown;
  headers?: Record<string, string>;
  params?: Record<string, string | number | boolean>;
  timeout?: number;
}

function stripCredentialHeaders(headers: Record<string, string> = {}): Record<string, string> {
  const clean: Record<string, string> = {};
  for (const [k, v] of Object.entries(headers)) {
    const lk = k.toLowerCase();
    if (lk === 'cookie' || lk === 'x-trace-id' || lk === 'authorization') {
      continue;
    }
    clean[k] = v;
  }
  return clean;
}

/**
 * Memory-only same-origin API client wrapping Playwright's APIRequestContext.
 * Never sets a global Cookie header; attaches Cookie and X-Trace-Id ONLY to requests
 * targeting the configured same-origin E2E_BASE_URL, and prevents credential leakage
 * across cross-origin HTTP redirects.
 */
export class ScopedApiClient {
  private readonly raw: APIRequestContext;
  private readonly baseUrl: string;
  private readonly baseOrigin: string;
  private readonly traceId: string;
  private readonly cookies: E2eCookie[];

  constructor(
    raw: APIRequestContext,
    baseUrl: string,
    traceId: string,
    cookies: readonly E2eCookie[],
  ) {
    this.raw = raw;
    this.baseUrl = baseUrl;
    this.baseOrigin = new URL(baseUrl).origin;
    this.traceId = traceId;
    this.cookies = cookies.map((c) => ({ ...c }));
  }

  private buildHeaders(resolved: URL, extra?: Record<string, string>): Record<string, string> {
    if (resolved.origin !== this.baseOrigin) {
      return stripCredentialHeaders(extra);
    }
    const headers: Record<string, string> = { ...(extra ?? {}) };
    headers['X-Trace-Id'] = headers['X-Trace-Id'] || this.traceId;
    const cookieStr = cookiesMatchingUrl(this.cookies, resolved, this.baseOrigin);
    if (cookieStr && !headers.Cookie && !headers.cookie) {
      headers.Cookie = cookieStr;
    }
    return headers;
  }

  private async requestWithSafeRedirects(
    method: string,
    urlOrPath: string,
    opts?: ScopedApiRequestOptions,
  ): Promise<APIResponse> {
    let currentUrl = new URL(urlOrPath, `${this.baseUrl}/`);
    let currentMethod = method.toUpperCase();
    let currentOpts: ScopedApiRequestOptions = { ...(opts ?? {}) };

    for (let hop = 0; hop <= MAX_REDIRECTS; hop++) {
      const resp = await this.raw.fetch(currentUrl.toString(), {
        ...currentOpts,
        method: currentMethod,
        headers: this.buildHeaders(currentUrl, currentOpts.headers),
        maxRedirects: 0,
      });

      const status = resp.status();
      const location = resp.headers()['location'];
      if (!REDIRECT_STATUSES.has(status) || !location) {
        return resp;
      }

      const nextUrl = new URL(location, currentUrl);
      const isCrossOrigin = nextUrl.origin !== this.baseOrigin;

      if (isCrossOrigin) {
        // Never forward non-GET/mutating requests or credentials across origins on redirect
        if (
          (status === 307 || status === 308) &&
          currentMethod !== 'GET' &&
          currentMethod !== 'HEAD'
        ) {
          throw new Error(
            `Refusing cross-origin ${status} redirect for ${currentMethod} request to ${nextUrl.origin}`,
          );
        }
        currentOpts = {
          timeout: currentOpts.timeout,
          headers: stripCredentialHeaders(currentOpts.headers),
        };
        if (status === 301 || status === 302 || status === 303) {
          currentMethod = 'GET';
        }
      } else if (status === 301 || status === 302 || status === 303) {
        currentMethod = 'GET';
        currentOpts = {
          timeout: currentOpts.timeout,
          headers: currentOpts.headers,
        };
      }

      currentUrl = nextUrl;
    }

    throw new Error(`Exceeded maximum redirects (${MAX_REDIRECTS}) for ${urlOrPath}`);
  }

  public async get(url: string, opts?: ScopedApiRequestOptions): Promise<APIResponse> {
    return this.requestWithSafeRedirects('GET', url, opts);
  }

  public async post(url: string, opts?: ScopedApiRequestOptions): Promise<APIResponse> {
    return this.requestWithSafeRedirects('POST', url, opts);
  }

  public async put(url: string, opts?: ScopedApiRequestOptions): Promise<APIResponse> {
    return this.requestWithSafeRedirects('PUT', url, opts);
  }

  public async patch(url: string, opts?: ScopedApiRequestOptions): Promise<APIResponse> {
    return this.requestWithSafeRedirects('PATCH', url, opts);
  }

  public async delete(url: string, opts?: ScopedApiRequestOptions): Promise<APIResponse> {
    return this.requestWithSafeRedirects('DELETE', url, opts);
  }

  public async fetch(url: string, opts?: ScopedApiRequestOptions & { method?: string }): Promise<APIResponse> {
    return this.requestWithSafeRedirects(opts?.method ?? 'GET', url, opts);
  }

  public async dispose(): Promise<void> {
    await this.raw.dispose();
  }
}

export async function createScopedApiClient(
  baseUrl: string,
  traceId: string,
  cookies: readonly E2eCookie[],
): Promise<ScopedApiClient> {
  const raw = await pwRequest.newContext({ baseURL: baseUrl });
  return new ScopedApiClient(raw, baseUrl, traceId, cookies);
}

/**
 * Default Phase 1 AuthProvider supporting Cookie and API-first Password login.
 * Credentials are strictly kept in memory and never persisted to disk or storageState.
 */
export class CookieAuthProvider implements AuthProvider {
  private readonly config: E2eEnvConfig;

  constructor(config: E2eEnvConfig) {
    this.config = config;
  }

  public async authenticate(_role: string, baseUrl: string): Promise<{ cookies: E2eCookie[] }> {
    if (this.config.authMode === 'none') {
      return { cookies: [] };
    }

    if (this.config.authMode === 'cookie' && this.config.authCookie) {
      return { cookies: parseCookieString(this.config.authCookie, baseUrl) };
    }

    if (
      this.config.authMode === 'password' &&
      this.config.loginUrl &&
      this.config.authUser &&
      this.config.authPass
    ) {
      const baseOrigin = new URL(baseUrl).origin;
      const loginTarget = new URL(this.config.loginUrl, `${baseUrl}/`);
      if (loginTarget.origin !== baseOrigin) {
        throw new Error(
          `Refusing to send login credentials to non-same-origin URL: ${loginTarget.origin}`,
        );
      }

      const apiCtx = await pwRequest.newContext({ baseURL: baseUrl });
      try {
        const resp = await apiCtx.post(loginTarget.toString(), {
          data: {
            username: this.config.authUser,
            password: this.config.authPass,
          },
          maxRedirects: 0,
        });
        if (REDIRECT_STATUSES.has(resp.status())) {
          const location = resp.headers()['location'];
          if (location) {
            const redirectTarget = new URL(location, loginTarget);
            if (redirectTarget.origin !== baseOrigin) {
              throw new Error(
                `Refusing cross-origin redirect during login to ${redirectTarget.origin}`,
              );
            }
          }
        }
        if (!resp.ok() && !REDIRECT_STATUSES.has(resp.status())) {
          throw new Error(`API login failed (${this.config.loginUrl}): HTTP ${resp.status()}`);
        }
        const cookies: E2eCookie[] = [];
        for (const h of resp.headersArray()) {
          if (h.name.toLowerCase() === 'set-cookie') {
            const parsed = parseSetCookieHeader(h.value, baseUrl);
            if (parsed) cookies.push(parsed);
          }
        }
        return { cookies };
      } finally {
        await apiCtx.dispose();
      }
    }

    return { cookies: [] };
  }
}
