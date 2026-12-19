export function unavailableAgentLabel(cliVersion: string): string {
  return cliVersion === "unsupported-entrypoint" ? "入口不支持" : "未找到";
}
