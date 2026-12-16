import {
  collectWorkflowDocument,
  defineNode,
  runWorkflowDocument,
  z,
  type CollectedWorkflowDocument,
  type NodeDefinition,
} from '@midscene/test';
import { createMidsceneNodes } from '@midscene/test/midscene';
import { PlaywrightAgent } from '@midscene/web/playwright/agent';
import type { Page } from 'playwright-core';
import type { ScopedApiClient } from './auth.js';

export { defineNode, z, type NodeDefinition };

export interface E2eExecutionContext {
  baseUrl: string;
  traceId: string;
  cacheId: string;
  api: ScopedApiClient;
  page: Page | null;
  state: Record<string, unknown>;
  agent?: PlaywrightAgent;
  cacheDir: string;
  cacheStrategy: 'read-write' | 'read-only' | 'off';
  openaiApiKey?: string;
}

export interface AdapterCaseExecutionResult {
  status: 'passed' | 'failed' | 'error';
  errorSummary: string;
}

export interface MidsceneAdapterOptions {
  customNodes?: readonly NodeDefinition<any, any, any>[];
}

export function buildMidsceneAgentOptions(context: E2eExecutionContext): Record<string, unknown> {
  const agentOpts: Record<string, unknown> = {};
  if (context.cacheStrategy !== 'off') {
    // P1-5: Stable deterministic cache ID per case (never random traceId) + explicit cacheDir
    agentOpts.cache = {
      strategy: context.cacheStrategy,
      id: context.cacheId,
      cacheDir: context.cacheDir,
    };
  }
  return agentOpts;
}

/**
 * Isolated adapter around @midscene/test (1.20.1) and @midscene/web (1.20.1).
 * All low-level Midscene runner primitives are confined to this module.
 */
export class MidsceneAdapter {
  private readonly nodeMap: Map<string, NodeDefinition<any, any, any>>;
  private readonly aiNodeNames: string[];
  public readonly midsceneNodeCount: number;

  constructor(options: MidsceneAdapterOptions = {}) {
    const getAgent = ({ context }: { context: E2eExecutionContext }) => {
      if (!context.page) {
        throw new Error('Midscene AI visual nodes require a browser page (not available in api_flow cases)');
      }
      if (!context.openaiApiKey && !process.env.OPENAI_API_KEY) {
        throw new Error('OPENAI_API_KEY is required to execute Midscene AI visual steps');
      }
      if (!context.agent) {
        // Ensure Midscene's internal cache/run directories stay isolated under E2E_CACHE_DIR
        process.env.MIDSCENE_CACHE_DIR = context.cacheDir;
        process.env.MIDSCENE_RUN_DIR = context.cacheDir;
        const agentOpts = buildMidsceneAgentOptions(context);
        context.agent = new PlaywrightAgent(context.page as any, agentOpts as any);
      }
      return context.agent;
    };

    const aiNodes = createMidsceneNodes<E2eExecutionContext>({
      agentClass: PlaywrightAgent as any,
      getAgent: getAgent as any,
    });
    this.midsceneNodeCount = aiNodes.length;
    this.aiNodeNames = aiNodes.map((n) => n.name).sort();

    const allNodes: NodeDefinition<any, any, any>[] = [
      ...(options.customNodes ?? []),
      ...aiNodes,
    ];
    this.nodeMap = new Map(allNodes.map((n) => [n.name, n]));
  }

  public listMidsceneNodeNames(): string[] {
    return [...this.aiNodeNames];
  }

  public hasNode(name: string): boolean {
    return this.nodeMap.has(name);
  }

  public resolveNode(name: string): NodeDefinition<any, any, any> {
    const found = this.nodeMap.get(name);
    if (!found) {
      throw new Error(`Node not found: "${name}"`);
    }
    return found;
  }

  public collectDocument(
    sourcePath: string,
    normalizedAbsolutePath: string,
    env: NodeJS.ProcessEnv = process.env,
  ): CollectedWorkflowDocument {
    return collectWorkflowDocument(
      {
        projectId: 'agentforge-e2e',
        sourcePath,
        absolutePath: normalizedAbsolutePath,
      } as any,
      {
        resolveNode: (name: string) => this.nodeMap.get(name),
        env,
      },
    );
  }

  public async runDocument(
    collected: CollectedWorkflowDocument,
    context: E2eExecutionContext,
    hooks?: {
      onBeforeTeardownFailure?: (errorSummary: string) => Promise<void>;
    },
  ): Promise<AdapterCaseExecutionResult> {
    let status: 'passed' | 'failed' | 'error' = 'failed';
    let errorSummary = '';
    let failureHookCalled = false;

    const triggerFailureHook = async (msg: string) => {
      if (failureHookCalled) return;
      failureHookCalled = true;
      if (hooks?.onBeforeTeardownFailure) {
        await hooks.onBeforeTeardownFailure(msg);
      }
    };

    try {
      const docRes = await runWorkflowDocument<E2eExecutionContext>(collected, {
        projectContext: context,
        resolveNode: (name: string) => this.resolveNode(name),
        onCaseResult: async (res: any) => {
          const isOk = res?.status === 'passed' || res?.status === 'success';
          if (isOk) {
            status = 'passed';
          } else {
            const steps = [...(res?.beforeEach ?? []), ...(res?.steps ?? [])];
            const failedStep = steps.find(
              (s: any) => s?.status !== 'passed' && s?.status !== 'success',
            );
            const errCode = failedStep?.error?.code || '';
            const isInfraErr =
              errCode === 'NODE_NOT_FOUND' ||
              errCode === 'WORKFLOW_PARSE_ERROR' ||
              errCode === 'NODE_INPUT_VALIDATION_ERROR';
            status = isInfraErr ? 'error' : 'failed';
            errorSummary = failedStep?.error?.message || `Case finished with status: ${res?.status}`;
            await triggerFailureHook(errorSummary);
          }
        },
      } as any);

      const outcome = docRes.cases?.[0] as any;
      if (outcome && (outcome.status === 'passed' || outcome.status === 'success')) {
        status = 'passed';
      }
    } catch (err) {
      status = 'error';
      errorSummary = (err as Error)?.message || String(err);
      await triggerFailureHook(errorSummary);
    }

    return { status, errorSummary };
  }

  public async destroyAgent(context: E2eExecutionContext): Promise<void> {
    if (context.agent && typeof (context.agent as any).destroy === 'function') {
      await (context.agent as any).destroy().catch(() => {});
    }
    context.agent = undefined;
  }
}
