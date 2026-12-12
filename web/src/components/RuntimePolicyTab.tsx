import { useMemo, useState } from "react";
import {
  type ManagedConfigItem,
  type ManagedConfigResponse,
} from "../api/client";
import { IconChevronDown, IconChevronRight } from "./Icons";
import { ManagedHistoryInline } from "./ManagedHistoryInline";

export type PolicyDraftMap = Record<string, string>;

export function itemToDraftString(item: ManagedConfigItem): string {
  const val = item.effective_value;
  if (val === null || val === undefined) return "";
  if (Array.isArray(val)) return val.join("\n");
  return String(val);
}

export function isDraftDifferent(item: ManagedConfigItem, draft: string | undefined): boolean {
  if (draft === undefined) return false;
  const baseline = itemToDraftString(item);
  if (item.value_type === "text") {
    return draft.trim() !== baseline.trim();
  }
  if (item.value_type === "int" || item.value_type === "float_nullable") {
    return draft.trim() !== baseline.trim();
  }
  return draft !== baseline;
}

export function RuntimePolicyTab({
  data,
  scope,
  drafts,
  loading,
  onScopeChange,
  onDraftChange,
  onResetItem,
  onRestored,
}: {
  data: ManagedConfigResponse | null;
  scope: string;
  drafts: PolicyDraftMap;
  loading: boolean;
  onScopeChange: (nextScope: string) => void;
  onDraftChange: (target: string, value: string) => void;
  onResetItem: (target: string) => Promise<void>;
  onRestored: (next: ManagedConfigResponse) => void;
}) {
  const [filterMode, setFilterMode] = useState<"all" | "modified">("all");
  const [search, setSearch] = useState("");
  const [openPrompts, setOpenPrompts] = useState<Set<string>>(() => new Set());
  const [openHistoryTarget, setOpenHistoryTarget] = useState<string | null>(null);
  const [resettingTarget, setResettingTarget] = useState<string | null>(null);

  const policyItems = useMemo(
    () => (data?.items ?? []).filter((item) => item.group === "steps" || item.group === "prompts"),
    [data],
  );

  const overriddenCount = useMemo(
    () => policyItems.filter((item) => item.is_overridden || isDraftDifferent(item, drafts[item.target])).length,
    [policyItems, drafts],
  );

  const filteredItems = useMemo(() => {
    const q = search.trim().toLowerCase();
    return policyItems.filter((item) => {
      const changed = item.is_overridden || isDraftDifferent(item, drafts[item.target]);
      if (filterMode === "modified" && !changed) return false;
      if (!q) return true;
      return (
        item.label.toLowerCase().includes(q) ||
        item.description.toLowerCase().includes(q) ||
        item.target.toLowerCase().includes(q)
      );
    });
  }, [policyItems, filterMode, search, drafts]);

  const stepItems = useMemo(() => filteredItems.filter((i) => i.group === "steps"), [filteredItems]);
  const stage2Prompts = useMemo(
    () => filteredItems.filter((i) => i.group === "prompts" && i.stage === "stage2"),
    [filteredItems],
  );
  const stage3Prompts = useMemo(
    () => filteredItems.filter((i) => i.group === "prompts" && i.stage === "stage3"),
    [filteredItems],
  );

  const togglePrompt = (target: string) => {
    setOpenPrompts((prev) => {
      const next = new Set(prev);
      if (next.has(target)) next.delete(target);
      else next.add(target);
      return next;
    });
  };

  const toggleHistory = (target: string) => {
    setOpenHistoryTarget((cur) => (cur === target ? null : target));
  };

  const handleReset = async (target: string) => {
    setResettingTarget(target);
    try {
      await onResetItem(target);
    } finally {
      setResettingTarget(null);
    }
  };

  const renderPromptGroup = (title: string, items: ManagedConfigItem[]) => {
    if (items.length === 0) return null;
    return (
      <div className="policy-subgroup">
        <div className="policy-subgroup-head">
          <h4>{title}</h4>
          <span className="field-hint">{items.length} 项</span>
        </div>
        <div className="roles-accordion">
          {items.map((item) => {
            const draft = drafts[item.target] ?? itemToDraftString(item);
            const dirty = isDraftDifferent(item, drafts[item.target]);
            const isOpen = openPrompts.has(item.target);
            const isHistoryOpen = openHistoryTarget === item.target;
            const preview = draft.replace(/\s+/g, " ").trim();

            return (
              <section
                key={item.target}
                className={`role-item ${isOpen ? "is-open" : ""} ${item.is_overridden || dirty ? "is-customized" : ""}`.trim()}
              >
                <button
                  type="button"
                  className="role-item-toggle"
                  aria-expanded={isOpen}
                  onClick={() => togglePrompt(item.target)}
                >
                  <div className="role-item-left">
                    <span className="role-item-chevron" aria-hidden="true">
                      {isOpen ? <IconChevronDown size={15} /> : <IconChevronRight size={15} />}
                    </span>
                    <div className="role-item-title-block">
                      <div className="role-item-title-row">
                        <strong>{item.label}</strong>
                        <code className="file-chip">{item.target.replace(/^prompts\./, "")}</code>
                        {dirty && <span className="managed-dot-tag dirty">未保存</span>}
                        {!dirty && item.is_overridden && (
                          <span className={`managed-source-tag ${item.source}`}>
                            {item.source === "review" ? "复盘发布" : "已修改"}
                          </span>
                        )}
                        {!dirty && !item.is_overridden && item.inherited_from === "shared" && (
                          <span className="managed-source-tag inherited">继承共享</span>
                        )}
                      </div>
                      <span className="role-item-desc">{preview}</span>
                    </div>
                  </div>
                </button>

                {isOpen && (
                  <div className="role-item-body">
                    <p className="field-hint" style={{ marginBottom: 10 }}>
                      {item.description}
                    </p>
                    <div className="policy-default-ref">
                      <span className="policy-default-label">系统默认指导</span>
                      <p>{String(item.default_value ?? "")}</p>
                    </div>
                    <label className="field-label" style={{ marginTop: 10 }}>
                      <span>当前生效指导</span>
                      <textarea
                        rows={4}
                        value={draft}
                        onChange={(e) => onDraftChange(item.target, e.target.value)}
                      />
                    </label>
                    <div className="policy-item-actions">
                      <button
                        type="button"
                        className="ghost compact"
                        onClick={() => toggleHistory(item.target)}
                      >
                        {isHistoryOpen ? "收起历史" : "历史"}
                      </button>
                      {(item.is_overridden || dirty) && (
                        <button
                          type="button"
                          className="ghost compact"
                          disabled={resettingTarget === item.target}
                          onClick={() => handleReset(item.target)}
                        >
                          {resettingTarget === item.target
                            ? "恢复中…"
                            : scope === "shared"
                              ? "恢复默认"
                              : "恢复继承"}
                        </button>
                      )}
                    </div>
                    {isHistoryOpen && (
                      <ManagedHistoryInline
                        target={item.target}
                        scope={scope}
                        onRestored={onRestored}
                        onClose={() => setOpenHistoryTarget(null)}
                      />
                    )}
                  </div>
                )}
              </section>
            );
          })}
        </div>
      </div>
    );
  };

  return (
    <div className="policy-tab-root">
      <div className="roles-scope-bar">
        <div className="roles-scope-picker">
          <span className="roles-scope-label">生效范围</span>
          <select
            value={scope}
            onChange={(e) => onScopeChange(e.target.value)}
            aria-label="选择运行策略生效范围"
          >
            {(data?.scopes ?? [{ id: "shared", label: "共享默认（所有仓库生效）", kind: "shared" }]).map(
              (opt) => (
                <option key={opt.id} value={opt.id}>
                  {opt.kind === "repo" ? `仓库覆盖 · ${opt.label}` : opt.label}
                </option>
              ),
            )}
          </select>
        </div>
        <div className="roles-scope-meta">
          <span className={`badge ${overriddenCount > 0 ? "info" : "neutral"}`}>
            已修改 {overriddenCount} / {policyItems.length}
          </span>
        </div>
      </div>

      <div className="policy-toolbar">
        <div className="segmented-pills" role="tablist" aria-label="筛选配置项">
          <button
            type="button"
            className={`segmented-pill ${filterMode === "all" ? "active" : ""}`.trim()}
            onClick={() => setFilterMode("all")}
          >
            全部 ({policyItems.length})
          </button>
          <button
            type="button"
            className={`segmented-pill ${filterMode === "modified" ? "active" : ""}`.trim()}
            onClick={() => setFilterMode("modified")}
          >
            仅看已修改 ({overriddenCount})
          </button>
        </div>
        <input
          type="search"
          className="policy-search-input"
          placeholder="搜索参数名或提示词…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
      </div>

      {loading && !data ? (
        <p className="muted">正在加载运行策略…</p>
      ) : filteredItems.length === 0 ? (
        <div className="policy-empty">
          <p className="muted">
            {filterMode === "modified"
              ? "当前作用域下还没有已修改的运行策略，所有参数均使用默认值。"
              : "没有匹配的配置项。"}
          </p>
        </div>
      ) : (
        <>
          {stepItems.length > 0 && (
            <section className="policy-section">
              <div className="roles-list-head">
                <div>
                  <h3>步骤护栏与重试上限</h3>
                  <p className="roles-section-sub">控制超时、预算、并发与各阶段自动修复轮次</p>
                </div>
                <span className="field-hint">{stepItems.length} 项</span>
              </div>

              <div className="policy-steps-grid">
                {stepItems.map((item) => {
                  const draft = drafts[item.target] ?? itemToDraftString(item);
                  const dirty = isDraftDifferent(item, drafts[item.target]);
                  const isHistoryOpen = openHistoryTarget === item.target;
                  const defaultLabel =
                    item.default_value === null || item.default_value === undefined
                      ? "不限制"
                      : `${item.default_value}${item.unit ? ` ${item.unit}` : ""}`;

                  return (
                    <div
                      key={item.target}
                      className={`policy-step-card ${item.is_overridden || dirty ? "is-modified" : ""}`.trim()}
                    >
                      <div className="policy-step-head">
                        <div className="policy-step-title">
                          <strong>{item.label}</strong>
                          {dirty && <span className="managed-dot-tag dirty">未保存</span>}
                          {!dirty && item.is_overridden && (
                            <span className={`managed-source-tag ${item.source}`}>
                              {item.source === "review" ? "复盘" : "已改"}
                            </span>
                          )}
                          {!dirty && !item.is_overridden && item.inherited_from === "shared" && (
                            <span className="managed-source-tag inherited">共享</span>
                          )}
                        </div>
                        <div className="policy-step-tools">
                          <button
                            type="button"
                            className="ghost compact"
                            onClick={() => toggleHistory(item.target)}
                          >
                            历史
                          </button>
                          {(item.is_overridden || dirty) && (
                            <button
                              type="button"
                              className="ghost compact"
                              disabled={resettingTarget === item.target}
                              onClick={() => handleReset(item.target)}
                            >
                              {scope === "shared" ? "默认" : "继承"}
                            </button>
                          )}
                        </div>
                      </div>
                      <p className="policy-step-desc">{item.description}</p>
                      <div className="policy-step-input-row">
                        <input
                          type="number"
                          step={item.value_type === "float_nullable" ? "0.5" : "1"}
                          min={item.min ?? undefined}
                          max={item.max ?? undefined}
                          placeholder={item.value_type === "float_nullable" ? "留空表示不限制" : String(item.default_value ?? "")}
                          value={draft}
                          onChange={(e) => onDraftChange(item.target, e.target.value)}
                        />
                        {item.unit && <span className="policy-unit">{item.unit}</span>}
                      </div>
                      <div className="policy-step-foot">
                        <code className="mono">{item.target.replace(/^steps\./, "")}</code>
                        <span>默认：{defaultLabel}</span>
                      </div>
                      {isHistoryOpen && (
                        <ManagedHistoryInline
                          target={item.target}
                          scope={scope}
                          unit={item.unit}
                          onRestored={onRestored}
                          onClose={() => setOpenHistoryTarget(null)}
                        />
                      )}
                    </div>
                  );
                })}
              </div>
            </section>
          )}

          {(stage2Prompts.length > 0 || stage3Prompts.length > 0) && (
            <section className="policy-section">
              <div className="roles-list-head">
                <div>
                  <h3>步骤指导提示词</h3>
                  <p className="roles-section-sub">控制 Stage 2 / Stage 3 各步骤的侧重点，不破坏内核输出协议</p>
                </div>
                <span className="field-hint">{stage2Prompts.length + stage3Prompts.length} 项</span>
              </div>
              {renderPromptGroup("Stage 2 · 规划与实现", stage2Prompts)}
              {renderPromptGroup("Stage 3 · 审查与验证", stage3Prompts)}
            </section>
          )}
        </>
      )}
    </div>
  );
}
