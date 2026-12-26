import type { DeliveryPlan, E2ePlannedCase, E2eTestPlan } from "../api/requirements";

export function validateE2ePlan(plan: DeliveryPlan): string | null {
  const e2e = plan.e2e_test_plan;
  if (!e2e || !e2e.enabled) return null;
  const writable = new Set(
    plan.repositories.filter((r) => r.role === "write").map((r) => r.repo_id),
  );
  if (!e2e.target_repo_id || !writable.has(e2e.target_repo_id)) {
    return "启用 E2E 门禁时，请选择一个可写仓库作为 E2E 目标仓库。";
  }
  if (!e2e.cases.some((c) => c.required)) {
    return "启用 E2E 门禁时，至少需要 1 条必跑（required）用例。";
  }
  const seenIds = new Set<string>();
  const acIds = new Set(plan.acceptance.map((a) => a.id));
  for (const c of e2e.cases) {
    const cid = c.case_id.trim();
    if (!cid || /\s/.test(cid)) {
      return "E2E 用例 ID 不能为空且不能包含空格。";
    }
    if (seenIds.has(cid)) {
      return `存在重复的 E2E 用例 ID：${cid}`;
    }
    seenIds.add(cid);
    const tp = c.target_path.trim().replace(/\\/g, "/");
    const validExt = tp.endsWith(".spec.yaml") || tp.endsWith(".spec.yml");
    if (!tp.startsWith("e2e/") || tp.includes("..") || tp.length <= 4 || !validExt) {
      return `用例 ${cid} 的目标路径必须位于 e2e/ 目录下且以 .spec.yaml 或 .spec.yml 结尾（例如 e2e/specs/requirements/<requirement_id>.spec.yaml）。`;
    }
    for (const ac of c.ac_ids) {
      if (ac && !acIds.has(ac)) {
        return `用例 ${cid} 关联了不存在的验收标准：${ac}`;
      }
    }
  }
  return null;
}

function normalizeRequirementSlug(requirementId: string): string {
  const cleaned = requirementId.trim().replace(/[^A-Za-z0-9_-]/g, "-").replace(/-+/g, "-").replace(/^-|-$/g, "");
  return cleaned || "req";
}

export function makeDefaultE2eCase(
  plan: DeliveryPlan,
  requirementId: string,
  existingCases: E2ePlannedCase[],
): E2ePlannedCase {
  const firstAc = plan.acceptance[0]?.id;
  const reqSlug = normalizeRequirementSlug(requirementId);
  const idPrefix = reqSlug.toUpperCase();
  const usedIds = new Set(existingCases.map((item) => item.case_id.trim()));
  let seq = existingCases.length + 1;
  let candidateId = `${idPrefix}-E2E-${String(seq).padStart(3, "0")}`;
  while (usedIds.has(candidateId)) {
    seq += 1;
    candidateId = `${idPrefix}-E2E-${String(seq).padStart(3, "0")}`;
  }
  return {
    case_id: candidateId,
    ac_ids: firstAc ? [firstAc] : [],
    action: "create",
    target_path: `e2e/specs/requirements/${reqSlug}.spec.yaml`,
    summary: "核心业务端到端主流程验收",
    required: true,
    kind: "web_ui",
  };
}

