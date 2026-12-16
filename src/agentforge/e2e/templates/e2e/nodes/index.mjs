import { defineNode, z } from '@company/e2e-core';

/**
 * Custom deterministic business Nodes for this Web repository.
 * Principle: use Midscene AI steps for UI interactions, and use deterministic
 * Nodes below for API data seeding, backend state assertions, and cleanup.
 */
export function createNodes() {
  const healthCheck = defineNode({
    name: 'app.healthCheck',
    title: 'Verify same-origin Base URL responds cleanly',
    inputSchema: z.strictObject({
      path: z.string().default('/'),
    }),
    async execute({ input, context }) {
      const resp = await context.api.get(input.path);
      if (resp.status() >= 500) {
        throw new Error(`Health check ${input.path} failed with HTTP ${resp.status()}`);
      }
      return { data: { status: resp.status(), path: input.path } };
    },
  });

  const openHome = defineNode({
    name: 'app.openHome',
    title: 'Open application home page in authenticated browser context',
    inputSchema: z.strictObject({
      path: z.string().default('/'),
    }),
    async execute({ input, context }) {
      if (!context.page) throw new Error('Browser page is not available in api_flow cases');
      await context.page.goto(`${context.baseUrl}${input.path}`);
      return { data: { url: context.page.url() } };
    },
  });

  return [healthCheck, openHome];
}
