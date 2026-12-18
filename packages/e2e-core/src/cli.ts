import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import { parseE2eEnv } from './env.js';
import { loadAcceptanceManifest } from './manifest.js';
import { defineNode, z, type NodeDefinition } from './midscene-adapter.js';
import { runPreflight } from './preflight.js';
import { prepareExecutionPlan, runE2eSuite, validateManifestConsistency } from './runner.js';
import { generateNodeSpecs } from './spec-gen.js';
import { collectSecretsFromEnv, redactText } from './trace.js';
import { E2eScope, E2eScopeSchema } from './types.js';

export interface ParsedCliArgs {
  command: 'run' | 'preflight' | 'spec' | 'help';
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
  outMd?: string;
  outJson?: string;
  dryRun: boolean;
}

export function parseCliArgs(argv: string[]): ParsedCliArgs {
  const [rawCmd, ...rest] = argv;
  if (!rawCmd || rawCmd === '-h' || rawCmd === '--help' || rawCmd === 'help') {
    return { command: 'help', scope: 'req', tags: [], caseIds: [], dryRun: false };
  }
  if (rawCmd !== 'run' && rawCmd !== 'preflight' && rawCmd !== 'spec') {
    throw new Error(`Unknown command: ${rawCmd}. Expected "run", "preflight", or "spec".`);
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
      'out-md': { type: 'string' },
      'out-json': { type: 'string' },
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
    outMd: values['out-md'],
    outJson: values['out-json'],
    dryRun: Boolean(values['dry-run']),
  };
}

async function loadCustomNodes(nodesModule?: string): Promise<NodeDefinition<any, any, any>[]> {
  if (!nodesModule) return [];
  const modUrl = pathToFileURL(path.resolve(nodesModule)).href;
  const mod = await import(modUrl);
  if (typeof mod.createNodes === 'function') {
    return await mod.createNodes({ defineNode, z });
  }
  if (Array.isArray(mod.default)) {
    return mod.default;
  }
  throw new Error(`Nodes module "${nodesModule}" must export createNodes() or a default Node array`);
}

function getEnvSecrets(env: NodeJS.ProcessEnv = process.env): readonly (string | undefined)[] {
  return collectSecretsFromEnv(env);
}

function printHelp(): void {
  console.log(`Usage: af-e2e <command> [options]

Commands:
  run         Execute E2E specs with per-case isolation and structured report output
  preflight   Verify Node version, Base URL reachability, ffmpeg, and env configuration
  spec        Generate Markdown and JSON Node specifications (midscene-node-spec)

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
  --out-md <path>            Output Markdown path for 'spec' (default: e2e/midscene-node-spec.md)
  --out-json <path>          Output JSON path for 'spec' (default: e2e/midscene-node-spec.json)
  --dry-run                  Validate config/manifest/preflight without running cases
`);
}

export async function runCli(argv: string[]): Promise<number> {
  const parsed = parseCliArgs(argv);
  if (parsed.command === 'help') {
    printHelp();
    return 0;
  }

  if (parsed.command === 'spec') {
    const customNodes = await loadCustomNodes(parsed.nodesModule);
    const outMd = parsed.outMd ?? path.join(process.cwd(), 'e2e', 'midscene-node-spec.md');
    const outJson = parsed.outJson ?? path.join(process.cwd(), 'e2e', 'midscene-node-spec.json');
    const spec = generateNodeSpecs({
      customNodes,
      outMarkdownPath: outMd,
      outJsonPath: outJson,
    });
    console.log(
      JSON.stringify(
        {
          ok: true,
          schema_version: spec.schema_version,
          custom_node_count: spec.custom_nodes.length,
          midscene_builtin_count: spec.midscene_builtin_nodes.length,
          out_md: path.resolve(outMd),
          out_json: path.resolve(outJson),
        },
        null,
        2,
      ),
    );
    return 0;
  }

  const manifest = parsed.manifest ? loadAcceptanceManifest(parsed.manifest) : null;
  const requestedReqId = parsed.requirement ?? process.env.E2E_REQUIREMENT_ID;
  validateManifestConsistency(manifest, requestedReqId);

  const config = parseE2eEnv({
    overrides: {
      requirementId: requestedReqId || manifest?.requirement_id,
      outputDir: parsed.outputDir,
      cacheDir: parsed.cacheDir,
    },
  });

  if (parsed.command === 'preflight' || parsed.dryRun) {
    // P1-7: Share unified discovery, filtering, manifest validation, and dependency detection
    const plan = prepareExecutionPlan({
      scope: parsed.scope,
      requirementId: config.requirementId,
      manifest,
      specDir: parsed.specDir,
      caseIds: parsed.caseIds,
      tags: parsed.tags,
      grep: parsed.grep,
    });

    const report = await runPreflight({
      config,
      needsBrowser: plan.needsBrowser,
      needsVisionModel: plan.needsVisionModel,
    });

    const checks = [...report.checks];
    if (plan.missingRequiredCaseIds.length > 0) {
      checks.push({
        name: 'manifest_required_cases',
        ok: false,
        message: `Missing required case_id(s): ${plan.missingRequiredCaseIds.join(', ')}`,
      });
    }
    if (plan.unselectedRequiredCaseIds.length > 0) {
      checks.push({
        name: 'manifest_required_coverage',
        ok: false,
        message: `Required case_id(s) excluded by filters: ${plan.unselectedRequiredCaseIds.join(', ')}`,
      });
    }
    if (plan.selectedCases.length === 0) {
      checks.push({
        name: 'selected_cases',
        ok: false,
        message: `No matching E2E cases found for scope "${parsed.scope}"`,
      });
    }

    const overallOk = checks.every((c) => c.ok);
    console.log(
      JSON.stringify(
        {
          ok: overallOk,
          manifestLoaded: Boolean(manifest),
          scope: parsed.scope,
          selectedCaseCount: plan.selectedCases.length,
          selectedCaseIds: plan.selectedCases.map((c) => c.caseId),
          missingRequiredCaseIds: plan.missingRequiredCaseIds,
          unselectedRequiredCaseIds: plan.unselectedRequiredCaseIds,
          needsBrowser: plan.needsBrowser,
          needsVisionModel: plan.needsVisionModel,
          checks,
        },
        null,
        2,
      ),
    );
    return overallOk ? 0 : 1;
  }

  const customNodes = await loadCustomNodes(parsed.nodesModule);
  const summary = await runE2eSuite({
    config,
    scope: parsed.scope,
    specDir: parsed.specDir,
    manifest,
    caseIds: parsed.caseIds,
    tags: parsed.tags,
    grep: parsed.grep,
    customNodes,
  });

  console.log(
    JSON.stringify(
      {
        e2e_run_id: summary.e2e_run_id,
        counts: summary.counts,
        output_dir: config.outputDir,
      },
      null,
      2,
    ),
  );

  // P0-2: Zero matched cases must fail (non-zero exit code) instead of falsely passing
  if (summary.counts.total === 0) {
    console.error(
      redactText(
        `[af-e2e] No matching E2E cases found for scope "${parsed.scope}".`,
        500,
        getEnvSecrets(),
      ),
    );
    return 1;
  }

  return summary.counts.failed === 0 && summary.counts.error === 0 ? 0 : 1;
}
