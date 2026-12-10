import { useEffect, useMemo, useState } from "react";
import {
  api,
  type AgentConfig,
  type AgentName,
  type AgentOverrideConfig,
  type AvailableSkill,
  type CapabilityMatrix,
  type ReasoningEffort,
  type RoleConfigItem,
  type RoleDiagnostic,
  type RoleName,
} from "../api/client";
import { requirementsApi, type BusinessProject } from "../api/requirements";
import { Drawer } from "./Drawer";
import { IconChevronDown, IconChevronRight } from "./Icons";

const ROLE_META: { name: RoleName; label: string; desc: string; readonly: boolean }[] = [
  { name: "analyst", label: "需求分析", desc: "多仓需求拆解、PRD 生成与审阅修订", readonly: true },
  { name: "planner", label: "任务规划", desc: "轻量澄清与 Task DAG 拆解", readonly: true },
  { name: "coder", label: "业务编码", desc: "波次并行任务实现与返工修复", readonly: false },
  { name: "fixer", label: "定点修复", desc: "CR 缺陷修复、解冲突与测试定位修复", readonly: false },
  { name: "testgen", label: "测试生成", desc: "按 AC 补齐单测与集成测试", readonly: false },
  { name: "reviewer", label: "代码审查", desc: "独立 Code Review、复审与失败分诊", readonly: true },
  { name: "auditor", label: "准出审计", desc: "结合实跑测试证据做最终 AC 审定", readonly: true },
];

const CLI_OPTIONS: { value: AgentName; label: string }[] = [
  { value: "claude-code", label: "Claude Code" },
  { value: "codex", label: "Codex" },
  { value: "agy", label: "Antigravity (agy)" },
];

const EFFORT_OPTIONS: { value: "" | ReasoningEffort; label: string }[] = [
  { value: "", label: "跟随默认" },
  { value: "low", label: "low（快速）" },
  { value: "medium", label: "medium（均衡）" },
  { value: "high", label: "high（深度）" },
  { value: "xhigh", label: "xhigh（极限）" },
];

const SOURCE_LABEL: Record<string, string> = {
  builtin: "系统默认",
  global: "全局统一",
  project: "项目覆盖",
  repo: "仓库覆盖",
};

function parseCsvList(raw: string): string[] {
  return raw
    .split(/[,，\n]/)
    .map((s) => s.trim())
    .filter(Boolean);
}

function parseLineList(raw: string): string[] {
  return raw
    .split("\n")
    .map((s) => s.trim())
    .filter(Boolean);
}

function hasAnyRoleField(item?: RoleConfigItem): boolean {
  if (!item) return false;
  return Boolean(
    item.cli ||
      item.model?.trim() ||
      item.reasoning_effort ||
      item.prompt?.trim() ||
      item.rules?.length ||
      item.skills?.length ||
      item.mcps?.length ||
      item.inherit_skills === false ||
      item.timeout_sec,
  );
}

