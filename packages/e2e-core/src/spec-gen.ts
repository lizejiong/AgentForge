import path from 'node:path';
import { MidsceneAdapter, type NodeDefinition } from './midscene-adapter.js';
import { writeFileAtomic } from './reporter.js';

export interface NodeSpecEntry {
  name: string;
  title: string;
  description: string;
  kind: 'custom' | 'midscene_builtin';
  input_fields: Array<{
    name: string;
    type: string;
    required: boolean;
    description: string;
  }>;
}

export interface NodeSpecDocumentV1 {
  schema_version: '1.0';
  generated_at: string;
  custom_nodes: NodeSpecEntry[];
  midscene_builtin_nodes: string[];
}

function extractZodFields(schema: any): NodeSpecEntry['input_fields'] {
  if (!schema || typeof schema !== 'object') return [];
  const shape = typeof schema.shape === 'function' ? schema.shape() : schema.shape ?? schema._def?.shape;
  if (!shape || typeof shape !== 'object') return [];

  const fields: NodeSpecEntry['input_fields'] = [];
  for (const [key, fieldSchema] of Object.entries<any>(shape)) {
    const def = fieldSchema?._def ?? fieldSchema?.def ?? {};
    const typeName = String(def.typeName ?? def.type ?? 'unknown').replace(/^Zod/, '').toLowerCase();
    const isOptional =
      typeName === 'optional' ||
      typeName === 'default' ||
      typeof fieldSchema?.isOptional === 'function' && fieldSchema.isOptional();
    const desc = String(fieldSchema?.description ?? def.description ?? '');
    fields.push({
      name: key,
      type: typeName,
      required: !isOptional,
      description: desc,
    });
  }
  return fields;
}

export function buildNodeSpecDocument(
  customNodes: readonly NodeDefinition<any, any, any>[],
): NodeSpecDocumentV1 {
  const adapter = new MidsceneAdapter({ customNodes });
  const customEntries: NodeSpecEntry[] = customNodes.map((n: any) => ({
    name: String(n.name),
    title: String(n.title ?? n.name),
    description: String(n.description ?? n.title ?? ''),
    kind: 'custom',
    input_fields: extractZodFields(n.inputSchema),
  }));

  return {
    schema_version: '1.0',
    generated_at: new Date().toISOString(),
    custom_nodes: customEntries,
    midscene_builtin_nodes: adapter.listMidsceneNodeNames(),
  };
}

export function renderNodeSpecMarkdown(spec: NodeSpecDocumentV1): string {
  const lines: string[] = [
    '# E2E Node Specification (`midscene-node-spec`)',
    '',
    `Schema Version: \`${spec.schema_version}\``,
    '',
    '## Custom Business Nodes',
    '',
  ];

  if (spec.custom_nodes.length === 0) {
    lines.push('_No custom business Nodes registered._', '');
  } else {
    for (const node of spec.custom_nodes) {
      lines.push(`### \`${node.name}\``);
      if (node.title) lines.push(`- **Title**: ${node.title}`);
      if (node.description && node.description !== node.title) {
        lines.push(`- **Description**: ${node.description}`);
      }
      if (node.input_fields.length === 0) {
        lines.push('- **Inputs**: `{}` (none)');
      } else {
        lines.push('- **Inputs**:');
        for (const f of node.input_fields) {
          const req = f.required ? 'required' : 'optional';
          const desc = f.description ? ` — ${f.description}` : '';
          lines.push(`  - \`${f.name}\` (\`${f.type}\`, ${req})${desc}`);
        }
      }
      lines.push('');
    }
  }

  lines.push(
    '## Built-in Midscene Visual Nodes',
    '',
    spec.midscene_builtin_nodes.map((n) => `\`${n}\``).join(', '),
    '',
  );
  return lines.join('\n');
}

export function generateNodeSpecs(args: {
  customNodes: readonly NodeDefinition<any, any, any>[];
  outMarkdownPath: string;
  outJsonPath: string;
}): NodeSpecDocumentV1 {
  const spec = buildNodeSpecDocument(args.customNodes);
  writeFileAtomic(path.resolve(args.outMarkdownPath), renderNodeSpecMarkdown(spec));
  writeFileAtomic(path.resolve(args.outJsonPath), `${JSON.stringify(spec, null, 2)}\n`);
  return spec;
}
