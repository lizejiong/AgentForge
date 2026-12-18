import crypto from 'node:crypto';
import http from 'node:http';

export interface MockOrder {
  orderId: string;
  amount: number;
  status: 'PAID' | 'REFUNDED';
  refundAmount: number;
  createdBy: string;
  traceId: string;
}

export interface OrderRefundServerHandle {
  server: http.Server;
  baseUrl: string;
  getActiveOrderCount: () => number;
  close: () => Promise<void>;
}

function parseCookies(req: http.IncomingMessage): Record<string, string> {
  const header = req.headers.cookie || '';
  const result: Record<string, string> = {};
  for (const part of header.split(';')) {
    const idx = part.indexOf('=');
    if (idx > 0) {
      result[part.slice(0, idx).trim()] = part.slice(idx + 1).trim();
    }
  }
  return result;
}

function readJson(req: http.IncomingMessage): Promise<Record<string, any>> {
  return new Promise((resolve, reject) => {
    let body = '';
    req.on('data', (chunk) => {
      body += chunk;
    });
    req.on('end', () => {
      if (!body) return resolve({});
      try {
        resolve(JSON.parse(body));
      } catch (e) {
        reject(e);
      }
    });
    req.on('error', reject);
  });
}

function sendJson(
  res: http.ServerResponse,
  status: number,
  data: unknown,
  headers: Record<string, string> = {},
): void {
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', ...headers });
  res.end(JSON.stringify(data));
}

/**
 * Maintained integration test fixture simulating a same-origin Web + API Order/Refund app
 * with Cookie auth, X-Trace-Id echo, flaky retry endpoint, error endpoint, and sensitive page.
 */
