import { request as pwRequest } from 'playwright-core';
import { E2eEnvConfig } from './env.js';
import { AuthProvider, E2eCookie } from './types.js';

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
      // Preserve explicit domain when compatible, strip leading dot for Playwright addCookies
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

export function cookiesToHeader(cookies: readonly E2eCookie[]): string {
  return cookies.map((c) => `${c.name}=${c.value}`).join('; ');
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
      const apiCtx = await pwRequest.newContext({ baseURL: baseUrl });
      try {
        const resp = await apiCtx.post(this.config.loginUrl, {
          data: {
            username: this.config.authUser,
            password: this.config.authPass,
          },
        });
        if (!resp.ok()) {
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
