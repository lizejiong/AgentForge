import { useState } from "react";
import {
  type Acceptance,
  type DeliveryPlan,
  type IntegrationPreset,
  type RequirementRecord,
} from "../api/requirements";
import { CopyChip } from "../components/CopyChip";
import { Drawer } from "../components/Drawer";
import {
  IconAlert,
  IconCheck,
  IconCheckCircle,
  IconCode,
  IconFileText,
  IconGitBranch,
  IconListChecks,
  IconPlus,
  IconRefresh,
  IconShield,
} from "../components/Icons";
import { MarkdownContent } from "../components/MarkdownContent";

type SpecTab = "acceptance" | "repos" | "contracts" | "clarifications" | "sources" | "json";
type EditTarget =
  | { kind: "req"; index: number }
  | { kind: "ac"; index: number }
  | { kind: "repo"; index: number }
  | { kind: "dep"; index: number }
  | { kind: "contract"; index: number }
  | { kind: "clarify"; index: number };

const MARKDOWN_EXT = /\.(md|txt)$/i;

export function emptyPlanFor(record: RequirementRecord): DeliveryPlan {
  const firstRef = record.sources.flatMap((s) => s.blocks)[0]?.ref ?? "S1#L1-L1";
  const repos = record.candidates.map((c) => ({
    repo_id: c.repo_id,
    role: (c.role === "reference" ? "reference" : "write") as "write" | "reference",
    scope: c.description || `实现 ${record.title} 在 ${c.repo_id} 中的改动`,
  }));
  const firstWrite = repos.find((r) => r.role === "write")?.repo_id ?? repos[0]?.repo_id ?? "repo";
  return {
    repositories: repos,
    requirements: [{ id: "REQ-001", description: record.title, source_refs: [firstRef] }],
    acceptance: [
      {
        id: "AC-001",
        description: `${firstWrite} 满足 ${record.title}`,
        req_ids: ["REQ-001"],
        source_refs: [firstRef],
        repo_ids: [firstWrite],
        scope: "repository",
        required: true,
        command: "",
      },
    ],
    contracts: [],
    dependencies: [],
    clarifications: [],
  };
}

function toggleInList(list: string[], value: string): string[] {
  return list.includes(value) ? list.filter((item) => item !== value) : [...list, value];
}

function nextUniqueId(existing: Iterable<string>, prefix: string, pad = 0): string {
  const taken = new Set(existing);
  const escaped = prefix.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const pattern = new RegExp(`^${escaped}(\\d+)$`);
  let maxNum = 0;
  for (const id of taken) {
    const match = pattern.exec(id);
    if (match) maxNum = Math.max(maxNum, Number(match[1]));
  }
  let num = maxNum + 1;
  while (true) {
    const candidate = `${prefix}${pad > 0 ? String(num).padStart(pad, "0") : num}`;
    if (!taken.has(candidate)) return candidate;
    num += 1;
  }
}

function normalizeParsedPlan(value: unknown): DeliveryPlan | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const obj = value as Record<string, unknown>;
  if (
    !Array.isArray(obj.repositories) ||
    !Array.isArray(obj.requirements) ||
    !Array.isArray(obj.acceptance)
  ) {
    return null;
  }
  const optionalArray = (field: unknown) => (field === undefined ? [] : Array.isArray(field) ? field : null);
  const contracts = optionalArray(obj.contracts);
  const dependencies = optionalArray(obj.dependencies);
  const clarifications = optionalArray(obj.clarifications);
  if (!contracts || !dependencies || !clarifications) return null;

  const isRecord = (item: unknown): item is Record<string, unknown> =>
    Boolean(item) && typeof item === "object" && !Array.isArray(item);
  const strList = (val: unknown): string[] =>
    Array.isArray(val) ? val.filter((v): v is string => typeof v === "string") : [];

  if (
    !obj.repositories.every(isRecord) ||
    !obj.requirements.every(isRecord) ||
    !obj.acceptance.every(isRecord) ||
    !contracts.every(isRecord) ||
    !dependencies.every(isRecord) ||
    !clarifications.every(isRecord)
  ) {
    return null;
  }

  return {
    repositories: obj.repositories.map((r) => ({
      repo_id: typeof r.repo_id === "string" ? r.repo_id : "",
      role: r.role === "reference" ? "reference" : "write",
      scope: typeof r.scope === "string" ? r.scope : "",
    })),
    requirements: obj.requirements.map((r) => ({
      id: typeof r.id === "string" ? r.id : "",
      description: typeof r.description === "string" ? r.description : "",
      source_refs: strList(r.source_refs),
    })),
    acceptance: obj.acceptance.map((a) => ({
      id: typeof a.id === "string" ? a.id : "",
      description: typeof a.description === "string" ? a.description : "",
      req_ids: strList(a.req_ids),
      source_refs: strList(a.source_refs),
      repo_ids: strList(a.repo_ids),
      scope: a.scope === "integration" ? "integration" : "repository",
      required: typeof a.required === "boolean" ? a.required : true,
      command: typeof a.command === "string" ? a.command : "",
    })),
    contracts: contracts.map((c) => ({
      id: typeof c.id === "string" ? c.id : "",
      repo_ids: strList(c.repo_ids),
      content: typeof c.content === "string" ? c.content : "",
    })),
    dependencies: dependencies.map((d) => ({
      producer: typeof d.producer === "string" ? d.producer : "",
      consumer: typeof d.consumer === "string" ? d.consumer : "",
      needs: d.needs === "contract" ? "contract" : "verified_commit",
      ...(typeof d.contract_id === "string" ? { contract_id: d.contract_id } : {}),
    })),
    clarifications: clarifications.map((c) => ({
      question: typeof c.question === "string" ? c.question : "",
      decision: typeof c.decision === "string" ? c.decision : "",
    })),
  };
}

interface Props {
  record: RequirementRecord;
  approved: boolean;
  plan: DeliveryPlan | null;
  integrationPresets?: IntegrationPreset[];
  dirty: boolean;
  pending: string;
  onChangePlan: (next: DeliveryPlan) => void;
  onAnalyze: () => void;
  onSaveDraft: () => void;
  onApprove: () => void;
}