export async function startOrderRefundFixtureServer(requestedPort = 0): Promise<OrderRefundServerHandle> {
  const sessions = new Map<string, { user: string }>();
  const orders = new Map<string, MockOrder>();
  let flakyCounter = 0;

  const requireAuth = (req: http.IncomingMessage, res: http.ServerResponse) => {
    const cookies = parseCookies(req);
    const sess = cookies.sid ? sessions.get(cookies.sid) : null;
    if (!sess) {
      sendJson(res, 401, { error: 'Unauthorized' });
      return null;
    }
    return sess;
  };

  const server = http.createServer(async (req, res) => {
    const host = req.headers.host || 'localhost';
    const url = new URL(req.url || '/', `http://${host}`);
    const traceId = String(req.headers['x-trace-id'] || '');
    if (traceId) res.setHeader('X-Trace-Id', traceId);

    if (req.method === 'GET' && url.pathname === '/health') {
      return sendJson(res, 200, { ok: true, activeOrders: orders.size });
    }

    if (req.method === 'POST' && url.pathname === '/api/login') {
      const body = await readJson(req);
      if (body.username === 'tester' && body.password === 'secret123') {
        const sid = crypto.randomBytes(12).toString('hex');
        sessions.set(sid, { user: body.username });
        return sendJson(
          res,
          200,
          { ok: true, user: body.username },
          { 'Set-Cookie': `sid=${sid}; HttpOnly; SameSite=Lax; Path=/` },
        );
      }
      return sendJson(res, 401, { error: 'Invalid credentials' });
    }

    if (req.method === 'POST' && url.pathname === '/api/orders') {
      const sess = requireAuth(req, res);
      if (!sess) return;
      const body = await readJson(req);
      const orderId = `ORD-${Date.now()}-${crypto.randomBytes(3).toString('hex')}`;
      const order: MockOrder = {
        orderId,
        amount: Number(body.amount ?? 19900),
        status: 'PAID',
        refundAmount: 0,
        createdBy: sess.user,
        traceId,
      };
      orders.set(orderId, order);
      return sendJson(res, 201, order);
    }

    const refundMatch = url.pathname.match(/^\/api\/orders\/([^/]+)\/refund$/);
    if (req.method === 'POST' && refundMatch) {
      const sess = requireAuth(req, res);
      if (!sess) return;
      const order = orders.get(refundMatch[1]);
      if (!order) return sendJson(res, 404, { error: 'Order not found' });
      order.status = 'REFUNDED';
      order.refundAmount = order.amount;
      return sendJson(res, 200, order);
    }

    const orderMatch = url.pathname.match(/^\/api\/orders\/([^/]+)$/);
    if (orderMatch) {
      const sess = requireAuth(req, res);
      if (!sess) return;
      const orderId = orderMatch[1];
      if (req.method === 'GET') {
        const order = orders.get(orderId);
        if (!order) return sendJson(res, 404, { error: 'Order not found' });
        return sendJson(res, 200, order);
      }
      if (req.method === 'DELETE') {
        const existed = orders.delete(orderId);
        return sendJson(res, 200, { deleted: existed, orderId });
      }
    }

    if (req.method === 'GET' && url.pathname === '/api/flaky') {
      const sess = requireAuth(req, res);
      if (!sess) return;
      flakyCounter += 1;
      if (flakyCounter % 2 === 1) {
        return sendJson(res, 503, { error: 'Transient upstream error', attempt: flakyCounter });
      }
      return sendJson(res, 200, { ok: true, attempt: flakyCounter });
    }

    if (req.method === 'GET' && url.pathname === '/api/fail-test') {
      return sendJson(
        res,
        500,
        { error: 'Simulated backend crash', password: 'leaked_secret_value', traceId },
        { 'Set-Cookie': 'internal_token=should_be_stripped; HttpOnly' },
      );
    }

    const pageMatch = url.pathname.match(/^\/orders\/([^/]+)$/);
    if (req.method === 'GET' && pageMatch) {
      const cookies = parseCookies(req);
      const sess = cookies.sid ? sessions.get(cookies.sid) : null;
      if (!sess) {
        res.writeHead(401, { 'Content-Type': 'text/html; charset=utf-8' });
        return res.end('<h1>401 Unauthorized</h1>');
      }
      const order = orders.get(pageMatch[1]);
      if (!order) {
        res.writeHead(404, { 'Content-Type': 'text/html; charset=utf-8' });
        return res.end('<h1>404 Not Found</h1>');
      }
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      return res.end(`<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Order ${order.orderId}</title></head>
<body style="font-family: sans-serif; padding: 24px;">
  <h1>订单详情</h1>
  <p>登录用户: <span id="user">${sess.user}</span></p>
  <p>订单号: <span id="order-id">${order.orderId}</span></p>
  <p>金额(分): <span id="amount">${order.amount}</span></p>
  <p>状态: <span id="status">${order.status}</span></p>
  <button id="btn-refund" onclick="document.getElementById('modal').style.display='block'">申请退款</button>
  <div id="modal" style="display:none; margin-top:16px; border:1px solid #ccc; padding:12px;">
    <p>确认全额退款？</p>
    <button id="btn-confirm-refund" onclick="doRefund()">确认退款</button>
  </div>
  <script>
    async function doRefund() {
      const r = await fetch('/api/orders/${order.orderId}/refund', { method: 'POST' });
      const data = await r.json();
      document.getElementById('status').textContent = data.status;
      document.getElementById('modal').style.display = 'none';
    }
  </script>
</body>
</html>`);
    }

    if (req.method === 'GET' && url.pathname === '/broken-page') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      return res.end(`<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Broken Page</title></head>
<body style="font-family: sans-serif; padding: 24px;">
  <h1>异常页面</h1>
  <div id="err-box">Loading...</div>
  <script>
    console.error('UI_FATAL: checkout failed with Bearer super_secret_jwt_123');
    fetch('/api/fail-test?token=url_secret_xyz').then(r => {
      document.getElementById('err-box').textContent = 'HTTP ' + r.status;
    });
  </script>
</body>
</html>`);
    }

    if (req.method === 'GET' && url.pathname === '/sensitive/payment') {
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
      return res.end(`<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Sensitive Payment</title></head>
<body style="font-family: sans-serif; padding: 24px;">
  <h1>敏感支付设置</h1>
  <p id="sensitive-ok">SENSITIVE_PAGE_READY</p>
</body>
</html>`);
    }

    res.writeHead(404);
    res.end('Not Found');
  });

  await new Promise<void>((resolve) => server.listen(requestedPort, '127.0.0.1', resolve));
  const addr = server.address();
  const port = typeof addr === 'object' && addr ? addr.port : 0;

  return {
    server,
    baseUrl: `http://localhost:${port}`,
    getActiveOrderCount: () => orders.size,
    close: () => new Promise<void>((resolve) => server.close(() => resolve())),
  };
}
