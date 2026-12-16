import fs from 'node:fs';
import path from 'node:path';
import {
  AcceptanceManifestV1,
  AcceptanceManifestV1Schema,
} from './types.js';

export function loadAcceptanceManifest(manifestPath: string): AcceptanceManifestV1 {
  const resolved = path.resolve(manifestPath);
  if (!fs.existsSync(resolved)) {
    throw new Error(`Acceptance manifest not found: ${resolved}`);
  }
  const raw = fs.readFileSync(resolved, 'utf-8');
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch (err) {
    throw new Error(`Invalid JSON in acceptance manifest ${resolved}: ${(err as Error).message}`);
  }
  return AcceptanceManifestV1Schema.parse(parsed);
}
