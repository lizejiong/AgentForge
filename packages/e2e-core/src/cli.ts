#!/usr/bin/env node
import { parseArgs } from 'node:util';
import { E2eScope, E2eScopeSchema } from './types.js';
import { parseE2eEnv } from './env.js';
import { loadAcceptanceManifest } from './manifest.js';
import { runPreflight } from './preflight.js';

export interface ParsedCliArgs {
  command: 'run' | 'preflight' | 'help';
  scope: E2eScope;
  requirement?: string;
  manifest?: string;
  grep?: string;
  tags: string[];
  caseIds: string[];
  outputDir?: string;
  cacheDir?: string;
  specDir?: string;
  nodesModule?: string;
  dryRun: boolean;
}

export function parseCliArgs(argv: string[]): ParsedCliArgs {
  const [rawCmd, ...rest] = argv;
  if (!rawCmd || rawCmd === '-h' || rawCmd === '--help' || rawCmd === 'help') {
    return { command: 'help', scope: 'req', tags: [], caseIds: [], dryRun: false };
  }
  if (rawCmd !== 'run' && rawCmd !== 'preflight') {
    throw new Error(`Unknown command: ${rawCmd}. Expected "run" or "preflight".`);
  }

  const { values } = parseArgs({
    args: rest,
    strict: true,
    options: {
      scope: { type: 'string', default: 'req' },
      requirement: { type: 'string' },
      manifest: { type: 'string' },
      grep: { type: 'string' },
      tag: { type: 'string', multiple: true, default: [] },
      'case-id': { type: 'string', multiple: true, default: [] },
      'output-dir': { type: 'string' },
      'cache-dir': { type: 'string' },
      'spec-dir': { type: 'string' },
      'nodes-module': { type: 'string' },
      'dry-run': { type: 'boolean', default: false },
    },
  });

  const scope = E2eScopeSchema.parse(values.scope);
  return {
    command: rawCmd,
    scope,
    requirement: values.requirement,
    manifest: values.manifest,
    grep: values.grep,
    tags: values.tag ?? [],
    caseIds: values['case-id'] ?? [],
    outputDir: values['output-dir'],
    cacheDir: values['cache-dir'],
    specDir: values['spec-dir'],
    nodesModule: values['nodes-module'],
    dryRun: Boolean(values['dry-run']),
  };
}

function printHelp(): void {
  console.log(`Usage: af-e2e <command> [options]

Commands:
  run         Execute E2E specs with per-case isolation and structured report output
  preflight   Verify Node version, Base URL reachability, ffmpeg, and env configuration

Options:
  --scope <req|p0|all>       Execution scope (default: req)
  --requirement <REQ-ID>     Target requirement ID
  --manifest <path>          Path to acceptance-manifest.json
  --grep <regex>             Filter cases by regex against case_id and name
  --tag <tag>                Filter by tag (repeatable)
  --case-id <id>             Filter by exact case_id (repeatable)
  --output-dir <dir>         Override E2E_OUTPUT_DIR
  --cache-dir <dir>          Override E2E_CACHE_DIR
  --spec-dir <dir>           Override spec directory (default: e2e/specs)
  --nodes-module <path>      Optional JS/MJS module exporting createNodes()
  --dry-run                  Validate config/manifest/preflight without running cases
`);
}

export async function runCli(argv: string[]): Promise<number> {
  const parsed = parseCliArgs(argv);
  if (parsed.command === 'help') {
    printHelp();
    return 0;
  }

  const manifest = parsed.manifest ? loadAcceptanceManifest(parsed.manifest) : null;
  const config = parseE2eEnv({
    overrides: {
      requirementId: parsed.requirement ?? manifest?.requirement_id,
      outputDir: parsed.outputDir,
      cacheDir: parsed.cacheDir,
    },
  });

  if (parsed.command === 'preflight' || parsed.dryRun) {
    const report = await runPreflight({
      config,
      needsBrowser: true,
      needsVisionModel: false,
    });
    console.log(JSON.stringify({ ok: report.ok, manifestLoaded: Boolean(manifest), checks: report.checks }, null, 2));
    return report.ok ? 0 : 1;
  }

  console.error('Execution engine will be wired in Batch 1B/1C.');
  return 2;
}

if (import.meta.url === `file://${process.argv[1]}`) {
  runCli(process.argv.slice(2))
    .then((code) => process.exit(code))
    .catch((err) => {
      console.error(`[af-e2e] ${(err as Error).message}`);
      process.exit(1);
    });
}
