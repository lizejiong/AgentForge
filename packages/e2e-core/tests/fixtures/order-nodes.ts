import { defineNode, z, type E2eExecutionContext, type NodeDefinition } from '../../src/index.js';

export function createOrderFixtureNodes(): NodeDefinition<any, any, E2eExecutionContext>[] {
  const createOrder = defineNode({
    name: 'order.create',
    title: 'Seed an order via API',
    inputSchema: z.strictObject({ amount: z.number().int().positive() }),
    async execute({ input, context }: { input: { amount: number }; context: E2eExecutionContext }) {
      const resp = await context.api.post('/api/orders', { data: { amount: input.amount } });
      if (!resp.ok()) throw new Error(`Create order failed: HTTP ${resp.status()}`);
      const order = await resp.json();
      context.state.orderId = order.orderId;
      return order;
    },
  });

  const openDetail = defineNode({
    name: 'order.openDetail',
    title: 'Open seeded order detail page in authenticated browser',
    inputSchema: z.strictObject({}),
    async execute({ context }: { context: E2eExecutionContext }) {
      const orderId = String(context.state.orderId || '');
      if (!orderId) throw new Error('Missing orderId in state');
      if (!context.page) throw new Error('Browser page not available');
      await context.page.goto(`${context.baseUrl}/orders/${orderId}`);
      const userText = (await context.page.locator('#user').textContent())?.trim();
      if (userText !== 'tester') {
        throw new Error(`Expected logged-in user tester, got "${userText}"`);
      }
      return { data: { orderId, user: userText } };
    },
  });

  const uiRefund = defineNode({
    name: 'order.uiRefund',
    title: 'Click refund and confirm in UI',
    inputSchema: z.strictObject({}),
    async execute({ context }: { context: E2eExecutionContext }) {
      if (!context.page) throw new Error('Browser page not available');
      await context.page.click('#btn-refund');
      await context.page.click('#btn-confirm-refund');
      await context.page.waitForFunction(
        () => document.getElementById('status')?.textContent === 'REFUNDED',
      );
      return { data: { uiStatus: 'REFUNDED' } };
    },
  });

  const assertStatus = defineNode({
    name: 'order.assertStatus',
    title: 'Deterministically assert backend order status and refundAmount via API',
    inputSchema: z.strictObject({
      expectedStatus: z.string(),
      expectedRefundAmount: z.number().int().nonnegative(),
    }),
    async execute({
      input,
      context,
    }: {
      input: { expectedStatus: string; expectedRefundAmount: number };
      context: E2eExecutionContext;
    }) {
      const orderId = String(context.state.orderId || '');
      const resp = await context.api.get(`/api/orders/${orderId}`);
      if (!resp.ok()) throw new Error(`Get order failed: HTTP ${resp.status()}`);
      const order = await resp.json();
      if (
        order.status !== input.expectedStatus ||
        order.refundAmount !== input.expectedRefundAmount
      ) {
        throw new Error(`Order state mismatch: ${JSON.stringify(order)}`);
      }
      return order;
    },
  });

  const cleanupOrder = defineNode({
    name: 'order.cleanup',
    title: 'Delete seeded order after case',
    inputSchema: z.strictObject({}),
    async execute({ context }: { context: E2eExecutionContext }) {
      const orderId = String(context.state.orderId || '');
      if (!orderId) return { data: { skipped: true } };
      const resp = await context.api.delete(`/api/orders/${orderId}`);
      return await resp.json();
    },
  });

  const openBroken = defineNode({
    name: 'debug.openBroken',
    title: 'Open broken page and fail assertion to verify evidence capture',
    inputSchema: z.strictObject({}),
    async execute({ context }: { context: E2eExecutionContext }) {
      if (!context.page) throw new Error('Browser page not available');
      await context.page.goto(`${context.baseUrl}/broken-page`);
      await context.page.waitForTimeout(150);
      throw new Error('Intentional UI assertion failure with secret=top_secret_abc');
    },
  });

  const callFlaky = defineNode({
    name: 'debug.callFlaky',
    title: 'Call flaky API that fails first attempt and succeeds second attempt',
    inputSchema: z.strictObject({}),
    async execute({ context }: { context: E2eExecutionContext }) {
      if (context.page) {
        await context.page.goto(`${context.baseUrl}/sensitive/payment`);
        await context.page.waitForTimeout(80);
      }
      const resp = await context.api.get('/api/flaky');
      if (!resp.ok()) throw new Error(`Flaky endpoint returned ${resp.status()}`);
      return await resp.json();
    },
  });

  const openSensitive = defineNode({
    name: 'debug.openSensitive',
    title: 'Open sensitive payment page',
    inputSchema: z.strictObject({}),
    async execute({ context }: { context: E2eExecutionContext }) {
      if (!context.page) throw new Error('Browser page not available');
      await context.page.goto(`${context.baseUrl}/sensitive/payment`);
      const text = (await context.page.locator('#sensitive-ok').textContent())?.trim();
      if (text !== 'SENSITIVE_PAGE_READY') throw new Error('Sensitive page not ready');
      return { data: { ok: true } };
    },
  });

  return [
    createOrder,
    openDetail,
    uiRefund,
    assertStatus,
    cleanupOrder,
    openBroken,
    callFlaky,
    openSensitive,
  ];
}
