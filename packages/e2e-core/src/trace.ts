import type { Page } from 'playwright-core';
import { FailedRequest, LogFetcher } from './types.js';

const HEADER_ALLOWLIST = new Set([
  'content-type',
  'x-trace-id',
  'x-request-id',
  'cache-control',
]);

const REDACTION_PATTERNS: Array<[RegExp, string]> = [
  [/Bearer\s+[A-Za-z0-9\-._~+/]+=*/gi, 'Bearer [REDACTED]'],
  [/((?:password|passwd|secret|token|api[_-]?key|access[_-]?token|cookie|set-cookie)["']?\s*[:=]\s*["']?)([^"'\s,&;}\]]+)/gi, '$1[REDACTED]'],
  [/([?&](?:token|access_token|api_key|key|secret|password|sid)=)([^&#\s]+)/gi, '$1[REDACTED]'],
];

export function redactText(input: string, maxLen = 1000): string {
  let text = input;
  for (const [pattern, replacement] of REDACTION_PATTERNS) {
    text = text.replace(pattern, replacement);
  }
  if (text.length > maxLen) {
    return `${text.slice(0, maxLen)}...[truncated]`;
  }
  return text;
}

export function sanitizeHeaders(headers: Record<string, string> = {}): Record<string, string> {
  const safe: Record<string, string> = {};
  for (const [key, val] of Object.entries(headers)) {
    const lk = key.toLowerCase();
    if (HEADER_ALLOWLIST.has(lk)) {
      safe[lk] = redactText(String(val), 256);
    }
  }
  return safe;
}

export async function attachPageTracing(args: {
  page: Page;
  baseUrl: string;
  traceId: string;
  failedRequests: FailedRequest[];
  consoleErrors: string[];
}): Promise<void> {
  const { page, baseUrl, traceId, failedRequests, consoleErrors } = args;
  const targetOrigin = new URL(baseUrl).origin;
  const reqTimings = new WeakMap<object, number>();

  await page.route('**/*', async (route) => {
    const req = route.request();
    reqTimings.set(req, Date.now());
    let shouldInjectTrace = false;
    try {
      shouldInjectTrace = new URL(req.url()).origin === targetOrigin;
    } catch {
      shouldInjectTrace = false;
    }
    if (shouldInjectTrace) {
      const headers = { ...req.headers(), 'x-trace-id': traceId };
      await route.continue({ headers });
    } else {
      await route.continue();
    }
  });

  page.on('console', (msg) => {
    if (msg.type() === 'error') {
      consoleErrors.push(redactText(msg.text(), 500));
    }
  });

  page.on('pageerror', (err) => {
    consoleErrors.push(redactText(err.message || String(err), 500));
  });

  page.on('response', async (resp) => {
    if (resp.status() >= 400) {
      const req = resp.request();
      const start = reqTimings.get(req) ?? Date.now();
      let snippet = '';
      try {
        snippet = redactText(await resp.text(), 400);
      } catch {
        snippet = '';
      }
      const respHeaders = resp.headers();
      failedRequests.push({
        method: req.method(),
        url: redactText(resp.url(), 500),
        status: resp.status(),
        trace_id: respHeaders['x-trace-id'] || traceId,
        duration_ms: Math.max(0, Date.now() - start),
        headers: sanitizeHeaders(respHeaders),
        response_snippet: snippet,
      });
    }
  });
}

export class NoopLogFetcher implements LogFetcher {
  public async fetchByTraceId(_traceId: string, _windowMs?: number): Promise<string | null> {
    return null;
  }
}
