// Commands always cross the API as argv, never as shell source.
export function formatCommandArgs(args: string[]): string {
  if (!args.length) return "";
  if (args[0].startsWith("[") || args.some((arg) => !arg || /[\s"']/.test(arg))) {
    return JSON.stringify(args);
  }
  return args.join(" ");
}

export function parseCommandArgs(raw: string): string[] {
  const value = raw.trim();
  if (!value) return [];
  const invalid = new Error('命令格式有误。复杂参数请使用 JSON 数组，例如 ["node","scripts/start dev.js"]。');
  let args: string[] = [];
  if (value.startsWith("[")) {
    let parsed: unknown;
    try { parsed = JSON.parse(value); }
    catch { throw invalid; }
    if (!Array.isArray(parsed) || !parsed.every((v) => typeof v === "string")) throw invalid;
    args = parsed;
  } else {
    // Allow plain tokens and individually quoted arguments. Do not expand
    // variables, reinterpret Windows backslashes or silently drop bad quotes.
    const token = /(?:"([^"]*)"|'([^']*)'|([^\s"']+))(?:\s+|$)/y;
    while (token.lastIndex < value.length) {
      const match = token.exec(value);
      if (!match) throw invalid;
      args.push(match[1] ?? match[2] ?? match[3]);
    }
  }
  if (!args[0]?.trim() || args.some((arg) => arg.includes("\0"))) throw invalid;
  return args;
}

export function CommandInput({ value, onChange, placeholder, label, required, disabled }: {
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
  label?: string;
  required?: boolean;
  disabled?: boolean;
}) {
  return (
    <input type="text" className="mono" autoComplete="off" spellCheck={false}
      aria-label={label} placeholder={placeholder} required={required} disabled={disabled}
      value={value} onChange={(event) => onChange(event.target.value)} />
  );
}
