# E2E Testing (AgentForge Post-Delivery Acceptance)

## Prerequisites

- Node.js `>=22.19.0`
- Local or staging same-origin environment running at `E2E_BASE_URL`
- Playwright browser & ffmpeg binaries (for UI cases with video):
  `npx playwright-core install chromium-headless-shell ffmpeg`

## Local `@company/e2e-core` Linking (Phase 1)

Do **not** commit developer-specific absolute paths into `package.json`.
During local development before publishing `@company/e2e-core` to your internal npm registry, link it locally:

```bash
# Inside AgentForge/packages/e2e-core:
npm run build && yarn link

# Inside this repository:
yarn link @company/e2e-core
```

## Running Tests

```bash
E2E_BASE_URL=http://localhost:3000 yarn e2e:preflight
E2E_BASE_URL=http://localhost:3000 yarn test:e2e:req
E2E_BASE_URL=http://localhost:3000 yarn test:e2e:p0
E2E_BASE_URL=http://localhost:3000 yarn test:e2e:all
```
