# E2E Testing (AgentForge Post-Delivery Acceptance)

## Prerequisites

- Node.js `>=22.19.0`
- Local or staging same-origin environment running at `E2E_BASE_URL`
- Playwright browser & ffmpeg binaries (for UI cases with video):
  `npx playwright-core install chromium-headless-shell ffmpeg`

## Installing `@company/e2e-core`

Do **not** commit developer-specific absolute paths into `package.json`.

### Option A: With an internal private npm registry (Recommended)
Once `@company/e2e-core` is published to your private registry, teams and CI run standard `yarn install` / `npm ci`.

### Option B: Before a private npm registry exists (Phase 1 repeatable local strategy)
1. **Local / CI worktree install** (does not mutate `package.json` or `yarn.lock`, and preserves existing React/Yarn `node_modules`):
   ```bash
   af e2e install-local --repo . --core-dir /path/to/AgentForge/packages/e2e-core
   ```
2. **Adding other business dependencies while `@company/e2e-core` is not yet published**:
   - Prefer `npm install --no-save <pkg>` or `yarn add <pkg> --offline` if using a Yarn offline mirror, or temporarily omit `@company/e2e-core` from `devDependencies` until the private registry is live and install it via `af e2e install-local` in CI/local setup.
   - Re-running `af e2e install-local` cleanly refreshes `node_modules/@company/e2e-core` and `node_modules/.bin/af-e2e` without breaking existing `yarn build`.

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
