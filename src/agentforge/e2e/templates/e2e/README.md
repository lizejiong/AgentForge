# E2E Testing (AgentForge Post-Delivery Acceptance)

## Prerequisites

- Node.js `>=22.19.0`
- Local or staging same-origin environment running at `E2E_BASE_URL`
- Playwright browser & ffmpeg binaries (for UI cases with video):
  `npx playwright-core install chromium-headless-shell ffmpeg`

## Local `@company/e2e-core` Installation (Phase 1)

Do **not** commit developer-specific absolute paths into `package.json`.
Before `@company/e2e-core` is published to your internal npm registry, use AgentForge's repeatable local tarball installer (does not mutate `package.json` or lockfiles):

```bash
af e2e install-local --repo . --core-dir /path/to/AgentForge/packages/e2e-core
```

## Generating Node Specs

```bash
yarn e2e:spec
```

Outputs `e2e/midscene-node-spec.md` and `e2e/midscene-node-spec.json` for AI test generation and human review.

## Running Tests

```bash
E2E_BASE_URL=http://localhost:3000 yarn e2e:preflight
E2E_BASE_URL=http://localhost:3000 yarn test:e2e:req --requirement REQ-001
E2E_BASE_URL=http://localhost:3000 yarn test:e2e:p0
E2E_BASE_URL=http://localhost:3000 yarn test:e2e:all
```