export function E2ePlanEditor({
  requirementId,
  plan,
  editable,
  onChangePlan,
}: {
  requirementId: string;
  plan: DeliveryPlan;
  editable: boolean;
  onChangePlan: (next: DeliveryPlan) => void;
}) {
  const reqSlug = normalizeRequirementSlug(requirementId);
  const idPrefix = reqSlug.toUpperCase();
  const writableRepos = plan.repositories.filter((r) => r.role === "write").map((r) => r.repo_id);
  const soleTarget = writableRepos.length === 1 ? writableRepos[0] : null;
  const allAcIds = plan.acceptance.map((a) => a.id);
  const e2e: E2eTestPlan = plan.e2e_test_plan ?? {
    enabled: false,
    target_repo_id: soleTarget,
    cases: [],
    regression_tags: [],
    notes: "",
  };

  const validationError = validateE2ePlan(plan);

  const patchE2e = (next: E2eTestPlan) => {
    onChangePlan({ ...plan, e2e_test_plan: next });
  };

  const handleToggleEnabled = (enabled: boolean) => {
    if (!editable) return;
    if (enabled) {
      const targetRepo =
        e2e.target_repo_id && writableRepos.includes(e2e.target_repo_id)
          ? e2e.target_repo_id
          : soleTarget;
      const cases = e2e.cases.length > 0 ? e2e.cases : [makeDefaultE2eCase(plan, requirementId, [])];
      patchE2e({ ...e2e, enabled: true, target_repo_id: targetRepo, cases });
    } else {
      patchE2e({ ...e2e, enabled: false });
    }
  };

  const updateCase = (idx: number, patch: Partial<E2ePlannedCase>) => {
    patchE2e({
      ...e2e,
      cases: e2e.cases.map((item, i) => (i === idx ? { ...item, ...patch } : item)),
    });
  };

  const removeCase = (idx: number) => {
    patchE2e({
      ...e2e,
      cases: e2e.cases.filter((_, i) => i !== idx),
    });
  };

  const addCase = () => {
    patchE2e({
      ...e2e,
      cases: [...e2e.cases, makeDefaultE2eCase(plan, requirementId, e2e.cases)],
    });
  };

  const requiredCount = e2e.cases.filter((c) => c.required).length;

  return (
    <section className="panel form-stack" aria-label="E2E 端到端验收计划">
      <div className="section-heading" style={{ justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 8 }}>
        <div className="inline-actions" style={{ gap: 8 }}>
          <h3>E2E 端到端验收门禁</h3>
          <span className={`badge ${e2e.enabled ? "active" : ""}`}>
            {e2e.enabled
              ? `已启用 · ${requiredCount} 条必跑用例`
              : "未启用（沿用原交付流程）"}
          </span>
          {e2e.enabled && e2e.target_repo_id && (
            <span className="muted" style={{ fontSize: 12.5 }}>
              目标仓：<code>{e2e.target_repo_id}</code>
            </span>
          )}
        </div>

        {editable && (
          <label style={{ display: "inline-flex", alignItems: "center", gap: 6, cursor: "pointer", fontSize: 13 }}>
            <input
              type="checkbox"
              checked={e2e.enabled}
              onChange={(event) => handleToggleEnabled(event.target.checked)}
            />
            <span>启用 E2E 端到端验收门禁</span>
          </label>
        )}
      </div>

      <p className="muted" style={{ margin: 0, fontSize: 12.5 }}>
        {e2e.enabled
          ? "启用后，各仓库完成仓内验收后必须通过正式 E2E 验收（或针对当前快照申请受控豁免）才能最终完成需求交付。"
          : "关闭时不影响原需求交付流程，无需执行 E2E 门禁。"}
      </p>

      {validationError && editable && (
        <p className="notice danger" role="alert" style={{ margin: 0 }}>
          {validationError}
        </p>
      )}

      {e2e.enabled && (
        <div className="form-stack" style={{ gap: 10 }}>
          {editable ? (
            <>
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(200px, 1fr))", gap: 10 }}>
                <label className="form-stack" style={{ gap: 4 }}>
                  <span className="muted" style={{ fontSize: 12 }}>E2E 目标仓库（存放 e2e/ 资产）</span>
                  <select
                    value={e2e.target_repo_id ?? ""}
                    onChange={(event) => patchE2e({ ...e2e, target_repo_id: event.target.value || null })}
                  >
                    <option value="" disabled>请选择存放 E2E 用例的仓库</option>
                    {writableRepos.map((rid) => (
                      <option key={rid} value={rid}>
                        {rid}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="form-stack" style={{ gap: 4 }}>
                  <span className="muted" style={{ fontSize: 12 }}>回归标签（逗号分隔，可选）</span>
                  <input
                    type="text"
                    value={e2e.regression_tags.join(", ")}
                    placeholder="p0, smoke"
                    onChange={(event) =>
                      patchE2e({
                        ...e2e,
                        regression_tags: event.target.value
                          .split(",")
                          .map((s) => s.trim())
                          .filter(Boolean),
                      })
                    }
                  />
                </label>

                <label className="form-stack" style={{ gap: 4 }}>
                  <span className="muted" style={{ fontSize: 12 }}>执行备注（可选）</span>
                  <input
                    type="text"
                    value={e2e.notes}
                    placeholder="例如：依赖订单退款测试账号"
                    onChange={(event) => patchE2e({ ...e2e, notes: event.target.value })}
                  />
                </label>
              </div>

              <div className="form-stack" style={{ gap: 8 }}>
                <div className="section-heading" style={{ justifyContent: "space-between", alignItems: "center" }}>
                  <span className="muted" style={{ fontSize: 12.5 }}>
                    Agent 生成 / 人工调整的 E2E 验收用例（{e2e.cases.length} 条）
                  </span>
                  <button type="button" className="secondary compact" onClick={addCase}>
                    + 添加 E2E 用例
                  </button>
                </div>

                {e2e.cases.map((c, idx) => (
                  <div
                    key={idx}
                    className="spec-card form-stack"
                    style={{ gap: 8, padding: "10px 12px" }}
                  >
                    <div style={{ display: "grid", gridTemplateColumns: "130px 100px 100px 1fr auto", gap: 8, alignItems: "center" }}>
                      <input
                        aria-label="用例 ID"
                        value={c.case_id}
                        placeholder={`${idPrefix}-E2E-001`}
                        onChange={(e) => updateCase(idx, { case_id: e.target.value })}
                      />
                      <select
                        aria-label="维护动作"
                        value={c.action}
                        onChange={(e) =>
                          updateCase(idx, { action: e.target.value as "create" | "update" | "reuse" })
                        }
                      >
                        <option value="create">新建 (create)</option>
                        <option value="update">更新 (update)</option>
                        <option value="reuse">复用 (reuse)</option>
                      </select>
                      <select
                        aria-label="用例类型"
                        value={c.kind}
                        onChange={(e) =>
                          updateCase(idx, { kind: e.target.value as "web_ui" | "api_flow" })
                        }
                      >
                        <option value="web_ui">Web UI</option>
                        <option value="api_flow">API Flow</option>
                      </select>
                      <input
                        aria-label="目标文件路径"
                        value={c.target_path}
                        placeholder={`e2e/specs/requirements/${reqSlug}.spec.yaml`}
                        onChange={(e) => updateCase(idx, { target_path: e.target.value })}
                      />
                      <div className="inline-actions" style={{ gap: 8 }}>
                        <label style={{ display: "inline-flex", alignItems: "center", gap: 4, fontSize: 12, cursor: "pointer" }}>
                          <input
                            type="checkbox"
                            checked={c.required}
                            onChange={(e) => updateCase(idx, { required: e.target.checked })}
                          />
                          <span>必跑</span>
                        </label>
                        <button
                          type="button"
                          className="ghost compact"
                          onClick={() => removeCase(idx)}
                          title="删除此用例"
                        >
                          删除
                        </button>
                      </div>
                    </div>

                    <div style={{ display: "grid", gridTemplateColumns: "2fr 1fr", gap: 8 }}>
                      <input
                        aria-label="验收摘要"
                        value={c.summary}
                        placeholder="描述该 E2E 用例验证的完整业务场景与断言…"
                        onChange={(e) => updateCase(idx, { summary: e.target.value })}
                      />
                      <input
                        aria-label="关联 AC（逗号分隔）"
                        value={c.ac_ids.join(", ")}
                        placeholder={allAcIds.length ? `可选 AC：${allAcIds.slice(0, 3).join(", ")}` : "AC-1"}
                        onChange={(e) =>
                          updateCase(idx, {
                            ac_ids: e.target.value
                              .split(",")
                              .map((s) => s.trim())
                              .filter(Boolean),
                          })
                        }
                      />
                    </div>
                  </div>
                ))}
              </div>
            </>
          ) : (
            <div className="form-stack" style={{ gap: 6 }}>
              {e2e.cases.map((c) => (
                <div
                  key={c.case_id}
                  className="spec-card"
                  style={{ padding: "8px 12px", display: "flex", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}
                >
                  <div>
                    <strong><code>{c.case_id}</code></strong> · {c.summary}{" "}
                    <span className="muted" style={{ fontSize: 12 }}>
                      ({c.action} · {c.kind} · <code>{c.target_path}</code>
                      {c.ac_ids.length > 0 ? ` · ${c.ac_ids.join(", ")}` : ""})
                    </span>
                  </div>
                  <span className={`badge ${c.required ? "active" : ""}`}>
                    {c.required ? "必跑" : "可选"}
                  </span>
                </div>
              ))}
              {e2e.notes && (
                <p className="muted" style={{ margin: 0, fontSize: 12.5 }}>
                  备注：{e2e.notes}
                </p>
              )}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
