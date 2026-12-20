import { useCallback, useEffect, useMemo, useState } from "react";
import {
  api,
  type AgentConfig,
  type AgentName,
  type AgentOverrideConfig,
  type AvailableSkill,
  type CapabilityMatrix,
  type ManagedChangeItem,
  type ManagedConfigItem,
  type ManagedConfigResponse,
  type ReasoningEffort,
  type RoleConfigItem,
  type RoleDiagnostic,
  type RoleName,
} from "../api/client";
import { requirementsApi, type BusinessProject } from "../api/requirements";
import { unavailableAgentLabel } from "./agentLabels";
import { Drawer } from "./Drawer";
import { IconChevronDown, IconChevronRight } from "./Icons";
import { ManagedHistoryInline } from "./ManagedHistoryInline";
import {
  isDraftDifferent,
  itemToDraftString,
  RuntimePolicyTab,
  type PolicyDraftMap,
} from "./RuntimePolicyTab";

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

function sameStringList(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false;
  return a.every((item, idx) => item === b[idx]);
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
      Object.keys(item.resource_overrides ?? {}).length ||
      item.inherit_skills === false ||
      item.timeout_sec,
  );
}

type DrawerTab = "roles" | "policy";

export function RolesConfigDrawer({
  projects,
  onSaved,
  onClose,
}: {
  projects: BusinessProject[];
  onSaved: () => Promise<void> | void;
  onClose: () => void;
}) {
  const [activeTab, setActiveTab] = useState<DrawerTab>("roles");

  // -- Roles tab state --
  const [roleScope, setRoleScope] = useState<string>("global");
  const [roleFilter, setRoleFilter] = useState<"all" | "customized">("all");
  const [globalCfg, setGlobalCfg] = useState<AgentConfig | null>(null);
  const [projectOverride, setProjectOverride] = useState<AgentOverrideConfig>({});
  const [diagnostics, setDiagnostics] = useState<RoleDiagnostic[]>([]);
  const [adapters, setAdapters] = useState<CapabilityMatrix[]>([]);
  const [availableSkills, setAvailableSkills] = useState<AvailableSkill[]>([]);
  const [openRoles, setOpenRoles] = useState<Set<RoleName>>(() => new Set());
  const [rolesLoading, setRolesLoading] = useState(true);
  const [rolesDirty, setRolesDirty] = useState(false);

  // Managed shared rules (single source of truth with run-reviews.db for global scope)
  const [sharedManaged, setSharedManaged] = useState<ManagedConfigResponse | null>(null);
  const [sharedRuleDrafts, setSharedRuleDrafts] = useState<Partial<Record<RoleName, string[]>>>({});
  const [openRuleHistory, setOpenRuleHistory] = useState<RoleName | null>(null);

  // -- Runtime Policy tab state --
  const [policyScope, setPolicyScope] = useState<string>("shared");
  const [policyData, setPolicyData] = useState<ManagedConfigResponse | null>(null);
  const [policyDrafts, setPolicyDrafts] = useState<PolicyDraftMap>({});
  const [policyLoading, setPolicyLoading] = useState(false);

  // -- Shared drawer status --
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [savedMsg, setSavedMsg] = useState("");

  const activeProject =
    roleScope === "global" ? null : (projects.find((p) => p.project_id === roleScope) ?? null);

  const sharedManagedByTarget = useMemo(() => {
    const map: Record<string, ManagedConfigItem> = {};
    for (const item of sharedManaged?.items ?? []) map[item.target] = item;
    return map;
  }, [sharedManaged]);

  const syncSharedRuleDrafts = useCallback((managed: ManagedConfigResponse) => {
    const next: Partial<Record<RoleName, string[]>> = {};
    for (const meta of ROLE_META) {
      const item = managed.items.find((i) => i.target === `roles.${meta.name}.rules`);
      if (item && Array.isArray(item.effective_value)) {
        next[meta.name] = item.effective_value;
      } else {
        next[meta.name] = [];
      }
    }
    setSharedRuleDrafts(next);
  }, []);

  const loadRoleScope = useCallback(
    async (targetScope: string) => {
      setRolesLoading(true);
      setError("");
      setSavedMsg("");
      setRolesDirty(false);
      try {
        const [globalData, managedData] = await Promise.all([
          api.getGlobalRoles(),
          api.getManagedConfig("shared"),
        ]);
        setGlobalCfg(globalData.agent);
        setAvailableSkills(globalData.available_skills);
        setAdapters(globalData.adapters ?? []);
        setSharedManaged(managedData);
        syncSharedRuleDrafts(managedData);
        if (policyScope === "shared") {
          setPolicyData(managedData);
          setPolicyDrafts({});
        }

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
        setRolesLoading(false);
      }
    },
    [policyScope, syncSharedRuleDrafts],
  );

  const loadPolicyScope = useCallback(
    async (targetScope: string) => {
      setPolicyLoading(true);
      setError("");
      setSavedMsg("");
      try {
        const res = await api.getManagedConfig(targetScope);
        setPolicyData(res);
        setPolicyDrafts({});
        if (targetScope === "shared") {
          setSharedManaged(res);
          syncSharedRuleDrafts(res);
        }
      } catch (cause) {
        setError(String((cause as Error).message));
      } finally {
        setPolicyLoading(false);
      }
    },
    [syncSharedRuleDrafts],
  );

  useEffect(() => {
    void loadRoleScope(roleScope);
  }, [roleScope, loadRoleScope]);

  useEffect(() => {
    if (activeTab === "policy") {
      void loadPolicyScope(policyScope);
    }
  }, [activeTab, policyScope, loadPolicyScope]);

  const diagByRole = useMemo(
    () => Object.fromEntries(diagnostics.map((d) => [d.role_name, d])),
    [diagnostics],
  );

  const readyAdapters = useMemo(
    () => adapters.filter((a) => a.installed && a.authenticated && a.read_only_enforced),
    [adapters],
  );

  const readyRoleCount = diagnostics.filter((d) => d.ready).length;

  const isRoleCustomized = useCallback(
    (name: RoleName): boolean => {
      if (roleScope === "global") {
        const item = globalCfg?.roles[name];
        const managedRule = sharedManagedByTarget[`roles.${name}.rules`];
        const draftRules = sharedRuleDrafts[name] ?? [];
        return (
          hasAnyRoleField(item) ||
          Boolean(managedRule?.is_overridden) ||
          draftRules.length > 0
        );
      }
      return hasAnyRoleField(projectOverride.roles?.[name]);
    },
    [roleScope, globalCfg, projectOverride, sharedManagedByTarget, sharedRuleDrafts],
  );

  const customizedRoleCount = useMemo(
    () => ROLE_META.filter((m) => isRoleCustomized(m.name)).length,
    [isRoleCustomized],
  );

  const visibleRoles = useMemo(
    () =>
      roleFilter === "customized"
        ? ROLE_META.filter((m) => isRoleCustomized(m.name))
        : ROLE_META,
    [roleFilter, isRoleCustomized],
  );

  const allExpanded = visibleRoles.length > 0 && visibleRoles.every((r) => openRoles.has(r.name));

  const policyOverrideCount = useMemo(() => {
    const items = (policyData ?? sharedManaged)?.items ?? [];
    return items.filter(
      (i) => (i.group === "steps" || i.group === "prompts") && i.is_overridden,
    ).length;
  }, [policyData, sharedManaged]);

  const policyDirtyTargets = useMemo(() => {
    if (!policyData) return [];
    return policyData.items.filter(
      (item) =>
        (item.group === "steps" || item.group === "prompts") &&
        isDraftDifferent(item, policyDrafts[item.target]),
    );
  }, [policyData, policyDrafts]);

  const sharedRulesDirty = useMemo(() => {
    if (roleScope !== "global") return false;
    return ROLE_META.some((meta) => {
      const item = sharedManagedByTarget[`roles.${meta.name}.rules`];
      const base = Array.isArray(item?.effective_value) ? item.effective_value : [];
      const cur = sharedRuleDrafts[meta.name] ?? base;
      return !sameStringList(base, cur);
    });
  }, [roleScope, sharedManagedByTarget, sharedRuleDrafts]);

  const isCurrentTabDirty =
    activeTab === "roles" ? rolesDirty || sharedRulesDirty : policyDirtyTargets.length > 0;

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
    else setOpenRoles(new Set(visibleRoles.map((r) => r.name)));
  };

  const updateGlobalDefault = (patch: Partial<AgentConfig["defaults"]>) => {
    setRolesDirty(true);
    setSavedMsg("");
    setGlobalCfg((cur) => (cur ? { ...cur, defaults: { ...cur.defaults, ...patch } } : cur));
  };

  const updateGlobalRole = (role: RoleName, patch: Partial<RoleConfigItem>) => {
    setRolesDirty(true);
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
    setRolesDirty(true);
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
    setRolesDirty(true);
    setSavedMsg("");
    if (roleScope === "global") {
      setGlobalCfg((cur) => {
        if (!cur) return cur;
        const nextRoles = { ...cur.roles };
        delete nextRoles[role];
        return { ...cur, roles: nextRoles };
      });
      const def = sharedManagedByTarget[`roles.${role}.rules`]?.default_value;
      setSharedRuleDrafts((prev) => ({ ...prev, [role]: Array.isArray(def) ? def : [] }));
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
    const next = exists
      ? currentSkills.filter((s) => s !== skillName)
      : [...currentSkills, skillName];
    if (roleScope === "global") updateGlobalRole(role, { skills: next });
    else updateProjectRole(role, { skills: next });
  };

  const handleResetSharedRule = async (role: RoleName) => {
    setError("");
    setSavedMsg("");
    try {
      const next = await api.restoreManagedTarget(`roles.${role}.rules`, "shared", null);
      setSharedManaged(next);
      syncSharedRuleDrafts(next);
      if (policyScope === "shared") setPolicyData(next);
      setSavedMsg(`已恢复「${ROLE_META.find((r) => r.name === role)?.label}」附加规则为默认`);
      await onSaved();
    } catch (cause) {
      setError(String((cause as Error).message));
    }
  };

  const handleSharedManagedRestored = (next: ManagedConfigResponse) => {
    setSharedManaged(next);
    syncSharedRuleDrafts(next);
    if (policyScope === "shared") setPolicyData(next);
    setSavedMsg("已恢复为所选历史版本");
    void onSaved();
  };

  const handleResetPolicyItem = async (target: string) => {
    setError("");
    setSavedMsg("");
    const item = policyData?.items.find((i) => i.target === target);
    if (!item) return;
    // If not yet saved on server, just clear local draft
    if (!item.is_overridden) {
      setPolicyDrafts((prev) => {
        const next = { ...prev };
        delete next[target];
        return next;
      });
      return;
    }
    try {
      const next = await api.restoreManagedTarget(target, policyScope, null);
      setPolicyData(next);
      setPolicyDrafts((prev) => {
        const copy = { ...prev };
        delete copy[target];
        return copy;
      });
      if (policyScope === "shared") {
        setSharedManaged(next);
        syncSharedRuleDrafts(next);
      }
      setSavedMsg(`已恢复「${item.label}」为${policyScope === "shared" ? "系统默认" : "继承共享"}`);
      await onSaved();
    } catch (cause) {
      setError(String((cause as Error).message));
    }
  };

  const handlePolicyRestored = (next: ManagedConfigResponse) => {
    setPolicyData(next);
    setPolicyDrafts({});
    if (policyScope === "shared") {
      setSharedManaged(next);
      syncSharedRuleDrafts(next);
    }
    setSavedMsg("已恢复为所选历史版本");
    void onSaved();
  };

  const handleDiscard = () => {
    setError("");
    setSavedMsg("");
    if (activeTab === "roles") {
      void loadRoleScope(roleScope);
    } else {
      setPolicyDrafts({});
    }
  };

  const handleSaveRoles = async () => {
    if (roleScope === "global") {
      if (!globalCfg) return;
      const cleanedRoles: Partial<Record<RoleName, RoleConfigItem>> = {};
      for (const { name } of ROLE_META) {
        const item = globalCfg.roles[name];
        if (!item) continue;
        const cleaned: RoleConfigItem = {};
        if (item.cli) {
          cleaned.cli = item.cli;
          cleaned.model = item.model?.trim() ? item.model.trim() : null;
        } else if (item.model?.trim()) {
          cleaned.model = item.model.trim();
        }
        if (item.reasoning_effort) cleaned.reasoning_effort = item.reasoning_effort;
        if (item.prompt?.trim()) cleaned.prompt = item.prompt.trim();
        if (item.rules?.length) cleaned.rules = item.rules;
        if (item.skills?.length) cleaned.skills = item.skills;
        if (item.inherit_skills === false) cleaned.inherit_skills = false;
        if (item.resource_overrides) cleaned.resource_overrides = item.resource_overrides;
        if (item.timeout_sec) cleaned.timeout_sec = item.timeout_sec;
        if (Object.keys(cleaned).length > 0) cleanedRoles[name] = cleaned;
      }

      // Sync changed rules to run-reviews.db (shared scope) as single source of truth
      const managedRuleChanges: ManagedChangeItem[] = [];
      for (const { name } of ROLE_META) {
        const target = `roles.${name}.rules`;
        const managedItem = sharedManagedByTarget[target];
        const base = Array.isArray(managedItem?.effective_value)
          ? managedItem.effective_value
          : [];
        const nextRules = sharedRuleDrafts[name] ?? base;
        if (!sameStringList(base, nextRules)) {
          const defVal = Array.isArray(managedItem?.default_value) ? managedItem.default_value : [];
          if (sameStringList(nextRules, defVal) && managedItem?.is_overridden) {
            managedRuleChanges.push({ target, reset: true });
          } else {
            managedRuleChanges.push({ target, value: nextRules });
          }
        }
      }

      if (rolesDirty) {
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
      }

      if (managedRuleChanges.length > 0) {
        const nextManaged = await api.putManagedConfig("shared", managedRuleChanges);
        setSharedManaged(nextManaged);
        syncSharedRuleDrafts(nextManaged);
        if (policyScope === "shared") setPolicyData(nextManaged);
      }

      setRolesDirty(false);
      setSavedMsg("全局岗位配置已保存");
    } else if (activeProject) {
      const cleanedRoles: Partial<Record<RoleName, RoleConfigItem>> = {};
      for (const { name } of ROLE_META) {
        const item = projectOverride.roles?.[name];
        if (!item) continue;
        const cleaned: RoleConfigItem = {};
        if (item.cli) {
          cleaned.cli = item.cli;
          cleaned.model = item.model?.trim() ? item.model.trim() : null;
        } else if (item.model?.trim()) {
          cleaned.model = item.model.trim();
        }
        if (item.reasoning_effort) cleaned.reasoning_effort = item.reasoning_effort;
        if (item.prompt?.trim()) cleaned.prompt = item.prompt.trim();
        if (item.rules && item.rules.length > 0) cleaned.rules = item.rules;
        if (item.skills && item.skills.length > 0) cleaned.skills = item.skills;
        if (item.resource_overrides) cleaned.resource_overrides = item.resource_overrides;
        if (Object.keys(cleaned).length > 0) cleanedRoles[name] = cleaned;
      }
      const nextAgent: AgentOverrideConfig | null =
        Object.keys(cleanedRoles).length > 0 ? { roles: cleanedRoles } : null;
      await requirementsApi.saveProject({ ...activeProject, agent: nextAgent });
      await loadRoleScope(roleScope);
      setSavedMsg(`已保存项目「${activeProject.name}」的岗位覆盖`);
    }
  };

  const handleSavePolicy = async () => {
    if (!policyData || policyDirtyTargets.length === 0) return;
    const changes: ManagedChangeItem[] = [];
    for (const item of policyDirtyTargets) {
      const raw = (policyDrafts[item.target] ?? itemToDraftString(item)).trim();
      if (item.value_type === "int") {
        if (!raw) throw new Error(`${item.label} 不能为空`);
        const num = Number(raw);
        if (!Number.isInteger(num)) throw new Error(`${item.label} 请输入整数`);
        changes.push({ target: item.target, value: num });
      } else if (item.value_type === "float_nullable") {
        if (!raw) {
          changes.push({ target: item.target, value: null });
        } else {
          const num = Number(raw);
          if (Number.isNaN(num) || num <= 0) throw new Error(`${item.label} 请输入大于 0 的数字`);
          changes.push({ target: item.target, value: num });
        }
      } else if (item.value_type === "text") {
        if (!raw) throw new Error(`${item.label} 不能为空`);
        changes.push({ target: item.target, value: raw });
      }
    }

    const next = await api.putManagedConfig(policyScope, changes);
    setPolicyData(next);
    setPolicyDrafts({});
    if (policyScope === "shared") {
      setSharedManaged(next);
      syncSharedRuleDrafts(next);
    }
    setSavedMsg(`已保存 ${changes.length} 项运行策略修改`);
  };

  const handleSave = async () => {
    setError("");
    setSavedMsg("");
    setSaving(true);
    try {
      if (activeTab === "roles") {
        await handleSaveRoles();
      } else {
        await handleSavePolicy();
      }
      await onSaved();
    } catch (cause) {
      setError(String((cause as Error).message));
    } finally {
      setSaving(false);
    }
  };

  const defaultCliNotReady =
    roleScope === "global" &&
    globalCfg !== null &&
    readyAdapters.length > 0 &&
    !readyAdapters.some((a) => a.cli_name === globalCfg.defaults.cli);

  const recommendedCli = readyAdapters[0]?.cli_name as AgentName | undefined;

  const adapterLabel = (cli: AgentName, baseLabel: string) => {
    const cap = adapters.find((a) => a.cli_name === cli);
    if (!cap) return baseLabel;
    if (!cap.installed) return `${baseLabel} · ${unavailableAgentLabel(cap.cli_version)}`;
    if (!cap.authenticated) return `${baseLabel} · 认证未通过`;
    return `${baseLabel} · ${cap.read_only_enforced ? "已就绪" : "只读限权不可用"}`;
  };

  return (
    <Drawer
      open
      size="lg"
      title="岗位与运行配置"
      subtitle="统一管理 7 个执行岗位、步骤护栏参数与阶段指导提示词，支持轻量历史回退。"
      onClose={onClose}
      footer={
        <>
          <span className={`drawer-save-status ${isCurrentTabDirty ? "is-dirty" : ""}`.trim()}>
            {isCurrentTabDirty && <span className="status-dot-amber" aria-hidden="true" />}
            {savedMsg
              ? savedMsg
              : isCurrentTabDirty
                ? "有未保存的更改"
                : "配置保存后对后续新步骤即时生效"}
          </span>
          <div className="inline-actions">
            {isCurrentTabDirty && (
              <button
                type="button"
                className="ghost"
                disabled={saving}
                onClick={handleDiscard}
              >
                放弃更改
              </button>
            )}
            <button type="button" className="secondary" onClick={onClose}>
              关闭
            </button>
            <button
              type="button"
              className="primary"
              disabled={saving || (activeTab === "roles" ? rolesLoading : policyLoading) || !isCurrentTabDirty}
              onClick={handleSave}
            >
              {saving ? "保存中…" : "保存配置"}
            </button>
          </div>
        </>
      }
    >
      <div className="config-drawer-tabs" role="tablist" aria-label="配置模块切换">
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "roles"}
          className={`config-drawer-tab ${activeTab === "roles" ? "active" : ""}`.trim()}
          onClick={() => {
            setError("");
            setSavedMsg("");
            setActiveTab("roles");
          }}
        >
          <span>岗位角色</span>
          <span className="config-tab-count">
            {readyRoleCount}/{ROLE_META.length}
          </span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "policy"}
          className={`config-drawer-tab ${activeTab === "policy" ? "active" : ""}`.trim()}
          onClick={() => {
            setError("");
            setSavedMsg("");
            setActiveTab("policy");
          }}
        >
          <span>运行策略</span>
          <span className={`config-tab-count ${policyOverrideCount > 0 ? "has-override" : ""}`.trim()}>
            {policyOverrideCount > 0 ? `已改 ${policyOverrideCount}` : "24 项"}
          </span>
        </button>
      </div>

      {error && (
        <p className="notice danger" role="alert">
          {error}
        </p>
      )}
      {savedMsg && <p className="notice good">{savedMsg}</p>}

      {activeTab === "policy" ? (
        <RuntimePolicyTab
          data={policyData}
          scope={policyScope}
          drafts={policyDrafts}
          loading={policyLoading}
          onScopeChange={(nextScope) => setPolicyScope(nextScope)}
          onDraftChange={(target, value) => {
            setSavedMsg("");
            setPolicyDrafts((prev) => ({ ...prev, [target]: value }));
          }}
          onResetItem={handleResetPolicyItem}
          onRestored={handlePolicyRestored}
        />
      ) : (
        <>
          <div className="roles-scope-bar">
            <div className="roles-scope-picker">
              <span className="roles-scope-label">配置层级</span>
              <select
                value={roleScope}
                onChange={(e) => setRoleScope(e.target.value)}
                aria-label="选择配置层级"
              >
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
                {readyRoleCount}/{ROLE_META.length} 就绪
              </span>
              {customizedRoleCount > 0 && (
                <span className="badge info">已定制 {customizedRoleCount}</span>
              )}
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

          {rolesLoading || !globalCfg ? (
            <p className="muted">正在加载岗位配置…</p>
          ) : (
            <>
              {roleScope === "global" && (
                <section className="roles-section-card">
                  <div className="roles-section-head">
                    <div>
                      <h3>
                        <span>全局默认策略</span>
                        <code className="file-chip">defaults</code>
                      </h3>
                      <p className="roles-section-sub">
                        所有未单独覆写的岗位自动继承这里的 CLI、模型与共享技能包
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
                <div className="roles-list-head-left">
                  <h3>
                    {roleScope === "global"
                      ? "标准岗位配置"
                      : `项目「${activeProject?.name ?? roleScope}」局部覆盖`}
                  </h3>
                  <div className="segmented-pills compact">
                    <button
                      type="button"
                      className={`segmented-pill ${roleFilter === "all" ? "active" : ""}`.trim()}
                      onClick={() => setRoleFilter("all")}
                    >
                      全部 ({ROLE_META.length})
                    </button>
                    <button
                      type="button"
                      className={`segmented-pill ${roleFilter === "customized" ? "active" : ""}`.trim()}
                      onClick={() => setRoleFilter("customized")}
                    >
                      已定制 ({customizedRoleCount})
                    </button>
                  </div>
                </div>
                <button type="button" className="ghost compact" onClick={toggleAllRoles}>
                  {allExpanded ? "全部收起" : "全部展开"}
                </button>
              </div>

              {visibleRoles.length === 0 ? (
                <div className="policy-empty">
                  <p className="muted">当前层级下暂无单独定制的岗位，所有岗位均沿用默认配置。</p>
                </div>
              ) : (
                <div className="roles-accordion">
                  {visibleRoles.map((meta) => {
                    const diag = diagByRole[meta.name];
                    const roleVal: RoleConfigItem =
                      roleScope === "global"
                        ? (globalCfg.roles[meta.name] ?? {})
                        : (projectOverride.roles?.[meta.name] ?? {});
                    const isOpen = openRoles.has(meta.name);
                    const isCustomized = isRoleCustomized(meta.name);
                    const onPatch = (patch: Partial<RoleConfigItem>) =>
                      roleScope === "global"
                        ? updateGlobalRole(meta.name, patch)
                        : updateProjectRole(meta.name, patch);

                    const effectiveCli = roleVal.cli ?? diag?.cli ?? globalCfg.defaults.cli;
                    const effectiveModel =
                      roleVal.model?.trim() ||
                      (roleVal.cli && roleVal.cli !== globalCfg.defaults.cli
                        ? null
                        : (diag?.model ?? globalCfg.defaults.model));
                    const summaryText = effectiveModel
                      ? `${effectiveCli} · ${effectiveModel}`
                      : effectiveCli;
                    const currentSkills = roleVal.skills ?? [];

                    const managedRule = sharedManagedByTarget[`roles.${meta.name}.rules`];
                    const activeRules =
                      roleScope === "global"
                        ? (sharedRuleDrafts[meta.name] ?? [])
                        : (roleVal.rules ?? []);
                    const isRuleHistoryOpen = openRuleHistory === meta.name;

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
                                {activeRules.length > 0 && (
                                  <span className="role-rules-pill">
                                    {activeRules.length} 条规则
                                  </span>
                                )}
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
                                <span className="file-chip">
                                  {SOURCE_LABEL[diag.source] ?? diag.source}
                                </span>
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

                            <div className="role-subgroup-label">执行引擎</div>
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
                                      reasoning_effort: (e.target.value ||
                                        null) as ReasoningEffort | null,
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

                              {roleScope === "global" ? (
                                <label className="field-label">
                                  <span>单步超时覆盖（秒，可选）</span>
                                  <input
                                    type="number"
                                    min={10}
                                    placeholder="留空则跟随全局步骤护栏"
                                    value={roleVal.timeout_sec ?? ""}
                                    onChange={(e) => {
                                      const raw = e.target.value.trim();
                                      onPatch({
                                        timeout_sec: raw ? Math.max(10, Number(raw)) : null,
                                      });
                                    }}
                                  />
                                </label>
                              ) : (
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
                                    onChange={(e) =>
                                      onPatch({ skills: parseCsvList(e.target.value) })
                                    }
                                  />
                                </label>
                              )}
                            </div>

                            <div className="roles-stack-fields">
                              <div className="role-subgroup-label">技能与提示词</div>

                              {roleScope === "global" && (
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
                                    onChange={(e) =>
                                      onPatch({ skills: parseCsvList(e.target.value) })
                                    }
                                  />
                                </label>
                              )}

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
                                        onClick={() =>
                                          toggleSkillChip(meta.name, currentSkills, sk.name)
                                        }
                                      >
                                        {active ? "✓ " : "+ "}
                                        {sk.name}
                                      </button>
                                    );
                                  })}
                                </div>
                              )}

                              <label className="field-label">
                                <span>角色补充说明（prompt）</span>
                                <input
                                  type="text"
                                  placeholder="可选：补充该岗位的审查侧重或编码偏好（追加在内置角色说明之后）"
                                  value={roleVal.prompt ?? ""}
                                  onChange={(e) => onPatch({ prompt: e.target.value || null })}
                                />
                              </label>

                              <div className="role-rules-field">
                                <div className="role-rules-head">
                                  <div className="role-rules-title">
                                    <span>附加规则（rules）</span>
                                    {roleScope === "global" && managedRule?.is_overridden && (
                                      <span className={`managed-source-tag ${managedRule.source}`}>
                                        {managedRule.source === "review" ? "复盘发布" : "已修改"}
                                      </span>
                                    )}
                                  </div>
                                  {roleScope === "global" && (
                                    <div className="role-rules-tools">
                                      <button
                                        type="button"
                                        className="ghost compact"
                                        onClick={() =>
                                          setOpenRuleHistory((cur) =>
                                            cur === meta.name ? null : meta.name,
                                          )
                                        }
                                      >
                                        {isRuleHistoryOpen ? "收起历史" : "历史"}
                                      </button>
                                      {managedRule?.is_overridden && (
                                        <button
                                          type="button"
                                          className="ghost compact"
                                          onClick={() => handleResetSharedRule(meta.name)}
                                        >
                                          恢复默认
                                        </button>
                                      )}
                                    </div>
                                  )}
                                </div>
                                <textarea
                                  rows={3}
                                  placeholder={
                                    "每行一条，与复盘优化共享生效，例如：\n涉及金额计算必须检查精度与幂等\n忽略纯命名风格建议"
                                  }
                                  value={activeRules.join("\n")}
                                  onChange={(e) => {
                                    const nextLines = parseLineList(e.target.value);
                                    if (roleScope === "global") {
                                      setSavedMsg("");
                                      setSharedRuleDrafts((prev) => ({
                                        ...prev,
                                        [meta.name]: nextLines,
                                      }));
                                    } else {
                                      onPatch({ rules: nextLines });
                                    }
                                  }}
                                />
                                {roleScope === "global" && isRuleHistoryOpen && (
                                  <ManagedHistoryInline
                                    target={`roles.${meta.name}.rules`}
                                    scope="shared"
                                    onRestored={handleSharedManagedRestored}
                                    onClose={() => setOpenRuleHistory(null)}
                                  />
                                )}
                              </div>
                            </div>

                            {isCustomized && (
                              <div className="role-card-actions">
                                <button
                                  type="button"
                                  className="ghost compact"
                                  onClick={() => clearRoleOverride(meta.name)}
                                >
                                  {roleScope === "global" ? "清空此岗位定制" : "恢复继承全局"}
                                </button>
                              </div>
                            )}
                          </div>
                        )}
                      </section>
                    );
                  })}
                </div>
              )}
            </>
          )}
        </>
      )}
    </Drawer>
  );
}