export function PlanSpecSection({
  record,
  approved,
  plan,
  integrationPresets = [],
  dirty,
  pending,
  onChangePlan,
  onAnalyze,
  onSaveDraft,
  onApprove,
}: Props) {
  const [tab, setTab] = useState<SpecTab>(plan ? "acceptance" : "sources");
  const [selectedSourceId, setSelectedSourceId] = useState<string>(record.sources[0]?.source_id ?? "");
  const [editTarget, setEditTarget] = useState<EditTarget | null>(null);
  const [jsonBuffer, setJsonBuffer] = useState<string | null>(null);
  const [jsonError, setJsonError] = useState("");

  const allBlocks = record.sources.flatMap((s) => s.blocks);
  const allRefs = allBlocks.map((b) => b.ref);
  const candidateById = new Map(record.candidates.map((c) => [c.repo_id, c]));
  const editable = !approved;
  const unresolvedList = plan
    ? plan.clarifications
        .map((item, idx) => ({ item, idx }))
        .filter(({ item }) => !item.decision.trim())
    : [];
  const unresolvedCount = unresolvedList.length;
  const writableIds = plan
    ? plan.repositories.filter((r) => r.role === "write").map((r) => r.repo_id)
    : [];
  const planRepoIds = plan ? plan.repositories.map((r) => r.repo_id) : [];

  const patchPlan = (updater: (current: DeliveryPlan) => DeliveryPlan) => {
    if (!plan) return;
    setJsonBuffer(null);
    setJsonError("");
    onChangePlan(updater(plan));
  };

  const toggleJsonTab = () => {
    if (tab === "json") {
      setTab(plan ? "acceptance" : "sources");
      return;
    }
    setTab("json");
    if (plan) {
      setJsonBuffer(JSON.stringify(plan, null, 2));
      setJsonError("");
    }
  };

  const applyJsonText = (raw: string) => {
    setJsonBuffer(raw);
    try {
      const parsed = JSON.parse(raw) as unknown;
      const normalized = normalizeParsedPlan(parsed);
      if (!normalized) {
        setJsonError("交付计划 JSON 缺少必需字段（需包含 repositories、requirements、acceptance 数组）。");
        return;
      }
      setJsonError("");
      onChangePlan(normalized);
    } catch (cause) {
      setJsonError((cause as Error).message);
    }
  };

  const addRequirement = () => {
    if (!plan) return;
    const id = nextUniqueId(
      plan.requirements.map((r) => r.id),
      "REQ-",
      3,
    );
    const nextIdx = plan.requirements.length;
    patchPlan((curr) => ({
      ...curr,
      requirements: [
        ...curr.requirements,
        { id, description: "", source_refs: allRefs.slice(0, 1) },
      ],
    }));
    setEditTarget({ kind: "req", index: nextIdx });
  };

  const addAcceptance = (scope: Acceptance["scope"]) => {
    if (!plan) return;
    const id = nextUniqueId(
      plan.acceptance.map((a) => a.id),
      scope === "integration" ? "AC-FLOW-" : "AC-",
      scope === "integration" ? 0 : 3,
    );
    const nextIdx = plan.acceptance.length;
    const defaultRepos = scope === "integration" ? writableIds : writableIds.slice(0, 1);
    patchPlan((curr) => ({
      ...curr,
      acceptance: [
        ...curr.acceptance,
        {
          id,
          description: "",
          req_ids: curr.requirements.slice(0, 1).map((r) => r.id),
          source_refs: allRefs.slice(0, 1),
          repo_ids: defaultRepos.length ? defaultRepos : planRepoIds.slice(0, 1),
          scope,
          required: true,
          command: "",
        },
      ],
    }));
    setEditTarget({ kind: "ac", index: nextIdx });
  };

  const addContract = () => {
    if (!plan) return;
    const id = nextUniqueId(
      plan.contracts.map((c) => c.id),
      "contract-",
    );
    const nextIdx = plan.contracts.length;
    patchPlan((curr) => ({
      ...curr,
      contracts: [
        ...curr.contracts,
        {
          id,
          repo_ids: planRepoIds.slice(0, 2),
          content: "## 接口约定\n\n",
        },
      ],
    }));
    setEditTarget({ kind: "contract", index: nextIdx });
  };

  const addDependency = () => {
    if (!plan || writableIds.length < 2) return;
    const nextIdx = plan.dependencies.length;
    patchPlan((curr) => ({
      ...curr,
      dependencies: [
        ...curr.dependencies,
        {
          producer: writableIds[0],
          consumer: writableIds[1],
          needs: "verified_commit",
        },
      ],
    }));
    setEditTarget({ kind: "dep", index: nextIdx });
  };

  const addClarification = () => {
    if (!plan) return;
    const nextIdx = plan.clarifications.length;
    patchPlan((curr) => ({
      ...curr,
      clarifications: [...curr.clarifications, { question: "", decision: "" }],
    }));
    setTab("clarifications");
    setEditTarget({ kind: "clarify", index: nextIdx });
  };

  const addRepoToPlan = (repoId: string) => {
    const candidate = candidateById.get(repoId);
    if (!candidate || !plan) return;
    const nextIdx = plan.repositories.length;
    patchPlan((curr) => ({
      ...curr,
      repositories: [
        ...curr.repositories,
        {
          repo_id: repoId,
          role: candidate.role === "reference" ? "reference" : "write",
          scope: candidate.description || "",
        },
      ],
    }));
    setEditTarget({ kind: "repo", index: nextIdx });
  };

  const missingCandidates = plan
    ? record.candidates.filter((c) => !plan.repositories.some((r) => r.repo_id === c.repo_id))
    : [];

  const activeSource =
    record.sources.find((s) => s.source_id === selectedSourceId) ?? record.sources[0] ?? null;

  const renderEditDrawer = () => {
    if (!editable || !plan || !editTarget) return null;

    if (editTarget.kind === "req") {
      const idx = editTarget.index;
      const item = plan.requirements[idx];
      if (!item) return null;
      return (
        <Drawer
          open
          size="md"
          title={`编辑需求条目 · ${item.id || "新建"}`}
          footer={
            <>
              {plan.requirements.length > 1 ? (
                <button
                  type="button"
                  className="danger-btn"
                  onClick={() => {
                    patchPlan((curr) => ({
                      ...curr,
                      requirements: curr.requirements.filter((_, i) => i !== idx),
                    }));
                    setEditTarget(null);
                  }}
                >
                  删除需求
                </button>
              ) : (
                <span />
              )}
              <button type="button" className="primary" onClick={() => setEditTarget(null)}>
                <IconCheck size={14} />
                <span>完成</span>
              </button>
            </>
          }
          onClose={() => setEditTarget(null)}
        >
          <label className="field-label">
            <span>需求编号（REQ-*）</span>
            <input
              className="mono"
              value={item.id}
              onChange={(e) =>
                patchPlan((curr) => ({
                  ...curr,
                  requirements: curr.requirements.map((r, i) =>
                    i === idx ? { ...r, id: e.target.value } : r,
                  ),
                }))
              }
            />
          </label>
          <label className="field-label">
            <span>需求描述</span>
            <textarea
              rows={4}
              value={item.description}
              onChange={(e) =>
                patchPlan((curr) => ({
                  ...curr,
                  requirements: curr.requirements.map((r, i) =>
                    i === idx ? { ...r, description: e.target.value } : r,
                  ),
                }))
              }
            />
          </label>
          <div className="field-label">
            <span>原文引用</span>
            <div className="chip-selector">
              {allRefs.map((ref) => (
                <button
                  key={ref}
                  type="button"
                  className="mini-chip"
                  aria-pressed={item.source_refs.includes(ref)}
                  onClick={() =>
                    patchPlan((curr) => ({
                      ...curr,
                      requirements: curr.requirements.map((r, i) =>
                        i === idx ? { ...r, source_refs: toggleInList(r.source_refs, ref) } : r,
                      ),
                    }))
                  }
                >
                  {ref}
                </button>
              ))}
            </div>
          </div>
        </Drawer>
      );
    }

    if (editTarget.kind === "ac") {
      const idx = editTarget.index;
      const ac = plan.acceptance[idx];
      if (!ac) return null;
      return (
        <Drawer
          open
          size="md"
          title={`编辑验收标准 · ${ac.id || "新建"}`}
          footer={
            <>
              {plan.acceptance.length > 1 ? (
                <button
                  type="button"
                  className="danger-btn"
                  onClick={() => {
                    patchPlan((curr) => ({
                      ...curr,
                      acceptance: curr.acceptance.filter((_, i) => i !== idx),
                    }));
                    setEditTarget(null);
                  }}
                >
                  删除验收项
                </button>
              ) : (
                <span />
              )}
              <button type="button" className="primary" onClick={() => setEditTarget(null)}>
                <IconCheck size={14} />
                <span>完成</span>
              </button>
            </>
          }
          onClose={() => setEditTarget(null)}
        >
          <div className="req-input-grid">
            <label className="field-label">
              <span>验收编号（AC-*）</span>
              <input
                className="mono"
                value={ac.id}
                onChange={(e) =>
                  patchPlan((curr) => ({
                    ...curr,
                    acceptance: curr.acceptance.map((a, i) =>
                      i === idx ? { ...a, id: e.target.value } : a,
                    ),
                  }))
                }
              />
            </label>
            <label className="field-label">
              <span>验收范围</span>
              <select
                value={ac.scope}
                onChange={(e) =>
                  patchPlan((curr) => ({
                    ...curr,
                    acceptance: curr.acceptance.map((a, i) =>
                      i === idx
                        ? {
                            ...a,
                            scope: e.target.value as Acceptance["scope"],
                            repo_ids: e.target.value === "repository" ? a.repo_ids.slice(0, 1) : a.repo_ids,
                          }
                        : a,
                    ),
                  }))
                }
              >
                <option value="repository">仓内验收</option>
                <option value="integration">跨仓联调</option>
              </select>
            </label>
            <label className="field-label">
              <span>是否必选</span>
              <select
                value={ac.required ? "required" : "optional"}
                onChange={(e) =>
                  patchPlan((curr) => ({
                    ...curr,
                    acceptance: curr.acceptance.map((a, i) =>
                      i === idx ? { ...a, required: e.target.value === "required" } : a,
                    ),
                  }))
                }
              >
                <option value="required">必选</option>
                <option value="optional">可选</option>
              </select>
            </label>
          </div>
          <label className="field-label">
            <span>验收标准描述</span>
            <textarea
              rows={3}
              value={ac.description}
              onChange={(e) =>
                patchPlan((curr) => ({
                  ...curr,
                  acceptance: curr.acceptance.map((a, i) =>
                    i === idx ? { ...a, description: e.target.value } : a,
                  ),
                }))
              }
            />
          </label>
          <div className="field-label">
            <span>涉及仓库</span>
            <div className="chip-selector">
              {planRepoIds.map((repoId) => (
                <button
                  key={repoId}
                  type="button"
                  className="mini-chip"
                  aria-pressed={ac.repo_ids.includes(repoId)}
                  onClick={() =>
                    patchPlan((curr) => ({
                      ...curr,
                      acceptance: curr.acceptance.map((a, i) =>
                        i === idx
                          ? {
                              ...a,
                              repo_ids:
                                a.scope === "repository" ? [repoId] : toggleInList(a.repo_ids, repoId),
                            }
                          : a,
                      ),
                    }))
                  }
                >
                  {repoId}
                </button>
              ))}
            </div>
          </div>
          <div className="field-label">
            <span>关联 REQ</span>
            <div className="chip-selector">
              {plan.requirements.map((r) => (
                <button
                  key={r.id}
                  type="button"
                  className="mini-chip"
                  aria-pressed={ac.req_ids.includes(r.id)}
                  onClick={() =>
                    patchPlan((curr) => ({
                      ...curr,
                      acceptance: curr.acceptance.map((a, i) =>
                        i === idx ? { ...a, req_ids: toggleInList(a.req_ids, r.id) } : a,
                      ),
                    }))
                  }
                >
                  {r.id}
                </button>
              ))}
            </div>
          </div>
          <div className="field-label">
            <span>原文引用</span>
            <div className="chip-selector">
              {allRefs.map((ref) => (
                <button
                  key={ref}
                  type="button"
                  className="mini-chip"
                  aria-pressed={ac.source_refs.includes(ref)}
                  onClick={() =>
                    patchPlan((curr) => ({
                      ...curr,
                      acceptance: curr.acceptance.map((a, i) =>
                        i === idx ? { ...a, source_refs: toggleInList(a.source_refs, ref) } : a,
                      ),
                    }))
                  }
                >
                  {ref}
                </button>
              ))}
            </div>
          </div>
          {ac.scope === "integration" && (
            <div className="form-stack" style={{ gap: 8 }}>
              {integrationPresets.length > 0 && (
                <div className="field-label">
                  <span>套用项目联调预设</span>
                  <div className="chip-selector">
                    {integrationPresets.map((preset) => (
                      <button
                        key={preset.id}
                        type="button"
                        className="mini-chip"
                        aria-pressed={ac.command === preset.command}
                        onClick={() =>
                          patchPlan((curr) => ({
                            ...curr,
                            acceptance: curr.acceptance.map((a, i) =>
                              i === idx ? { ...a, command: preset.command } : a,
                            ),
                          }))
                        }
                        title={preset.command}
                      >
                        {preset.name}
                      </button>
                    ))}
                  </div>
                </div>
              )}
              <label className="field-label">
                <span>联调执行命令（可选；留空则由外部环境回填实测证据）</span>
                <input
                  className="mono"
                  placeholder="例如 pytest tests/integration 或 ./scripts/e2e.sh"
                  value={ac.command}
                  onChange={(e) =>
                    patchPlan((curr) => ({
                      ...curr,
                      acceptance: curr.acceptance.map((a, i) =>
                        i === idx ? { ...a, command: e.target.value } : a,
                      ),
                    }))
                  }
                />
              </label>
            </div>
          )}
        </Drawer>
      );
    }

    if (editTarget.kind === "repo") {
      const idx = editTarget.index;
      const repo = plan.repositories[idx];
      if (!repo) return null;
      const candidate = candidateById.get(repo.repo_id);
      const roleLocked = candidate && candidate.role !== "suggest";
      return (
        <Drawer
          open
          size="md"
          title={`编辑仓库范围 · ${repo.repo_id}`}
          subtitle={candidate ? `基准：${candidate.base_ref} (${candidate.base_commit_sha.slice(0, 8)})` : undefined}
          footer={
            <>
              {!roleLocked && plan.repositories.length > 1 ? (
                <button
                  type="button"
                  className="danger-btn"
                  onClick={() => {
                    patchPlan((curr) => ({
                      ...curr,
                      repositories: curr.repositories.filter((_, i) => i !== idx),
                    }));
                    setEditTarget(null);
                  }}
                >
                  移除仓库
                </button>
              ) : (
                <span />
              )}
              <button type="button" className="primary" onClick={() => setEditTarget(null)}>
                <IconCheck size={14} />
                <span>完成</span>
              </button>
            </>
          }
          onClose={() => setEditTarget(null)}
        >
          <label className="field-label">
            <span>仓库角色</span>
            {!roleLocked ? (
              <select
                value={repo.role}
                onChange={(e) =>
                  patchPlan((curr) => ({
                    ...curr,
                    repositories: curr.repositories.map((item, i) =>
                      i === idx ? { ...item, role: e.target.value as "write" | "reference" } : item,
                    ),
                  }))
                }
              >
                <option value="write">改动仓库</option>
                <option value="reference">只读参考</option>
              </select>
            ) : (
              <div>
                <span className="badge">{repo.role === "write" ? "改动仓库（建档时已锁定）" : "只读参考（建档时已锁定）"}</span>
              </div>
            )}
          </label>
          <label className="field-label">
            <span>本仓负责范围 / 分析依据</span>
            <textarea
              rows={5}
              value={repo.scope}
              onChange={(e) =>
                patchPlan((curr) => ({
                  ...curr,
                  repositories: curr.repositories.map((item, i) =>
                    i === idx ? { ...item, scope: e.target.value } : item,
                  ),
                }))
              }
            />
          </label>
        </Drawer>
      );
    }

    if (editTarget.kind === "dep") {
      const idx = editTarget.index;
      const dep = plan.dependencies[idx];
      if (!dep) return null;
      return (
        <Drawer
          open
          size="md"
          title="编辑仓间执行依赖"
          footer={
            <>
              <button
                type="button"
                className="danger-btn"
                onClick={() => {
                  patchPlan((curr) => ({
                    ...curr,
                    dependencies: curr.dependencies.filter((_, i) => i !== idx),
                  }));
                  setEditTarget(null);
                }}
              >
                删除依赖
              </button>
              <button type="button" className="primary" onClick={() => setEditTarget(null)}>
                <IconCheck size={14} />
                <span>完成</span>
              </button>
            </>
          }
          onClose={() => setEditTarget(null)}
        >
          <div className="req-input-grid">
            <label className="field-label">
              <span>上游仓库（Producer）</span>
              <select
                value={dep.producer}
                onChange={(e) =>
                  patchPlan((curr) => ({
                    ...curr,
                    dependencies: curr.dependencies.map((d, i) =>
                      i === idx ? { ...d, producer: e.target.value } : d,
                    ),
                  }))
                }
              >
                {writableIds.map((id) => (
                  <option key={id} value={id}>
                    {id}
                  </option>
                ))}
              </select>
            </label>
            <label className="field-label">
              <span>下游仓库（Consumer）</span>
              <select
                value={dep.consumer}
                onChange={(e) =>
                  patchPlan((curr) => ({
                    ...curr,
                    dependencies: curr.dependencies.map((d, i) =>
                      i === idx ? { ...d, consumer: e.target.value } : d,
                    ),
                  }))
                }
              >
                {writableIds.map((id) => (
                  <option key={id} value={id}>
                    {id}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <label className="field-label">
            <span>依赖方式</span>
            <select
              value={dep.needs}
              onChange={(e) =>
                patchPlan((curr) => ({
                  ...curr,
                  dependencies: curr.dependencies.map((d, i) =>
                    i === idx
                      ? {
                          ...d,
                          needs: e.target.value as "contract" | "verified_commit",
                          contract_id:
                            e.target.value === "contract"
                              ? d.contract_id || curr.contracts[0]?.id
                              : undefined,
                        }
                      : d,
                  ),
                }))
              }
            >
              <option value="verified_commit">等待上游受验提交后启动</option>
              <option value="contract">按冻结共享契约并行</option>
            </select>
          </label>
          {dep.needs === "contract" && (
            <label className="field-label">
              <span>关联共享契约</span>
              <select
                value={dep.contract_id ?? ""}
                onChange={(e) =>
                  patchPlan((curr) => ({
                    ...curr,
                    dependencies: curr.dependencies.map((d, i) =>
                      i === idx ? { ...d, contract_id: e.target.value || undefined } : d,
                    ),
                  }))
                }
              >
                <option value="">选择契约…</option>
                {plan.contracts.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.id}
                  </option>
                ))}
              </select>
            </label>
          )}
        </Drawer>
      );
    }

    if (editTarget.kind === "contract") {
      const idx = editTarget.index;
      const contract = plan.contracts[idx];
      if (!contract) return null;
      return (
        <Drawer
          open
          size="lg"
          title={`编辑共享契约 · ${contract.id || "新建"}`}
          footer={
            <>
              <button
                type="button"
                className="danger-btn"
                onClick={() => {
                  patchPlan((curr) => ({
                    ...curr,
                    contracts: curr.contracts.filter((_, i) => i !== idx),
                  }));
                  setEditTarget(null);
                }}
              >
                删除契约
              </button>
              <button type="button" className="primary" onClick={() => setEditTarget(null)}>
                <IconCheck size={14} />
                <span>完成</span>
              </button>
            </>
          }
          onClose={() => setEditTarget(null)}
        >
          <label className="field-label">
            <span>契约编号</span>
            <input
              className="mono"
              value={contract.id}
              onChange={(e) =>
                patchPlan((curr) => ({
                  ...curr,
                  contracts: curr.contracts.map((c, i) =>
                    i === idx ? { ...c, id: e.target.value } : c,
                  ),
                }))
              }
            />
          </label>
          <div className="field-label">
            <span>涉及仓库</span>
            <div className="chip-selector">
              {planRepoIds.map((repoId) => (
                <button
                  key={repoId}
                  type="button"
                  className="mini-chip"
                  aria-pressed={contract.repo_ids.includes(repoId)}
                  onClick={() =>
                    patchPlan((curr) => ({
                      ...curr,
                      contracts: curr.contracts.map((c, i) =>
                        i === idx ? { ...c, repo_ids: toggleInList(c.repo_ids, repoId) } : c,
                      ),
                    }))
                  }
                >
                  {repoId}
                </button>
              ))}
            </div>
          </div>
          <label className="field-label">
            <span>契约正文（Markdown）</span>
            <textarea
              rows={14}
              className="mono"
              value={contract.content}
              onChange={(e) =>
                patchPlan((curr) => ({
                  ...curr,
                  contracts: curr.contracts.map((c, i) =>
                    i === idx ? { ...c, content: e.target.value } : c,
                  ),
                }))
              }
            />
          </label>
        </Drawer>
      );
    }

    if (editTarget.kind === "clarify") {
      const idx = editTarget.index;
      const item = plan.clarifications[idx];
      if (!item) return null;
      return (
        <Drawer
          open
          size="md"
          title={`编辑澄清项 #${idx + 1}`}
          footer={
            <>
              <button
                type="button"
                className="danger-btn"
                onClick={() => {
                  patchPlan((curr) => ({
                    ...curr,
                    clarifications: curr.clarifications.filter((_, i) => i !== idx),
                  }));
                  setEditTarget(null);
                }}
              >
                删除澄清
              </button>
              <button type="button" className="primary" onClick={() => setEditTarget(null)}>
                <IconCheck size={14} />
                <span>完成</span>
              </button>
            </>
          }
          onClose={() => setEditTarget(null)}
        >
          <label className="field-label">
            <span>澄清问题</span>
            <textarea
              rows={3}
              value={item.question}
              onChange={(e) =>
                patchPlan((curr) => ({
                  ...curr,
                  clarifications: curr.clarifications.map((c, i) =>
                    i === idx ? { ...c, question: e.target.value } : c,
                  ),
                }))
              }
            />
          </label>
          <label className="field-label">
            <span>已确认决策</span>
            <textarea
              rows={5}
              placeholder="填写最终业务规则或决策…"
              value={item.decision}
              onChange={(e) =>
                patchPlan((curr) => ({
                  ...curr,
                  clarifications: curr.clarifications.map((c, i) =>
                    i === idx ? { ...c, decision: e.target.value } : c,
                  ),
                }))
              }
            />
          </label>
        </Drawer>
      );
    }

    return null;
  };

  return (
    <div className="run-stage-shell">
      {!approved && (
        <section className="panel gate-panel spec-gate-bar" aria-labelledby="spec-gate-heading">
          <div className="spec-gate-row">
            <div className="spec-gate-lead">
              <div className="gate-title">
                <IconAlert size={17} />
                <h2 id="spec-gate-heading">
                  {!plan
                    ? "待分析需求资料与目标仓库"
                    : unresolvedCount > 0
                      ? `还有 ${unresolvedCount} 项澄清待确认`
                      : "规格与交付计划已就绪，请审阅并批准"}
                </h2>
              </div>
              <p className="field-hint">
                {!plan
                  ? `将只读分析 ${record.sources.length} 份资料与 ${record.candidates.length} 个候选仓库，提取需求、验收项与共享契约。`
                  : unresolvedCount > 0
                    ? "请先填写下方待确认澄清的最终决策，完成后即可批准并启动分仓执行。"
                    : plan.clarifications.length > 0
                      ? `全部 ${plan.clarifications.length} 项澄清已有决策，可在下方标签页核对或点单条编辑。${dirty ? "（有未保存修改）" : ""}`
                      : `可在下方标签页核对需求、验收标准、仓库范围与共享契约。${dirty ? "（有未保存修改）" : ""}`}
              </p>
            </div>
            <div className="inline-actions">
              {!plan ? (
                <>
                  <button
                    type="button"
                    className="secondary"
                    disabled={Boolean(pending)}
                    onClick={() => {
                      onChangePlan(emptyPlanFor(record));
                      setTab("acceptance");
                    }}
                  >
                    手动创建计划
                  </button>
                  <button type="button" className="primary" disabled={Boolean(pending)} onClick={onAnalyze}>
                    {pending === "正在分析…" ? "正在分析…" : "分析资料与仓库"}
                  </button>
                </>
              ) : (
                <>
                  <button type="button" className="secondary" disabled={Boolean(pending)} onClick={onAnalyze}>
                    <IconRefresh size={13} />
                    <span>{pending === "正在分析…" ? "正在分析…" : "重新分析"}</span>
                  </button>
                  <button
                    type="button"
                    className="secondary"
                    disabled={Boolean(pending) || Boolean(jsonError)}
                    onClick={onSaveDraft}
                  >
                    {pending === "正在保存…" ? "正在保存…" : "保存草稿"}
                  </button>
                  <button
                    type="button"
                    className="primary"
                    disabled={Boolean(pending) || Boolean(jsonError)}
                    onClick={onApprove}
                  >
                    {pending === "正在审批…" ? "正在批准…" : "批准交付计划"}
                  </button>
                </>
              )}
            </div>
          </div>

          {plan && unresolvedList.length > 0 && (
            <div className="spec-gate-clarify-list">
              {unresolvedList.map(({ item, idx }) => (
                <div key={idx} className="clarify-quick-card">
                  <div className="clarify-quick-q">
                    <span className="badge warning">待确认</span>
                    <strong>{item.question || `澄清问题 #${idx + 1}`}</strong>
                  </div>
                  <textarea
                    rows={2}
                    placeholder="填写最终确认的业务规则或处理策略…"
                    value={item.decision}
                    onChange={(e) =>
                      patchPlan((curr) => ({
                        ...curr,
                        clarifications: curr.clarifications.map((c, i) =>
                          i === idx ? { ...c, decision: e.target.value } : c,
                        ),
                      }))
                    }
                  />
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      <section className="panel workspace-card" aria-label="规格设计工作区">
        <div className="workspace-tabs">
          <div className="tab-list" role="tablist" aria-label="规格内容切换">
            <button
              type="button"
              role="tab"
              className="workspace-tab"
              aria-selected={tab === "acceptance"}
              onClick={() => setTab("acceptance")}
            >
              <IconListChecks size={14} />
              <span>需求与验收</span>
              <span className="tab-count">{plan ? plan.acceptance.length : 0}</span>
            </button>
            <button
              type="button"
              role="tab"
              className="workspace-tab"
              aria-selected={tab === "repos"}
              onClick={() => setTab("repos")}
            >
              <IconGitBranch size={14} />
              <span>仓库与依赖</span>
              <span className="tab-count">{plan ? plan.repositories.length : record.candidates.length}</span>
            </button>
            <button
              type="button"
              role="tab"
              className="workspace-tab"
              aria-selected={tab === "contracts"}
              onClick={() => setTab("contracts")}
            >
              <IconShield size={14} />
              <span>共享契约</span>
              <span className="tab-count">{plan ? plan.contracts.length : 0}</span>
            </button>
            <button
              type="button"
              role="tab"
              className="workspace-tab"
              aria-selected={tab === "clarifications"}
              onClick={() => setTab("clarifications")}
            >
              <IconCheckCircle size={14} />
              <span>澄清决策</span>
              <span className="tab-count">{plan ? plan.clarifications.length : 0}</span>
            </button>
            <button
              type="button"
              role="tab"
              className="workspace-tab"
              aria-selected={tab === "sources"}
              onClick={() => setTab("sources")}
            >
              <IconFileText size={14} />
              <span>需求原文</span>
              <span className="tab-count">{record.sources.length}</span>
            </button>
          </div>

          {plan && (
            <div className="workspace-tab-meta">
              <button
                type="button"
                className="artifact-pill tech"
                aria-pressed={tab === "json"}
                onClick={toggleJsonTab}
              >
                <IconCode size={13} />
                <span>plan.json</span>
              </button>
            </div>
          )}
        </div>

        <div className="workspace-body">
          {tab === "acceptance" && (
            <div className="spec-pane">
              {!plan ? (
                <p className="empty-state">请先点击上方「分析资料与仓库」或「手动创建计划」生成需求与验收条目。</p>
              ) : (
                <>
                  <div className="spec-section-block">
                    <div className="section-heading">
                      <h3>需求条目（REQ · {plan.requirements.length}）</h3>
                      {editable && (
                        <button type="button" className="secondary compact" onClick={addRequirement}>
                          <IconPlus size={13} />
                          <span>添加需求</span>
                        </button>
                      )}
                    </div>

                    <div className="spec-rows">
                      {plan.requirements.map((item, idx) => (
                        <div key={`req:${idx}`} className="spec-read-row">
                          <div className="spec-read-id mono">{item.id}</div>
                          <div className="spec-read-body">
                            <p className="spec-read-text">
                              {item.description || <span className="muted">（未填写描述）</span>}
                            </p>
                            <div className="spec-read-meta mono">
                              {item.source_refs.map((ref) => (
                                <span key={ref} className="spec-ref-tag">
                                  {ref}
                                </span>
                              ))}
                            </div>
                          </div>
                          {editable && (
                            <div className="spec-read-actions">
                              <button
                                type="button"
                                className="ghost compact"
                                onClick={() => setEditTarget({ kind: "req", index: idx })}
                              >
                                编辑
                              </button>
                            </div>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>

                  <div className="spec-section-block">
                    <div className="section-heading">
                      <h3>验收标准（AC · {plan.acceptance.length}）</h3>
                      {editable && (
                        <div className="inline-actions">
                          <button
                            type="button"
                            className="secondary compact"
                            onClick={() => addAcceptance("repository")}
                          >
                            <IconPlus size={13} />
                            <span>添加仓内验收</span>
                          </button>
                          <button
                            type="button"
                            className="secondary compact"
                            onClick={() => addAcceptance("integration")}
                          >
                            <IconPlus size={13} />
                            <span>添加跨仓联调</span>
                          </button>
                        </div>
                      )}
                    </div>

                    <div className="spec-rows">
                      {plan.acceptance.map((ac, idx) => (
                        <div key={`ac:${idx}`} className="spec-read-row">
                          <div className="spec-read-id mono">{ac.id}</div>
                          <div className="spec-read-body">
                            <p className="spec-read-text">
                              {ac.description || <span className="muted">（未填写描述）</span>}
                            </p>
                            <div className="spec-read-meta">
                              <span className={`meta-tag ${ac.scope === "integration" ? "accent" : ""}`}>
                                {ac.scope === "integration" ? "跨仓联调" : "仓内验收"}
                              </span>
                              <span className="meta-tag">{ac.required ? "必选" : "可选"}</span>
                              <span className="muted">仓库：{ac.repo_ids.join(" / ")}</span>
                              <span className="muted mono">关联：{ac.req_ids.join(", ")}</span>
                              {ac.source_refs.map((ref) => (
                                <span key={ref} className="spec-ref-tag mono">
                                  {ref}
                                </span>
                              ))}
                            </div>
                            {ac.command && <pre className="req-source mono">{ac.command}</pre>}
                          </div>
                          {editable && (
                            <div className="spec-read-actions">
                              <button
                                type="button"
                                className="ghost compact"
                                onClick={() => setEditTarget({ kind: "ac", index: idx })}
                              >
                                编辑
                              </button>
                            </div>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                </>
              )}
            </div>
          )}

          {tab === "repos" && (
            <div className="spec-pane">
              <div className="spec-section-block">
                <div className="section-heading">
                  <h3>目标仓库与基准提交</h3>
                  {editable && missingCandidates.length > 0 && (
                    <div className="inline-actions">
                      {missingCandidates.map((c) => (
                        <button
                          key={c.repo_id}
                          type="button"
                          className="secondary compact"
                          onClick={() => addRepoToPlan(c.repo_id)}
                        >
                          <IconPlus size={12} />
                          <span>加入 {c.repo_id}</span>
                        </button>
                      ))}
                    </div>
                  )}
                </div>

                {!plan ? (
                  <div className="spec-rows">
                    {record.candidates.map((repo) => (
                      <div key={repo.repo_id} className="spec-read-row">
                        <div className="spec-read-id">
                          <strong>{repo.repo_id}</strong>
                        </div>
                        <div className="spec-read-body">
                          <div className="spec-read-meta">
                            <span className="meta-tag">
                              {repo.role === "write" ? "改动仓库" : repo.role === "reference" ? "只读参考" : "由分析建议"}
                            </span>
                            <span className="muted">{repo.base_ref}</span>
                            <CopyChip text={repo.base_commit_sha} display={repo.base_commit_sha.slice(0, 8)} />
                          </div>
                          {repo.description && <p className="spec-read-text muted">{repo.description}</p>}
                        </div>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="spec-rows">
                    {plan.repositories.map((repo, idx) => {
                      const candidate = candidateById.get(repo.repo_id);
                      return (
                        <div key={repo.repo_id} className="spec-read-row">
                          <div className="spec-read-id">
                            <strong>{repo.repo_id}</strong>
                          </div>
                          <div className="spec-read-body">
                            <div className="spec-read-meta">
                              <span className={`meta-tag ${repo.role === "write" ? "accent" : ""}`}>
                                {repo.role === "write" ? "改动仓库" : "只读参考"}
                              </span>
                              {candidate && (
                                <>
                                  <span className="muted">{candidate.base_ref}</span>
                                  <CopyChip
                                    text={candidate.base_commit_sha}
                                    display={candidate.base_commit_sha.slice(0, 8)}
                                  />
                                </>
                              )}
                            </div>
                            <p className="spec-read-text">{repo.scope}</p>
                          </div>
                          {editable && (
                            <div className="spec-read-actions">
                              <button
                                type="button"
                                className="ghost compact"
                                onClick={() => setEditTarget({ kind: "repo", index: idx })}
                              >
                                编辑
                              </button>
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>

              {plan && (
                <div className="spec-section-block">
                  <div className="section-heading">
                    <h3>仓间执行依赖（{plan.dependencies.length}）</h3>
                    {editable && writableIds.length >= 2 && (
                      <button type="button" className="secondary compact" onClick={addDependency}>
                        <IconPlus size={13} />
                        <span>添加依赖</span>
                      </button>
                    )}
                  </div>
                  {plan.dependencies.length === 0 ? (
                    <p className="muted">当前各改动仓无先后依赖，可并行执行。</p>
                  ) : (
                    <div className="spec-rows">
                      {plan.dependencies.map((dep, idx) => (
                        <div key={`dep:${idx}`} className="spec-read-row">
                          <div className="spec-read-id mono">{dep.consumer}</div>
                          <div className="spec-read-body">
                            <p className="spec-read-text">
                              依赖 <strong>{dep.producer}</strong> 的
                              {dep.needs === "contract"
                                ? ` 冻结共享契约（${dep.contract_id ?? "未指定"}）`
                                : " 有效受验提交（等待上游完成后启动）"}
                            </p>
                          </div>
                          {editable && (
                            <div className="spec-read-actions">
                              <button
                                type="button"
                                className="ghost compact"
                                onClick={() => setEditTarget({ kind: "dep", index: idx })}
                              >
                                编辑
                              </button>
                            </div>
                          )}
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          {tab === "contracts" && (
            <div className="spec-pane">
              <div className="section-heading">
                <h3>跨仓共享契约（{plan ? plan.contracts.length : 0}）</h3>
                {editable && plan && (
                  <button type="button" className="secondary compact" onClick={addContract}>
                    <IconPlus size={13} />
                    <span>添加共享契约</span>
                  </button>
                )}
              </div>
              {!plan || plan.contracts.length === 0 ? (
                <p className="empty-state">当前计划未定义跨仓共享契约。</p>
              ) : (
                <div className="spec-list">
                  {plan.contracts.map((contract, idx) => (
                    <article key={`contract:${idx}`} className="spec-card">
                      <div className="spec-card-head">
                        <div className="inline-actions">
                          <strong className="mono">{contract.id}</strong>
                          <span className="muted">涉及仓库：{contract.repo_ids.join(" / ")}</span>
                        </div>
                        {editable && (
                          <button
                            type="button"
                            className="ghost compact"
                            onClick={() => setEditTarget({ kind: "contract", index: idx })}
                          >
                            编辑
                          </button>
                        )}
                      </div>
                      <MarkdownContent content={contract.content} />
                    </article>
                  ))}
                </div>
              )}
            </div>
          )}

          {tab === "clarifications" && (
            <div className="spec-pane">
              <div className="section-heading">
                <h3>澄清与规则确认（{plan ? plan.clarifications.length : 0}）</h3>
                {editable && plan && (
                  <button type="button" className="secondary compact" onClick={addClarification}>
                    <IconPlus size={13} />
                    <span>添加澄清</span>
                  </button>
                )}
              </div>
              {!plan || plan.clarifications.length === 0 ? (
                <p className="empty-state">当前计划没有待确认或已记录的澄清项。</p>
              ) : (
                <div className="spec-rows">
                  {plan.clarifications.map((item, idx) => {
                    const resolved = Boolean(item.decision.trim());
                    return (
                      <div key={`clarify:${idx}`} className="spec-read-row">
                        <div className="spec-read-id">
                          <span className={`badge ${resolved ? "good" : "warning"}`}>
                            {resolved ? "已确认" : "待确认"}
                          </span>
                        </div>
                        <div className="spec-read-body">
                          <strong className="clarify-question">{item.question || `澄清 #${idx + 1}`}</strong>
                          <p className="spec-read-text">
                            {resolved ? item.decision : <span className="muted">尚未填写最终决策</span>}
                          </p>
                        </div>
                        {editable && (
                          <div className="spec-read-actions">
                            <button
                              type="button"
                              className="ghost compact"
                              onClick={() => setEditTarget({ kind: "clarify", index: idx })}
                            >
                              编辑
                            </button>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}

          {tab === "sources" && (
            <div className="spec-pane">
              {record.sources.length > 1 && (
                <div className="artifact-bar">
                  <div className="artifact-strip" role="group" aria-label="切换需求原文">
                    {record.sources.map((source) => (
                      <button
                        key={source.source_id}
                        type="button"
                        className="artifact-pill"
                        aria-pressed={activeSource?.source_id === source.source_id}
                        onClick={() => setSelectedSourceId(source.source_id)}
                      >
                        <IconFileText size={13} />
                        <span>
                          {source.source_id} · {source.name}
                        </span>
                      </button>
                    ))}
                  </div>
                </div>
              )}

              {activeSource && (
                <article className="spec-source-doc">
                  <div className="artifact-doc-header">
                    <div className="artifact-doc-title">
                      <h3>{activeSource.name}</h3>
                      <CopyChip text={activeSource.source_id} />
                      <CopyChip
                        text={activeSource.sha256}
                        display={`sha256:${activeSource.sha256.slice(0, 8)}`}
                      />
                      {record.primary_source_id === activeSource.source_id && (
                        <span className="badge good">已批准主文档</span>
                      )}
                    </div>
                    <span className="muted">{activeSource.blocks.length} 个正文块</span>
                  </div>
                  {activeSource.notes.map((note, idx) => (
                    <p key={idx} className="notice warning">
                      {note}
                    </p>
                  ))}
                  {activeSource.blocks.length === 0 ? (
                    <p className="empty-state">该附件未提取出纯文本块。</p>
                  ) : (
                    <div className="spec-source-blocks">
                      {activeSource.blocks.map((block) => (
                        <div key={block.ref} className="spec-source-block">
                          <div className="spec-source-ref">
                            <CopyChip text={block.ref} label={`复制原文引用 ${block.ref}`} />
                          </div>
                          {MARKDOWN_EXT.test(activeSource.name) ? (
                            <MarkdownContent content={block.text} />
                          ) : (
                            <pre className="req-source">{block.text}</pre>
                          )}
                        </div>
                      ))}
                    </div>
                  )}
                </article>
              )}
            </div>
          )}

          {tab === "json" && plan && (
            <div className="spec-pane">
              <div className="section-heading">
                <h3>交付计划源码（plan.json）</h3>
                <span className="field-hint">
                  {editable ? "直接修改 JSON 会与逐项视图实时同步。" : "计划已批准冻结，仅只读展示。"}
                </span>
              </div>
              {jsonError && (
                <p className="notice danger" role="alert">
                  JSON 校验失败：{jsonError}
                </p>
              )}
              {editable ? (
                <textarea
                  className="mono artifact-editor"
                  rows={18}
                  spellCheck={false}
                  value={jsonBuffer ?? JSON.stringify(plan, null, 2)}
                  onChange={(e) => applyJsonText(e.target.value)}
                />
              ) : (
                <pre className="code artifact-code">{JSON.stringify(plan, null, 2)}</pre>
              )}
            </div>
          )}
        </div>
      </section>

      {renderEditDrawer()}
    </div>
  );
}
