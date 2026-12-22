import { useEffect, useState } from "react";
import { externalApi, type Classification, type ExternalGovernance, type Provider, type PublicationPolicy, type ResourceBinding, type TargetBinding } from "../api/external";
import type { BusinessProject } from "../api/requirements";
import { Drawer } from "./Drawer";

const target = (): TargetBinding => ({ physical_target_key: "", params: {}, approval_policy: "hitl", isolation_mode: "isolated" });
const publication = (): PublicationPolicy => ({
  enabled: true, data_classification: "internal", destination_acl: "", allow_full_td: false,
  allow_external_change_details: false, allow_on_spec_frozen: true, allow_on_delivery_accepted: true,
});

export function ExternalResourcesDrawer({ project, close, onSaved }: {
  project: BusinessProject;
  close: () => void;
  onSaved: (project: BusinessProject) => void;
}) {
  const [config, setConfig] = useState<ExternalGovernance>();
  const [providers, setProviders] = useState<Record<string, Provider>>({});
  const [newId, setNewId] = useState("");
  const [newProvider, setNewProvider] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");

  useEffect(() => {
    let active = true;
    Promise.all([externalApi.resources(project.project_id), externalApi.providers()])
      .then(([data, list]) => { if (active) { setConfig(data); setProviders(list); } })
      .catch((cause: Error) => { if (active) setError(cause.message); });
    return () => { active = false; };
  }, [project.project_id]);

  function update(id: string, updateFields: Partial<ResourceBinding>) {
    setConfig((current) => current && ({
      ...current, resources: { ...current.resources, [id]: { ...current.resources[id], ...updateFields } },
    }));
  }

  function add() {
    const id = newId.trim();
    if (!config || !newProvider || !/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(id) || config.resources[id]) {
      setError("请输入唯一的资源标识，并选择组织 Provider。");
      return;
    }
    setConfig({
      ...config, resources: { ...config.resources, [id]: {
        resource_id: id, provider_id: newProvider, category: providers[newProvider].categories[0],
        description: "", allowed_operations: null, test: null, prod: null, publication: null,
      } },
    });
    setNewId("");
    setError("");
  }

  async function save(probe?: string) {
    if (!config) return;
    setBusy(true);
    setMessage("");
    setError("");
    try {
      const saved = await externalApi.saveResources(project.project_id, {
        ...config, agent_env_allowlist: config.agent_env_allowlist.filter(Boolean),
      });
      setConfig(saved);
      onSaved({ ...project, external_resources: saved });
      if (probe) {
        const result = await externalApi.probe(project.project_id, probe);
        setMessage(probe + " 连通成功" + (result.current_version ? " · " + result.current_version : ""));
      } else {
        setMessage("已保存项目资源绑定");
      }
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Drawer open title={"外部资源 · " + project.name} size="lg" onClose={close}
      footer={<button type="button" className="primary" disabled={busy || !config} onClick={() => void save()}>
        {busy ? "正在处理…" : "保存资源"}
      </button>}>
      <div className="form-stack">
        {message && <p className="notice good" role="status">{message}</p>}
        {error && <p className="notice danger" role="alert">{error}</p>}
        {!Object.keys(providers).length && config && <p className="empty-state">组织尚未注册 MCP Provider。</p>}
        {config && Object.keys(providers).length > 0 && (
          <>
            <div className="req-input-grid">
              <label className="field-label"><span>资源标识</span><input value={newId} onChange={(event) => setNewId(event.target.value)} /></label>
              <label className="field-label"><span>组织 Provider</span>
                <select value={newProvider} onChange={(event) => setNewProvider(event.target.value)}>
                  <option value="">请选择</option>
                  {Object.entries(providers).map(([name, provider]) => <option key={name} value={name}>{name} · {provider.transport}</option>)}
                </select>
              </label>
            </div>
            <div><button className="secondary compact" type="button" onClick={add}>添加资源绑定</button></div>
            <label className="field-label"><span>补充运行环境变量名</span>
              <input value={config.agent_env_allowlist.join(", ")} onChange={(event) => {
                const names = event.target.value.split(",").map((name) => name.trim());
                setConfig({ ...config, agent_env_allowlist: names });
              }} />
              <span className="field-hint">以逗号分隔，仅填写非敏感变量名。</span>
            </label>
            <label className="field-label"><span>生产提单时机</span>
              <select value={config.prod_ticket_trigger} onChange={(event) => setConfig({
                ...config, prod_ticket_trigger: event.target.value as ExternalGovernance["prod_ticket_trigger"],
              })}>
                <option value="on_pr_merged">必需 PR 合并后</option>
                <option value="on_pr_opened">非草稿 PR 创建后</option>
              </select>
            </label>
          </>
        )}
        {Object.entries(config?.resources ?? {}).map(([id, binding]) => {
          const provider = providers[binding.provider_id];
          const tools = Object.keys(provider?.operations ?? {});
          return (
            <section className="roles-section-card form-stack" key={id}>
              <div className="section-heading">
                <h3>{id} · {binding.provider_id}</h3>
                <div className="inline-actions">
                  <button type="button" className="secondary compact" disabled={busy} onClick={() => void save(id)}>保存并检测</button>
                  <button type="button" className="secondary compact" disabled={busy} onClick={() => {
                    if (!config) return;
                    const resources = { ...config.resources };
                    delete resources[id];
                    setConfig({ ...config, resources });
                  }}>移除绑定</button>
                </div>
              </div>
              <label className="field-label"><span>资源类型</span>
                <select value={binding.category} onChange={(event) => update(id, { category: event.target.value })}>
                  {(provider?.categories ?? [binding.category]).map((item) => <option key={item}>{item}</option>)}
                </select>
              </label>
              <details>
                <summary>授权操作</summary>
                {tools.map((tool) => {
                  const selected = binding.allowed_operations ?? tools;
                  return <label className="inline-actions" key={tool}>
                    <input type="checkbox" checked={selected.includes(tool)} onChange={(event) => update(id, {
                      allowed_operations: event.target.checked ? [...selected, tool] : selected.filter((item) => item !== tool),
                    })} />
                    <span>{tool} · {provider.operations[tool]}</span>
                  </label>;
                })}
              </details>
              <div className="req-input-grid">
                {(["test", "prod"] as const).map((mode) => {
                  const value = binding[mode];
                  return <div className="form-stack" key={mode}>
                    <label className="inline-actions">
                      <input type="checkbox" checked={Boolean(value)} onChange={(event) => update(id, { [mode]: event.target.checked ? target() : null })} />
                      <span>{mode === "test" ? "测试目标" : "生产目标"}</span>
                    </label>
                    {value && <>
                      <label className="field-label"><span>物理目标标识</span><input value={value.physical_target_key}
                        onChange={(event) => update(id, { [mode]: { ...value, physical_target_key: event.target.value } })} /></label>
                      <label className="field-label"><span>目标参数</span>
                        <textarea key={project.project_id + ":" + id + ":" + mode} rows={2}
                          defaultValue={Object.entries(value.params).map(([key, val]) => key + "=" + val).join("\n")}
                          placeholder="每行一个 key=value"
                          onChange={(event) => {
                            const pairs = event.target.value.split("\n").map((line) => {
                              const index = line.indexOf("=");
                              return index > 0 ? [line.slice(0, index).trim(), line.slice(index + 1).trim()] : null;
                            }).filter((entry): entry is [string, string] => Boolean(entry && entry[0]));
                            update(id, { [mode]: { ...value, params: Object.fromEntries(pairs) } });
                          }} />
                      </label>
                      {mode === "test" && <>
                        <label className="inline-actions"><input type="checkbox" checked={value.approval_policy === "auto_low_risk"}
                          onChange={(event) => update(id, { test: { ...value, approval_policy: event.target.checked ? "auto_low_risk" : "hitl" } })} />
                          <span>允许低风险可逆变更自动批准</span></label>
                        {provider?.supports_lease && <label className="inline-actions"><input type="checkbox" checked={value.isolation_mode === "shared_lease"}
                          onChange={(event) => update(id, { test: { ...value, isolation_mode: event.target.checked ? "shared_lease" : "isolated" } })} />
                          <span>共享测试环境租约</span></label>}
                      </>}
                    </>}
                  </div>;
                })}
              </div>
              {["wiki", "rag", "git_docs"].includes(binding.category) && <>
                <label className="inline-actions"><input type="checkbox" checked={Boolean(binding.publication?.enabled)}
                  onChange={(event) => update(id, { publication: event.target.checked ? publication() : null })} /><span>授权发布摘要</span></label>
                {binding.publication && <div className="req-input-grid">
                  <label className="field-label"><span>目的地 ACL</span><input value={binding.publication.destination_acl}
                    onChange={(event) => update(id, { publication: { ...binding.publication!, destination_acl: event.target.value } })} /></label>
                  <label className="field-label"><span>最高允许密级</span>
                    <select value={binding.publication.data_classification} onChange={(event) => update(id, {
                      publication: { ...binding.publication!, data_classification: event.target.value as Classification },
                    })}>
                      <option value="public">公开</option><option value="internal">内部</option><option value="restricted">受限</option>
                    </select>
                  </label>
                  {(["allow_full_td", "allow_external_change_details", "allow_on_spec_frozen", "allow_on_delivery_accepted"] as const).map((flag, index) => (
                    <label className="inline-actions" key={flag}>
                      <input type="checkbox" checked={binding.publication![flag]} onChange={(event) => update(id, {
                        publication: { ...binding.publication!, [flag]: event.target.checked },
                      })} />
                      <span>{["允许完整 TD", "允许外部变更摘要", "规格冻结时回写", "交付验收后回写"][index]}</span>
                    </label>
                  ))}
                </div>}
              </>}
            </section>
          );
        })}
      </div>
    </Drawer>
  );
}