export function RolesConfigDrawer({
  projects,
  onSaved,
  onClose,
}: {
  projects: BusinessProject[];
  onSaved: () => Promise<void> | void;
  onClose: () => void;
}) {
  const [scope, setScope] = useState<string>("global");
  const [globalCfg, setGlobalCfg] = useState<AgentConfig | null>(null);
  const [projectOverride, setProjectOverride] = useState<AgentOverrideConfig>({});
  const [diagnostics, setDiagnostics] = useState<RoleDiagnostic[]>([]);
  const [adapters, setAdapters] = useState<CapabilityMatrix[]>([]);
  const [availableSkills, setAvailableSkills] = useState<AvailableSkill[]>([]);
  const [openRoles, setOpenRoles] = useState<Set<RoleName>>(() => new Set());
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [error, setError] = useState("");
  const [savedMsg, setSavedMsg] = useState("");

  const activeProject = scope === "global" ? null : projects.find((p) => p.project_id === scope) ?? null;

  const loadScope = async (targetScope: string) => {
    setLoading(true);
    setError("");
    setSavedMsg("");
    setDirty(false);
    try {
      const globalData = await api.getGlobalRoles();
      setGlobalCfg(globalData.agent);
      setAvailableSkills(globalData.available_skills);
      setAdapters(globalData.adapters ?? []);
      if (targetScope === "global") {
        setDiagnostics(globalData.roles);
        setProjectOverride({});
      } else {
        const projData = await requirementsApi.projectRoles(targetScope);
        setDiagnostics(projData.roles);
        setAvailableSkills(projData.available_skills);
        setProjectOverride(projData.agent_override ?? {});
      }
    } catch (cause) {
      setError(String((cause as Error).message));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadScope(scope);
  }, [scope]);

  const diagByRole = useMemo(
    () => Object.fromEntries(diagnostics.map((d) => [d.role_name, d])),
    [diagnostics],
  );

  const readyAdapters = useMemo(
    () => adapters.filter((a) => a.installed && a.authenticated && a.read_only_enforced),
    [adapters],
  );

  const readyRoleCount = diagnostics.filter((d) => d.ready).length;
  const allExpanded = openRoles.size === ROLE_META.length;

  const toggleRole = (name: RoleName) => {
    setOpenRoles((prev) => {
      const next = new Set(prev);
      if (next.has(name)) next.delete(name);
      else next.add(name);
      return next;
    });
  };

  const toggleAllRoles = () => {
    if (allExpanded) setOpenRoles(new Set());
    else setOpenRoles(new Set(ROLE_META.map((r) => r.name)));
  };

  const updateGlobalDefault = (patch: Partial<AgentConfig["defaults"]>) => {
    setDirty(true);
    setSavedMsg("");
    setGlobalCfg((cur) => (cur ? { ...cur, defaults: { ...cur.defaults, ...patch } } : cur));
  };

  const updateGlobalRole = (role: RoleName, patch: Partial<RoleConfigItem>) => {
    setDirty(true);
    setSavedMsg("");
    setGlobalCfg((cur) => {
      if (!cur) return cur;
      const existing = cur.roles[role] ?? {};
      return {
        ...cur,
        roles: {
          ...cur.roles,
          [role]: { ...existing, ...patch },
        },
      };
    });
  };

  const updateProjectRole = (role: RoleName, patch: Partial<RoleConfigItem>) => {
    setDirty(true);
    setSavedMsg("");
    setProjectOverride((cur) => {
      const existing = cur.roles?.[role] ?? {};
      return {
        ...cur,
        roles: {
          ...(cur.roles ?? {}),
          [role]: { ...existing, ...patch },
        },
      };
    });
  };

  const clearRoleOverride = (role: RoleName) => {
    setDirty(true);
    setSavedMsg("");
    if (scope === "global") {
      setGlobalCfg((cur) => {
        if (!cur) return cur;
        const nextRoles = { ...cur.roles };
        delete nextRoles[role];
        return { ...cur, roles: nextRoles };
      });
    } else {
      setProjectOverride((cur) => {
        const nextRoles = { ...(cur.roles ?? {}) };
        delete nextRoles[role];
        return { ...cur, roles: Object.keys(nextRoles).length ? nextRoles : undefined };
      });
    }
  };

  const toggleSkillChip = (role: RoleName, currentSkills: string[], skillName: string) => {
    const exists = currentSkills.includes(skillName);
    const next = exists ? currentSkills.filter((s) => s !== skillName) : [...currentSkills, skillName];
    if (scope === "global") updateGlobalRole(role, { skills: next });
    else updateProjectRole(role, { skills: next });
  };

  const handleSave = async () => {
    setError("");
    setSavedMsg("");
    setSaving(true);
    try {
      if (scope === "global") {
        if (!globalCfg) return;
        const cleanedRoles: Partial<Record<RoleName, RoleConfigItem>> = {};
        for (const { name } of ROLE_META) {
          const item = globalCfg.roles[name];
          if (!item) continue;
          const cleaned: RoleConfigItem = {};
          if (item.cli) {
            cleaned.cli = item.cli;
            // If project overrides CLI without specifying a model, explicitly send model=null
            // so cross-layer CLI switch validation knows the user chose target CLI's default model.
            cleaned.model = item.model?.trim() ? item.model.trim() : null;
          } else if (item.model?.trim()) {
            cleaned.model = item.model.trim();
          }
          if (item.reasoning_effort) cleaned.reasoning_effort = item.reasoning_effort;
          if (item.prompt?.trim()) cleaned.prompt = item.prompt.trim();
          if (item.rules?.length) cleaned.rules = item.rules;
          if (item.skills?.length) cleaned.skills = item.skills;
          if (item.inherit_skills === false) cleaned.inherit_skills = false;
          if (item.mcps?.length) cleaned.mcps = item.mcps;
          if (item.timeout_sec) cleaned.timeout_sec = item.timeout_sec;
          if (Object.keys(cleaned).length > 0) cleanedRoles[name] = cleaned;
        }
        const payload: AgentConfig = {
          ...globalCfg,
          defaults: {
            ...globalCfg.defaults,
            model: globalCfg.defaults.model?.trim() || null,
            reasoning_effort: globalCfg.defaults.reasoning_effort || null,
          },
          roles: cleanedRoles,
        };
        const res = await api.putGlobalRoles(payload);
        setGlobalCfg(res.agent);
        setDiagnostics(res.roles);
        setDirty(false);
        setSavedMsg("全局岗位配置已保存");
      } else if (activeProject) {
        const cleanedRoles: Partial<Record<RoleName, RoleConfigItem>> = {};
        for (const { name } of ROLE_META) {
          const item = projectOverride.roles?.[name];
          if (!item) continue;
          const cleaned: RoleConfigItem = {};
          if (item.cli) {
            cleaned.cli = item.cli;
            // If project overrides CLI without specifying a model, explicitly send model=null
            // so cross-layer CLI switch validation knows the user chose target CLI's default model.
            cleaned.model = item.model?.trim() ? item.model.trim() : null;
          } else if (item.model?.trim()) {
            cleaned.model = item.model.trim();
          }
          if (item.reasoning_effort) cleaned.reasoning_effort = item.reasoning_effort;
          if (item.prompt?.trim()) cleaned.prompt = item.prompt.trim();
          if (item.rules && item.rules.length > 0) cleaned.rules = item.rules;
          if (item.skills && item.skills.length > 0) cleaned.skills = item.skills;
          if (item.mcps && item.mcps.length > 0) cleaned.mcps = item.mcps;
          if (Object.keys(cleaned).length > 0) cleanedRoles[name] = cleaned;
        }
        const nextAgent: AgentOverrideConfig | null =
          Object.keys(cleanedRoles).length > 0 ? { roles: cleanedRoles } : null;
        await requirementsApi.saveProject({ ...activeProject, agent: nextAgent });
        await loadScope(scope);
        setSavedMsg(`已保存项目「${activeProject.name}」的岗位覆盖`);
      }
      await onSaved();
    } catch (cause) {
      setError(String((cause as Error).message));
    } finally {
      setSaving(false);
    }
  };

  const defaultCliNotReady =
    scope === "global" &&
    globalCfg !== null &&
    readyAdapters.length > 0 &&
    !readyAdapters.some((a) => a.cli_name === globalCfg.defaults.cli);

  const recommendedCli = readyAdapters[0]?.cli_name as AgentName | undefined;

  const adapterLabel = (cli: AgentName, baseLabel: string) => {
    const cap = adapters.find((a) => a.cli_name === cli);
    if (!cap) return baseLabel;
    if (cap.installed && cap.authenticated && cap.read_only_enforced) return `${baseLabel} · 已就绪`;
    if (!cap.installed) return `${baseLabel} · 未安装`;
    return `${baseLabel} · 待认证`;
  };

  return (
    <Drawer
      open
      size="lg"
      title="岗位角色配置"
      subtitle="全局统一配好默认策略，业务项目仅按需局部覆盖；未填写项自动继承上层。"
      onClose={onClose}
      footer={
        <>
          <span className="field-hint">
            {savedMsg ? savedMsg : dirty ? "有未保存的更改" : "配置保存后对后续新步骤即时生效"}
          </span>
          <div className="inline-actions">
            <button type="button" className="secondary" onClick={onClose}>
              关闭
            </button>
            <button
              type="button"
              className="primary"
              disabled={saving || loading}
              onClick={handleSave}
            >
              {saving ? "保存中…" : "保存配置"}
            </button>
          </div>
        </>
      }
    >
      <div className="roles-scope-bar">
        <div className="roles-scope-picker">
          <span className="roles-scope-label">配置层级</span>
          <select value={scope} onChange={(e) => setScope(e.target.value)} aria-label="选择配置层级">
            <option value="global">全局默认（所有项目共享）</option>
            {projects.map((p) => (
              <option key={p.project_id} value={p.project_id}>
                项目覆盖 · {p.name} ({p.project_id})
              </option>
            ))}
          </select>
        </div>
        <div className="roles-scope-meta">
          <span className={`badge ${readyRoleCount === ROLE_META.length ? "good" : "warning"}`}>
            <span className="badge-dot" aria-hidden="true" />
            {readyRoleCount}/{ROLE_META.length} 岗位就绪
          </span>
        </div>
      </div>

      {defaultCliNotReady && recommendedCli && (
        <div className="roles-quick-banner" role="status">
          <span>
            当前默认 CLI <code className="mono">{globalCfg.defaults.cli}</code> 未就绪，本机已就绪的 Agent
            为 <code className="mono">{recommendedCli}</code>。
          </span>
          <button
            type="button"
            className="secondary compact"
            onClick={() => updateGlobalDefault({ cli: recommendedCli, model: null })}
          >
            一键切换默认至 {recommendedCli}
          </button>
        </div>
      )}

      {error && (
        <p className="notice danger" role="alert">
          {error}
        </p>
      )}
      {savedMsg && <p className="notice good">{savedMsg}</p>}

      {loading || !globalCfg ? (
        <p className="muted">正在加载岗位配置…</p>
      ) : (
        <>
          {scope === "global" && (
            <section className="roles-section-card">
              <div className="roles-section-head">
                <div>
                  <h3>
                    <span>全局兜底默认</span>
                    <code className="file-chip">defaults</code>
                  </h3>
                  <p className="roles-section-sub">
                    所有未单独覆写的岗位默认沿用这里的 CLI、模型与共享技能包
                  </p>
                </div>
              </div>

              <div className="roles-grid-2">
                <label className="field-label">
                  <span>默认 CLI</span>
                  <select
                    value={globalCfg.defaults.cli}
                    onChange={(e) => {
                      const nextCli = e.target.value as AgentName;
                      updateGlobalDefault({
                        cli: nextCli,
                        ...(nextCli !== globalCfg.defaults.cli ? { model: null } : {}),
                      });
                    }}
                  >
                    {CLI_OPTIONS.map((o) => (
                      <option key={o.value} value={o.value}>
                        {adapterLabel(o.value, o.label)}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="field-label">
                  <span>默认模型</span>
                  <input
                    type="text"
                    placeholder="留空则使用目标 CLI 默认模型"
                    value={globalCfg.defaults.model ?? ""}
                    onChange={(e) => updateGlobalDefault({ model: e.target.value })}
                  />
                </label>

                <label className="field-label">
                  <span>默认推理深度</span>
                  <select
                    value={globalCfg.defaults.reasoning_effort ?? ""}
                    onChange={(e) =>
                      updateGlobalDefault({
                        reasoning_effort: (e.target.value || null) as ReasoningEffort | null,
                      })
                    }
                  >
                    {EFFORT_OPTIONS.map((o) => (
                      <option key={o.value} value={o.value}>
                        {o.label}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="field-label">
                  <span>全局共享 Skills（逗号分隔）</span>
                  <input
                    type="text"
                    placeholder="例如：repo-conventions"
                    value={(globalCfg.defaults.skills ?? []).join(", ")}
                    onChange={(e) => updateGlobalDefault({ skills: parseCsvList(e.target.value) })}
                  />
                </label>
              </div>
            </section>
          )}

          <div className="roles-list-head">
            <h3>
              {scope === "global"
                ? "7 个标准岗位（点击展开定制）"
                : `项目「${activeProject?.name ?? scope}」岗位局部覆盖`}
            </h3>
            <button type="button" className="ghost compact" onClick={toggleAllRoles}>
              {allExpanded ? "全部收起" : "全部展开"}
            </button>
          </div>

          <div className="roles-accordion">
            {ROLE_META.map((meta) => {
              const diag = diagByRole[meta.name];
              const roleVal: RoleConfigItem =
                scope === "global"
                  ? (globalCfg.roles[meta.name] ?? {})
                  : (projectOverride.roles?.[meta.name] ?? {});
              const isOpen = openRoles.has(meta.name);
              const isCustomized = hasAnyRoleField(roleVal);
              const onPatch = (patch: Partial<RoleConfigItem>) =>
                scope === "global"
                  ? updateGlobalRole(meta.name, patch)
                  : updateProjectRole(meta.name, patch);

              const effectiveCli = roleVal.cli ?? diag?.cli ?? globalCfg.defaults.cli;
              const effectiveModel =
                roleVal.model?.trim() ||
                (roleVal.cli && roleVal.cli !== globalCfg.defaults.cli
                  ? null
                  : (diag?.model ?? globalCfg.defaults.model));
              const summaryText = effectiveModel ? `${effectiveCli} · ${effectiveModel}` : effectiveCli;
              const currentSkills = roleVal.skills ?? [];

              return (
                <section
                  key={meta.name}
                  className={`role-item ${isOpen ? "is-open" : ""} ${isCustomized ? "is-customized" : ""}`.trim()}
                >
                  <button
                    type="button"
                    className="role-item-toggle"
                    aria-expanded={isOpen}
                    onClick={() => toggleRole(meta.name)}
                  >
                    <div className="role-item-left">
                      <span className="role-item-chevron" aria-hidden="true">
                        {isOpen ? <IconChevronDown size={15} /> : <IconChevronRight size={15} />}
                      </span>
                      <div className="role-item-title-block">
                        <div className="role-item-title-row">
                          <strong>{meta.label}</strong>
                          <code className="file-chip">{meta.name}</code>
                          <span className={`role-mode-tag ${meta.readonly ? "ro" : ""}`}>
                            {meta.readonly ? "只读" : "读写"}
                          </span>
                        </div>
                        <span className="role-item-desc">{meta.desc}</span>
                      </div>
                    </div>

                    <div className="role-item-right">
                      <span className="role-summary-pill" title={summaryText}>
                        {summaryText}
                      </span>
                      {diag && (
                        <>
                          <span className="file-chip">{SOURCE_LABEL[diag.source] ?? diag.source}</span>
                          <span
                            className={`badge ${diag.ready ? "good" : "danger"}`}
                            title={diag.errors.join("；") || undefined}
                          >
                            <span className="badge-dot" aria-hidden="true" />
                            {diag.ready ? "就绪" : "异常"}
                          </span>
                        </>
                      )}
                    </div>
                  </button>

                  {isOpen && (
                    <div className="role-item-body">
                      {diag && diag.errors.length > 0 && (
                        <p className="notice danger" role="alert">
                          {diag.errors.join("；")}
                        </p>
                      )}
                      {diag && diag.warnings.length > 0 && (
                        <p className="notice warning">{diag.warnings.join("；")}</p>
                      )}

                      <div className="roles-grid-2">
                        <label className="field-label">
                          <span>执行 CLI</span>
                          <select
                            value={roleVal.cli ?? ""}
                            onChange={(e) => {
                              const nextCli = (e.target.value || null) as AgentName | null;
                              onPatch({
                                cli: nextCli,
                                ...(nextCli !== (roleVal.cli ?? null) ? { model: null } : {}),
                              });
                            }}
                          >
                            <option value="">
                              继承默认（{diag?.cli ?? globalCfg.defaults.cli}）
                            </option>
                            {CLI_OPTIONS.map((o) => (
                              <option key={o.value} value={o.value}>
                                {adapterLabel(o.value, o.label)}
                              </option>
                            ))}
                          </select>
                        </label>

                        <label className="field-label">
                          <span>模型</span>
                          <input
                            type="text"
                            placeholder={
                              diag?.model ? `继承（${diag.model}）` : "留空则使用 CLI 默认模型"
                            }
                            value={roleVal.model ?? ""}
                            onChange={(e) => onPatch({ model: e.target.value || null })}
                          />
                        </label>

                        <label className="field-label">
                          <span>推理深度</span>
                          <select
                            value={roleVal.reasoning_effort ?? ""}
                            onChange={(e) =>
                              onPatch({
                                reasoning_effort: (e.target.value || null) as ReasoningEffort | null,
                              })
                            }
                          >
                            {EFFORT_OPTIONS.map((o) => (
                              <option key={o.value} value={o.value}>
                                {o.value
                                  ? o.label
                                  : `继承（${diag?.reasoning_effort ?? "默认"}）`}
                              </option>
                            ))}
                          </select>
                        </label>

                        <label className="field-label">
                          <span>挂载 Skills（逗号分隔）</span>
                          <input
                            type="text"
                            placeholder={
                              diag?.skills?.length
                                ? `已生效：${diag.skills.join(", ")}`
                                : "输入技能包名称，如 security-checklist"
                            }
                            value={currentSkills.join(", ")}
                            onChange={(e) => onPatch({ skills: parseCsvList(e.target.value) })}
                          />
                        </label>
                      </div>

                      {availableSkills.length > 0 && (
                        <div className="role-skill-suggestions">
                          <span className="field-hint">快速挂载：</span>
                          {availableSkills.map((sk) => {
                            const active = currentSkills.includes(sk.name);
                            return (
                              <button
                                key={sk.name}
                                type="button"
                                className={`role-skill-chip ${active ? "active" : ""}`.trim()}
                                title={sk.description || sk.scope}
                                onClick={() => toggleSkillChip(meta.name, currentSkills, sk.name)}
                              >
                                {active ? "✓ " : "+ "}
                                {sk.name}
                              </button>
                            );
                          })}
                        </div>
                      )}

                      <div className="roles-stack-fields">
                        <label className="field-label">
                          <span>角色补充说明（prompt）</span>
                          <input
                            type="text"
                            placeholder="可选：补充该岗位的审查侧重或编码偏好（不会破坏内核门禁协议）"
                            value={roleVal.prompt ?? ""}
                            onChange={(e) => onPatch({ prompt: e.target.value || null })}
                          />
                        </label>

                        <label className="field-label">
                          <span>
                            附加规则（rules）
                            <span className="field-hint" style={{ marginLeft: 8 }}>
                              每行一条，便于清晰评审与后续调优写回
                            </span>
                          </span>
                          <textarea
                            rows={2}
                            placeholder={"例如：\n涉及金额计算必须检查精度与幂等\n忽略纯命名风格建议"}
                            value={(roleVal.rules ?? []).join("\n")}
                            onChange={(e) => onPatch({ rules: parseLineList(e.target.value) })}
                          />
                        </label>
                      </div>

                      {isCustomized && (
                        <div className="role-card-actions">
                          <button
                            type="button"
                            className="ghost compact"
                            onClick={() => clearRoleOverride(meta.name)}
                          >
                            {scope === "global" ? "清空此岗位定制" : "恢复继承全局"}
                          </button>
                        </div>
                      )}
                    </div>
                  )}
                </section>
              );
            })}
          </div>
        </>
      )}
    </Drawer>
  );
}
