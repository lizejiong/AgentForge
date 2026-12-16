#!/usr/bin/env node
import { runCli } from './cli.js';
import { collectSecretsFromEnv, redactText } from './trace.js';

runCli(process.argv.slice(2))
  .then((code) => {
    process.exit(code);
  })
  .catch((err) => {
    const msg = redactText(
      (err as Error)?.message || String(err),
      1000,
      collectSecretsFromEnv(process.env),
    );
    console.error(`[af-e2e] ${msg}`);
    process.exit(1);
  });
