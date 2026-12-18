import { createRequire } from 'node:module';
import path from 'node:path';
import type { E2eRuntimeVersions } from './types.js';

const require = createRequire(import.meta.url);
const playwrightPackage = require.resolve('playwright-core/package.json');
const browsers = require(path.join(path.dirname(playwrightPackage), 'browsers.json')) as {
  browsers: { name: string; revision: string }[];
};

export function runtimeVersions(browser: string | null, bundled: boolean): E2eRuntimeVersions {
  const chromium = browsers.browsers.find((entry) => entry.name === 'chromium');
  return {
    runner: require('../../package.json').version,
    playwright: require(playwrightPackage).version,
    browser,
    browser_revision: browser && bundled ? chromium?.revision ?? null : null,
  };
}
