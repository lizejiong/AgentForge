import { useEffect, useMemo, useRef, useState, type ClipboardEvent, type FormEvent } from "react";
import { api, type DoctorSnapshot } from "../api/client";
import {
  requirementsApi,
  type BusinessProject,
  type CandidateRequest,
  type CandidateRole,
  type IntegrationPreset,
  type RepoCommandReadiness,
  type Repository,
  type RequirementEntryMode,
  type RequirementInfo,
  type RequirementLifecycleStatus,
  type RequirementRequest,
} from "../api/requirements";
import { Drawer } from "../components/Drawer";
import { RolesConfigDrawer } from "../components/RolesConfigDrawer";
import { appendUniqueFiles, extractPastedImages } from "../components/ImageAttachmentBar";
import {
  IconCheck,
  IconChevronDown,
  IconChevronRight,
  IconClose,
  IconFileText,
  IconGitBranch,
  IconPlus,
  IconRefresh,
  IconSearch,
} from "../components/Icons";
import {
  formatDateTime,
  stages,
  statusInfo,
  type Tone,
} from "../run/model";

type PanelMode = "list" | "new" | "projects" | "roles";
type FilterKey = "all" | "active" | "waiting" | "completed";

const shortStageLabel = {
  stage1: "规格",
  stage2: "实现",
  stage3: "验收",
} as const;

const REQUIREMENT_MODES: {
  value: RequirementEntryMode;
  label: string;
  desc: string;
  hint: string;
}[] = [
  {
    value: "standard",
    label: "标准交付",
    desc: "只读分析资料（含截图）与代码，输出统一企业标准 PRD 并审批后再实现验收",
    hint: "创建后进入「规格设计」：整理输出统一标准 PRD，审批冻结后再启动各仓隔离实现。",
  },
  {
    value: "lite",
    label: "快速交付",
    desc: "跳过统一 PRD 审批，快速澄清后直接拆任务实现与验收",
    hint: "创建后跳过需求级 PRD 审批并立即启动各仓实现与验收。",
  },
  {
    value: "verify",
    label: "独立验收",
    desc: "跳过实现，直接对指定分支变更做代码审查、补测与验收",
    hint: "创建后直接进入「审查与验收」，对各仓目标提交与基准对照审查测试。",
  },
];

const requirementModeLabel: Record<RequirementEntryMode, string> = {
  standard: "标准交付",
  lite: "快速交付",
  verify: "独立验收",
};

const reqBadgeInfo: Record<RequirementLifecycleStatus, { label: string; tone: Tone }> = {
  draft: { label: "规格草稿", tone: "neutral" },
  ready: { label: "待执行", tone: "neutral" },
  running: { label: "执行中", tone: "active" },
  waiting: { label: "等待人工处理", tone: "warning" },
  blocked: { label: "待处理", tone: "danger" },
  integration: { label: "待联调", tone: "warning" },
  retest: { label: "待复验", tone: "warning" },
  accepted: { label: "已验收", tone: "good" },
};

function requirementBucket(status: RequirementLifecycleStatus): Exclude<FilterKey, "all"> {
  if (status === "running") return "active";
  if (status === "accepted") return "completed";
  return "waiting";
}

function emptyProject(): BusinessProject {
  return {
    project_id: "",
    name: "",
    repositories: [{ repo_id: "", path: "", base_ref: "HEAD", description: "" }],
    integration_presets: [],
  };
}

function ProjectManager({
  projects,
  repoReadiness,
  onSaved,
  onCreateRequirement,
  onClose,
}: {
  projects: BusinessProject[];
  repoReadiness: Record<string, RepoCommandReadiness>;
  onSaved: (project: BusinessProject) => Promise<void> | void;
  onCreateRequirement: (projectId: string) => void;
  onClose: () => void;
}) {
  const [editing, setEditing] = useState<{ isExisting: boolean; draft: BusinessProject } | null>(null);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);

  const totalRepos = projects.reduce((sum, p) => sum + p.repositories.length, 0);

  const startCreate = () => {
    setError("");
    setEditing({ isExisting: false, draft: emptyProject() });
  };

  const startEdit = (project: BusinessProject) => {
    setError("");
    setEditing({
      isExisting: true,
      draft: {
        ...project,
        repositories: project.repositories.map((r) => ({ ...r })),
        integration_presets: (project.integration_presets ?? []).map((p) => ({
          ...p,
          repo_ids: [...p.repo_ids],
        })),
      },
    });
  };

  const patchDraft = (updater: (current: BusinessProject) => BusinessProject) => {
    setEditing((state) => (state ? { ...state, draft: updater(state.draft) } : state));
  };

  const updateRepo = (index: number, field: keyof Repository, value: string) => {
    patchDraft((project) => ({
      ...project,
      repositories: project.repositories.map((repo, i) =>
        i === index ? { ...repo, [field]: value } : repo,
      ),
    }));
  };

  const updatePreset = (index: number, patch: Partial<IntegrationPreset>) => {
    patchDraft((project) => ({
      ...project,
      integration_presets: (project.integration_presets ?? []).map((preset, i) =>
        i === index ? { ...preset, ...patch } : preset,
      ),
    }));
  };

  const addPreset = () => {
    patchDraft((project) => {
      const current = project.integration_presets ?? [];
      const taken = new Set(current.map((p) => p.id));
      let n = current.length + 1;
      while (taken.has(`e2e-${n}`)) n += 1;
      return {
        ...project,
        integration_presets: [
          ...current,
          {
            id: `e2e-${n}`,
            name: "",
            command: "",
            repo_ids: project.repositories.map((r) => r.repo_id).filter(Boolean),
            description: "",
          },
        ],
      };
    });
  };

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!editing) return;
    setError("");
    setSaving(true);
    try {
      const saved = await requirementsApi.saveProject(editing.draft);
      await onSaved(saved);
      setEditing(null);
    } catch (cause) {
      setError(String((cause as Error).message));
    } finally {
      setSaving(false);
    }
  }

  async function importCurrentWorkspace() {
    setError("");
    setSaving(true);
    try {
      const { project } = await requirementsApi.ensureDefaultProject();
      await onSaved(project);
    } catch (cause) {
      setError(String((cause as Error).message));
    } finally {
      setSaving(false);
    }
  }

  if (!editing) {
    return (
      <Drawer
        open
        size="lg"
        title="项目与仓库"
        subtitle={
          projects.length > 0
            ? `已登记 ${projects.length} 个业务项目 · 共 ${totalRepos} 个 Git 仓库`
            : "尚未登记业务项目。可一键导入当前工作区，或手动新建项目。"
        }
        headerExtra={
          <>
            <button
              type="button"
              className="secondary compact"
              disabled={saving}
              onClick={importCurrentWorkspace}
            >
              导入当前工作区
            </button>
            <button type="button" className="primary compact" onClick={startCreate}>
              <IconPlus size={13} />
              <span>新建项目</span>
            </button>
          </>
        }
        onClose={onClose}
      >
        {error && (
          <p className="notice danger" role="alert">
            {error}
          </p>
        )}

        <div className="project-overview-list" style={{ marginTop: 0 }}>
          {projects.length === 0 ? (
            <p className="empty-state">暂无已登记的项目。点击右上角「导入当前工作区」或「新建项目」开始配置。</p>
          ) : (
            projects.map((project) => {
              const presets = project.integration_presets ?? [];
              return (
                <article key={project.project_id} className="project-card">
                  <div className="project-card-head">
                    <div className="inline-actions">
                      <strong>{project.name}</strong>
                      <code className="muted">{project.project_id}</code>
                      <span className="badge active">{project.repositories.length} 个仓库</span>
                      {presets.length > 0 && (
                        <span className="badge">{presets.length} 个联调预设</span>
                      )}
                    </div>
                    <div className="inline-actions">
                      <button
                        type="button"
                        className="secondary compact"
                        onClick={() => startEdit(project)}
                      >
                        编辑
                      </button>
                      <button
                        type="button"
                        className="primary compact"
                        onClick={() => onCreateRequirement(project.project_id)}
                      >
                        以此新建需求
                      </button>
                    </div>
                  </div>

                  <div className="project-repo-list">
                    {project.repositories.map((repo) => {
                      const readiness = repoReadiness[`${project.project_id}:${repo.repo_id}`];
                      return (
                        <div key={repo.repo_id} className="project-repo-row">
                          <div className="project-repo-main">
                            <div className="inline-actions" style={{ gap: 6 }}>
                              <strong>{repo.repo_id}</strong>
                              <span className="meta-tag mono">
                                <IconGitBranch size={11} /> {repo.base_ref}
                              </span>
                              {readiness?.profile && (
                                <span className="meta-tag">{readiness.profile}</span>
                              )}
                            </div>
                            {repo.description && <span className="muted">{repo.description}</span>}
                            <code className="project-repo-path muted" title={repo.path}>
                              {repo.path}
                            </code>
                          </div>
                          <div className="project-repo-status">
                            {readiness ? (
                              readiness.ready ? (
                                <span className="repo-cmd-hint mono" title={readiness.test ?? undefined}>
                                  测试：{readiness.test}
                                </span>
                              ) : (
                                <span className="repo-cmd-warn">{readiness.warning}</span>
                              )
                            ) : (
                              <span className="muted">待检测</span>
                            )}
                          </div>
                        </div>
                      );
                    })}
                  </div>

                  {presets.length > 0 && (
                    <div className="project-presets-bar">
                      <span className="muted">联调预设：</span>
                      {presets.map((preset) => (
                        <span key={preset.id} className="spec-ref-tag" title={preset.command}>
                          {preset.name}
                        </span>
                      ))}
                    </div>
                  )}
                </article>
              );
            })
          )}
        </div>
      </Drawer>
    );
  }

  const { draft, isExisting } = editing;

  return (
    <Drawer
      open
      size="lg"
      title={isExisting ? `编辑项目 · ${draft.name || draft.project_id}` : "新建业务项目"}
      subtitle="配置项目下的本地 Git 仓库及可选的跨仓联调命令预设。"
      headerExtra={
        <button type="button" className="secondary compact" onClick={() => setEditing(null)}>
          返回项目列表
        </button>
      }
      footer={
        <>
          <span className="field-hint">保存后返回项目总览并刷新测试入口状态。</span>
          <div className="inline-actions">
            <button type="button" className="secondary" onClick={() => setEditing(null)}>
              取消
            </button>
            <button type="submit" form="project-edit-form" className="primary" disabled={saving}>
              {saving ? "正在保存…" : "保存项目"}
            </button>
          </div>
        </>
      }
      onClose={onClose}
    >
      <form id="project-edit-form" className="form-stack" onSubmit={submit}>
        <div className="req-input-grid">
          <label className="field-label">
            <span>项目名称</span>
            <input
              required
              placeholder="例如 订单与支付域"
              value={draft.name}
              onChange={(event) => patchDraft((p) => ({ ...p, name: event.target.value }))}
            />
          </label>
          <label className="field-label">
            <span>项目标识</span>
            <input
              required
              disabled={isExisting}
              pattern="[A-Za-z0-9][A-Za-z0-9_\-]{0,63}"
              placeholder="例如 sales"
              value={draft.project_id}
              onChange={(event) => patchDraft((p) => ({ ...p, project_id: event.target.value }))}
            />
            {isExisting && <span className="field-hint">已有项目标识不可修改</span>}
          </label>
        </div>

        <div className="section-heading">
          <h3>Git 仓库（{draft.repositories.length}）</h3>
          <button
            type="button"
            className="secondary compact"
            onClick={() =>
              patchDraft((p) => ({
                ...p,
                repositories: [
                  ...p.repositories,
                  { repo_id: "", path: "", base_ref: "HEAD", description: "" },
                ],
              }))
            }
          >
            <IconPlus size={13} />
            <span>添加仓库</span>
          </button>
        </div>

        <div className="spec-rows">
          {draft.repositories.map((repo, index) => (
            <div className="spec-edit-card" key={index}>
              <div className="spec-card-head">
                <strong>仓库 #{index + 1}{repo.repo_id ? ` · ${repo.repo_id}` : ""}</strong>
                {draft.repositories.length > 1 && (
                  <button
                    type="button"
                    className="danger-btn compact"
                    onClick={() =>
                      patchDraft((p) => ({
                        ...p,
                        repositories: p.repositories.filter((_, i) => i !== index),
                      }))
                    }
                  >
                    移除
                  </button>
                )}
              </div>
              <div className="req-input-grid">
                <label className="field-label">
                  <span>仓库标识</span>
                  <input
                    required
                    pattern="[A-Za-z0-9][A-Za-z0-9_\-]{0,63}"
                    placeholder="例如 orders"
                    value={repo.repo_id}
                    onChange={(event) => updateRepo(index, "repo_id", event.target.value)}
                  />
                </label>
                <label className="field-label">
                  <span>基准分支或提交</span>
                  <input
                    required
                    value={repo.base_ref}
                    onChange={(event) => updateRepo(index, "base_ref", event.target.value)}
                  />
                </label>
                <label className="field-label">
                  <span>本地仓库路径</span>
                  <input
                    required
                    placeholder="/path/to/repo"
                    value={repo.path}
                    onChange={(event) => updateRepo(index, "path", event.target.value)}
                  />
                </label>
                <label className="field-label">
                  <span>仓库职责说明</span>
                  <input
                    placeholder="例如 订单状态流转与退款接口"
                    value={repo.description}
                    onChange={(event) => updateRepo(index, "description", event.target.value)}
                  />
                </label>
              </div>
            </div>
          ))}
        </div>

        <div className="section-heading">
          <h3>跨仓联调命令预设（{(draft.integration_presets ?? []).length}）</h3>
          <button type="button" className="secondary compact" onClick={addPreset}>
            <IconPlus size={13} />
            <span>添加联调预设</span>
          </button>
        </div>

        {(draft.integration_presets ?? []).length > 0 && (
          <div className="spec-rows">
            {(draft.integration_presets ?? []).map((preset, index) => (
              <div className="spec-edit-card" key={index}>
                <div className="spec-card-head">
                  <strong>联调预设 #{index + 1}</strong>
                  <button
                    type="button"
                    className="danger-btn compact"
                    onClick={() =>
                      patchDraft((p) => ({
                        ...p,
                        integration_presets: (p.integration_presets ?? []).filter((_, i) => i !== index),
                      }))
                    }
                  >
                    移除
                  </button>
                </div>
                <div className="req-input-grid">
                  <label className="field-label">
                    <span>预设标识</span>
                    <input
                      required
                      pattern="[A-Za-z0-9][A-Za-z0-9_\-]{0,63}"
                      className="mono"
                      value={preset.id}
                      onChange={(event) => updatePreset(index, { id: event.target.value })}
                    />
                  </label>
                  <label className="field-label">
                    <span>预设名称</span>
                    <input
                      required
                      placeholder="例如 订单+客服退款联调"
                      value={preset.name}
                      onChange={(event) => updatePreset(index, { name: event.target.value })}
                    />
                  </label>
                </div>
                <label className="field-label">
                  <span>联调执行命令</span>
                  <input
                    required
                    className="mono"
                    placeholder="例如 python -m pytest tests/e2e_refund.py"
                    value={preset.command}
                    onChange={(event) => updatePreset(index, { command: event.target.value })}
                  />
                </label>
              </div>
            ))}
          </div>
        )}

        {error && (
          <p className="notice danger" role="alert">
            {error}
          </p>
        )}
      </form>
    </Drawer>
  );
}

function NewRequirementDrawer({
  projects,
  repoReadiness,
  initialProjectId,
  onCreatedRequirement,
  onRefreshProjects,
  onManageProjects,
  onCancel,
}: {
  projects: BusinessProject[];
  repoReadiness: Record<string, RepoCommandReadiness>;
  initialProjectId: string;
  onCreatedRequirement: (id: string) => void;
  onRefreshProjects: () => Promise<void>;
  onManageProjects: () => void;
  onCancel: () => void;
}) {
  const [entryMode, setEntryMode] = useState<RequirementEntryMode>("standard");
  const [projectId, setProjectId] = useState(
    initialProjectId || projects[0]?.project_id || "",
  );
  const [title, setTitle] = useState("");
  const [description, setDescription] = useState("");
  const [hitl, setHitl] = useState<RequirementRequest["hitl_mode"]>("standard");
  const [files, setFiles] = useState<File[]>([]);
  const [draggingFiles, setDraggingFiles] = useState(false);
  const [roles, setRoles] = useState<Record<string, CandidateRole | "excluded">>({});
  const [refs, setRefs] = useState<Record<string, string>>({});
  const [targetRefs, setTargetRefs] = useState<Record<string, string>>({});
  const [selectedPresetIds, setSelectedPresetIds] = useState<string[]>([]);
  const [saving, setSaving] = useState(false);
  const [importing, setImporting] = useState(false);
  const [error, setError] = useState("");
  const formRef = useRef<HTMLFormElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const pasteSeqRef = useRef(1);

  const isImageFile = (file: File) =>
    file.type.startsWith("image/") || /\.(png|jpe?g|webp)$/i.test(file.name);

  const imagePreviews = useMemo(
    () =>
      files.map((file) => (isImageFile(file) ? URL.createObjectURL(file) : null)),
    [files],
  );

  useEffect(() => {
    return () => {
      for (const url of imagePreviews) {
        if (url) URL.revokeObjectURL(url);
      }
    };
  }, [imagePreviews]);

  const appendFiles = (incoming: FileList | File[] | null) => {
    setFiles((prev) => appendUniqueFiles(prev, incoming));
  };

  const handlePaste = (event: ClipboardEvent) => {
    if (saving) return;
    const pastedImages = extractPastedImages(event, () => pasteSeqRef.current++, "截图");
    if (pastedImages.length > 0) {
      appendFiles(pastedImages);
    }
  };

  const removeFile = (index: number) => {
    setFiles((prev) => prev.filter((_, i) => i !== index));
  };

  const formatFileSize = (bytes: number) => {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  };

  useEffect(() => {
    formRef.current?.querySelector<HTMLElement>("input, textarea")?.focus();
  }, [projects.length]);

  useEffect(() => {
    if (!projectId && projects.length > 0) {
      setProjectId(initialProjectId || projects[0].project_id);
    }
  }, [projectId, projects, initialProjectId]);

  const project = projects.find((item) => item.project_id === projectId) ?? projects[0];
  const currentModeMeta = REQUIREMENT_MODES.find((m) => m.value === entryMode) ?? REQUIREMENT_MODES[0];
  const projectPresets = project?.integration_presets ?? [];

  const defaultRoleForRepo = (): CandidateRole => {
    if (entryMode !== "standard") return "write";
    return (project?.repositories.length ?? 0) === 1 ? "write" : "suggest";
  };

  const effectiveRoleFor = (repoId: string): CandidateRole | "excluded" => {
    const raw = roles[repoId] ?? defaultRoleForRepo();
    if (entryMode !== "standard" && raw === "suggest") return "write";
    return raw;
  };

  const togglePreset = (presetId: string) => {
    setSelectedPresetIds((prev) =>
      prev.includes(presetId) ? prev.filter((id) => id !== presetId) : [...prev, presetId],
    );
  };

  async function importCurrentWorkspace() {
    setError("");
    setImporting(true);
    try {
      const { project: ensured } = await requirementsApi.ensureDefaultProject();
      await onRefreshProjects();
      setProjectId(ensured.project_id);
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setImporting(false);
    }
  }

  async function submitRequirement(event: FormEvent) {
    event.preventDefault();
    setError("");
    if (!project) {
      setError("请先导入当前工作区或新建业务项目。");
      return;
    }
    setSaving(true);
    try {
      const candidates = project.repositories.flatMap<CandidateRequest>((repo) => {
        const role = effectiveRoleFor(repo.repo_id);
        if (role === "excluded") return [];
        if (entryMode === "verify" && role === "write") {
          const explicitBase = refs[repo.repo_id]?.trim() || "";
          const targetRef = targetRefs[repo.repo_id]?.trim() || "HEAD";
          return [
            {
              repo_id: repo.repo_id,
              role,
              ...(explicitBase ? { base_ref: explicitBase } : {}),
              target_ref: targetRef,
            },
          ];
        }
        return [
          {
            repo_id: repo.repo_id,
            role,
            base_ref: refs[repo.repo_id]?.trim() || repo.base_ref,
          },
        ];
      });

      if (!candidates.length) {
        setError("请至少选择一个目标仓库。");
        setSaving(false);
        return;
      }

      if (entryMode !== "standard" && !candidates.some((c) => c.role === "write")) {
        setError(entryMode === "verify" ? "请至少选择一个待验收仓库。" : "请至少选择一个改动仓库。");
        setSaving(false);
        return;
      }

      if (entryMode !== "verify" && !files.length && !description.trim()) {
        setError("请填写需求说明、上传文档或直接 Ctrl+V 粘贴截图。");
        setSaving(false);
        return;
      }

      const result = await requirementsApi.create(
        {
          project_id: project.project_id,
          title,
          description,
          entry_mode: entryMode,
          candidates,
          hitl_mode: hitl,
          integration_preset_ids: entryMode !== "standard" ? selectedPresetIds : [],
        },
        files,
      );
      onCreatedRequirement(result.requirement.requirement_id);
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <Drawer
      open
      size="lg"
      title="新建需求"
      subtitle="统一支持单仓与多仓项目，按场景选择交付模式并选定目标仓库即可开始。"
      footer={
        <>
          <span className="field-hint">{currentModeMeta.hint}</span>
          <div className="inline-actions">
            <button type="button" className="secondary" onClick={onCancel}>
              取消
            </button>
            <button
              type="submit"
              form="new-requirement-form"
              className="primary"
              disabled={!project || saving}
            >
              {saving
                ? entryMode === "standard"
                  ? "正在导入…"
                  : "正在启动…"
                : entryMode === "standard"
                  ? "创建需求"
                  : "创建并启动"}
            </button>
          </div>
        </>
      }
      onClose={onCancel}
    >
      {error && (
        <p className="notice danger" role="alert">
          {error}
        </p>
      )}

      {projects.length === 0 ? (
        <div className="form-stack" style={{ padding: "24px 0", alignItems: "center", textAlign: "center" }}>
          <p className="empty-state" style={{ margin: 0 }}>
            尚未登记业务项目。请先将当前工作区导入为项目，或前往项目仓库管理手动新建项目。
          </p>
          <div className="inline-actions">
            <button
              type="button"
              className="primary"
              disabled={importing}
              onClick={importCurrentWorkspace}
            >
              {importing ? "正在导入…" : "一键导入当前工作区"}
            </button>
            <button type="button" className="secondary" onClick={onManageProjects}>
              管理项目仓库
            </button>
          </div>
        </div>
      ) : (
        <form
          id="new-requirement-form"
          ref={formRef}
          className="form-stack"
          onSubmit={submitRequirement}
          onPaste={handlePaste}
        >
          <div className="field-label">
            <span>启动方式</span>
            <div className="mode-grid" role="group" aria-label="启动方式">
              {REQUIREMENT_MODES.map((m) => (
                <button
                  key={m.value}
                  type="button"
                  className="mode-option"
                  aria-pressed={entryMode === m.value}
                  onClick={() => {
                    setEntryMode(m.value);
                    setError("");
                  }}
                >
                  <strong>{m.label}</strong>
                  <span>{m.desc}</span>
                </button>
              ))}
            </div>
          </div>

          <div className="req-input-grid">
            <label className="field-label">
              <span>业务项目</span>
              <select
                required
                value={project?.project_id ?? ""}
                onChange={(event) => {
                  setProjectId(event.target.value);
                  setRoles({});
                  setRefs({});
                  setTargetRefs({});
                  setSelectedPresetIds([]);
                }}
              >
                {projects.map((item) => (
                  <option key={item.project_id} value={item.project_id}>
                    {item.name}（{item.repositories.length} 仓）
                  </option>
                ))}
              </select>
            </label>
            <label className="field-label">
              <span>{entryMode === "verify" ? "验收标题" : "需求标题"}</span>
              <input
                required
                placeholder={
                  entryMode === "verify"
                    ? "例如 验收退款接口分支变更"
                    : "例如 后台发起订单退款并更新订单状态"
                }
                value={title}
                onChange={(event) => setTitle(event.target.value)}
              />
            </label>
          </div>

          <div className="repo-pick-section">
            <div className="section-heading">
              <h3>目标仓库（{project?.repositories.length ?? 0}）</h3>
              <button type="button" className="text-button" onClick={onManageProjects}>
                管理项目仓库
              </button>
            </div>
            <div className={`repo-pick-table ${entryMode === "verify" ? "verify-mode" : ""}`.trim()}>
              <div className="repo-pick-head" aria-hidden="true">
                <span>仓库与职责</span>
                <span>仓库角色</span>
                {entryMode === "verify" ? (
                  <>
                    <span>待验收分支或提交</span>
                    <span>对照基准（留空自动）</span>
                  </>
                ) : (
                  <span>基准分支或提交</span>
                )}
              </div>
              {project?.repositories.map((repo) => {
                const roleValue = effectiveRoleFor(repo.repo_id);
                const readiness = repoReadiness[`${project.project_id}:${repo.repo_id}`];
                return (
                  <div key={repo.repo_id} className="repo-pick-row">
                    <div className="repo-pick-info">
                      <strong>{repo.repo_id}</strong>
                      {repo.description && <span className="muted">{repo.description}</span>}
                      {readiness && (
                        <span className={readiness.ready ? "repo-cmd-hint mono" : "repo-cmd-warn"}>
                          {readiness.ready
                            ? `测试入口：${readiness.test}${readiness.profile ? ` · ${readiness.profile}` : ""}`
                            : readiness.warning}
                        </span>
                      )}
                    </div>
                    <select
                      aria-label={`${repo.repo_id} 的角色`}
                      value={roleValue}
                      onChange={(event) =>
                        setRoles({ ...roles, [repo.repo_id]: event.target.value as CandidateRole | "excluded" })
                      }
                    >
                      {entryMode === "standard" && <option value="suggest">由分析建议</option>}
                      <option value="write">{entryMode === "verify" ? "待验收仓库" : "改动仓库"}</option>
                      <option value="reference">只读参考</option>
                      <option value="excluded">排除</option>
                    </select>
                    {entryMode === "verify" ? (
                      <>
                        <input
                          aria-label={`${repo.repo_id} 待验收分支或提交`}
                          disabled={roleValue !== "write"}
                          placeholder="HEAD"
                          value={roleValue === "write" ? targetRefs[repo.repo_id] ?? "HEAD" : "—"}
                          onChange={(event) =>
                            setTargetRefs({ ...targetRefs, [repo.repo_id]: event.target.value })
                          }
                        />
                        <input
                          aria-label={`${repo.repo_id} 对照基准分支或提交`}
                          disabled={roleValue === "excluded"}
                          placeholder={roleValue === "write" ? "自动推导或填 main" : repo.base_ref}
                          value={
                            roleValue === "write"
                              ? refs[repo.repo_id] ?? ""
                              : refs[repo.repo_id] ?? repo.base_ref
                          }
                          onChange={(event) => setRefs({ ...refs, [repo.repo_id]: event.target.value })}
                        />
                      </>
                    ) : (
                      <input
                        aria-label={`${repo.repo_id} 基准分支或提交`}
                        disabled={roleValue === "excluded"}
                        value={refs[repo.repo_id] ?? repo.base_ref}
                        onChange={(event) => setRefs({ ...refs, [repo.repo_id]: event.target.value })}
                      />
                    )}
                  </div>
                );
              })}
            </div>
          </div>

          {entryMode !== "standard" && projectPresets.length > 0 && (
            <div className="field-label">
              <span>跨仓联调预设（可选，仓内验收全部通过后执行）</span>
              <div className="preset-check-list">
                {projectPresets.map((preset) => (
                  <label key={preset.id} className="preset-check-pill" title={preset.command}>
                    <input
                      type="checkbox"
                      checked={selectedPresetIds.includes(preset.id)}
                      onChange={() => togglePreset(preset.id)}
                    />
                    <span>{preset.name}</span>
                  </label>
                ))}
              </div>
            </div>
          )}

          <label className="field-label">
            <span>
              {entryMode === "verify"
                ? "验收关注点或背景说明（可选，支持直接 Ctrl+V 粘贴截图）"
                : "需求说明（直接写要求、贴方案，或 Ctrl+V 直接粘贴页面截图）"}
            </span>
            <textarea
              rows={entryMode === "verify" ? 3 : 5}
              value={description}
              onChange={(event) => setDescription(event.target.value)}
              placeholder={
                entryMode === "verify"
                  ? "可选：补充本次变更的业务背景、重点排查项或风险点…"
                  : "描述想要做的改动、业务规则，或直接 Ctrl+V 粘贴截图说明“把图里 XX 改成 XX”…"
              }
            />
          </label>

          <div className="req-input-grid">
            <div className="field-label">
              <span>
                {entryMode === "verify" ? "验收参考文档或截图（可选）" : "需求文档与截图附件（可选）"}
              </span>
              <input
                ref={fileInputRef}
                type="file"
                multiple
                hidden
                accept=".md,.txt,.docx,.pdf,.yaml,.yml,.json,.proto,.sql,.mmd,.png,.jpg,.jpeg,.webp"
                onChange={(event) => {
                  appendFiles(event.target.files);
                  event.target.value = "";
                }}
              />
              <div
                className={`file-drop-zone ${draggingFiles ? "dragging" : ""}`.trim()}
                onDragOver={(event) => {
                  event.preventDefault();
                  setDraggingFiles(true);
                }}
                onDragLeave={() => setDraggingFiles(false)}
                onDrop={(event) => {
                  event.preventDefault();
                  setDraggingFiles(false);
                  appendFiles(event.dataTransfer.files);
                }}
                onClick={() => fileInputRef.current?.click()}
                role="button"
                tabIndex={0}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    fileInputRef.current?.click();
                  }
                }}
              >
                <IconPlus size={15} />
                <span>点击选择、拖拽文件，或直接 Ctrl+V 粘贴截图</span>
              </div>
              {files.length > 0 && (
                <div className="form-stack" style={{ gap: 8 }}>
                  {files.some((f) => isImageFile(f)) && (
                    <div className="upload-image-strip">
                      {files.map((file, idx) => {
                        const preview = imagePreviews[idx];
                        if (!preview) return null;
                        return (
                          <div key={`${file.name}-${file.size}-${idx}`} className="upload-image-card">
                            <img src={preview} alt={file.name} />
                            <button
                              type="button"
                              className="upload-image-remove"
                              aria-label={`移除 ${file.name}`}
                              onClick={() => removeFile(idx)}
                            >
                              <IconClose size={11} />
                            </button>
                            <span className="upload-image-name" title={file.name}>
                              {file.name}
                            </span>
                          </div>
                        );
                      })}
                    </div>
                  )}
                  {files.some((f) => !isImageFile(f)) && (
                    <ul className="upload-file-list">
                      {files.map((file, idx) => {
                        if (isImageFile(file)) return null;
                        return (
                          <li key={`${file.name}-${file.size}-${idx}`} className="upload-file-chip">
                            <IconFileText size={13} className="muted" />
                            <span className="upload-file-name" title={file.name}>
                              {file.name}
                            </span>
                            <span className="muted tabular">{formatFileSize(file.size)}</span>
                            <button
                              type="button"
                              className="upload-file-remove"
                              aria-label={`移除 ${file.name}`}
                              onClick={() => removeFile(idx)}
                            >
                              <IconClose size={12} />
                            </button>
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </div>
              )}
              <span className="field-hint">
                支持 Markdown、Word、PDF、接口定义（YAML/JSON/Proto/SQL）及 PNG/JPG/WebP 截图（AI 直接看图）。
              </span>
            </div>

            <div className="field-label">
              <span>仓内审批方式</span>
              <div className="segmented" role="group" aria-label="流转方式" style={{ justifySelf: "start" }}>
                <button type="button" aria-pressed={hitl === "standard"} onClick={() => setHitl("standard")}>
                  人工审批
                </button>
                <button type="button" aria-pressed={hitl === "auto"} onClick={() => setHitl("auto")}>
                  自动流转
                </button>
              </div>
              <span className="field-hint">
                {hitl === "standard"
                  ? "关键步骤（如任务计划、澄清问题）将暂停等待确认"
                  : "各阶段通过门禁后将自动推进至验收"}
              </span>
            </div>
          </div>
        </form>
      )}
    </Drawer>
  );
}

export function RequirementsPage({
  onSelectRequirement,
}: {
  onSelectRequirement: (id: string) => void;
}) {
  const [projects, setProjects] = useState<BusinessProject[]>([]);
  const [repoReadiness, setRepoReadiness] = useState<Record<string, RepoCommandReadiness>>({});
  const [requirements, setRequirements] = useState<RequirementInfo[] | null>(null);
  const [doctor, setDoctor] = useState<DoctorSnapshot | null>(null);
  const [doctorError, setDoctorError] = useState("");
  const [doctorVersion, setDoctorVersion] = useState(0);
  const [envOpen, setEnvOpen] = useState(false);
  const [mode, setMode] = useState<PanelMode>("list");
  const [selectedNewProjectId, setSelectedNewProjectId] = useState("");
  const [filter, setFilter] = useState<FilterKey>("all");
  const [query, setQuery] = useState("");
  const [error, setError] = useState("");
  const envSection = useRef<HTMLElement>(null);

  const reloadProjects = async () => {
    const refreshed = await requirementsApi.projects();
    setProjects(refreshed.projects);
    setRepoReadiness(refreshed.repo_readiness ?? {});
  };

  useEffect(() => {
    const abort = new AbortController();
    let loading = false;
    const refresh = async () => {
      if (loading) return;
      loading = true;
      try {
        const [projectList, requirementList] = await Promise.all([
          requirementsApi.projects(abort.signal),
          requirementsApi.list(abort.signal),
        ]);
        if (!abort.signal.aborted) {
          setProjects(projectList.projects);
          setRepoReadiness(projectList.repo_readiness ?? {});
          setRequirements(requirementList.requirements);
          setError("");
        }
      } catch (cause) {
        if (!abort.signal.aborted) setError((cause as Error).message);
      } finally {
        loading = false;
      }
    };
    void refresh();
    const timer = window.setInterval(() => void refresh(), 10000);
    return () => {
      abort.abort();
      window.clearInterval(timer);
    };
  }, []);

  useEffect(() => {
    const abort = new AbortController();
    setDoctorError("");
    api
      .getDoctor(abort.signal)
      .then((result) => {
        if (!abort.signal.aborted) setDoctor(result);
      })
      .catch((cause: Error) => {
        if (!abort.signal.aborted) setDoctorError(cause.message);
      });
    return () => abort.abort();
  }, [doctorVersion]);

  const items = useMemo(() => {
    if (requirements === null) return null;
    return [...requirements]
      .sort((a, b) => (a.created_at < b.created_at ? 1 : a.created_at > b.created_at ? -1 : 0))
      .map((req) => ({
        req,
        bucket: requirementBucket(req.status),
      }));
  }, [requirements]);

  const counts = useMemo(() => {
    const list = items ?? [];
    return {
      all: list.length,
      active: list.filter((i) => i.bucket === "active").length,
      waiting: list.filter((i) => i.bucket === "waiting").length,
      completed: list.filter((i) => i.bucket === "completed").length,
    };
  }, [items]);

  const filtered = useMemo(() => {
    if (!items) return null;
    const q = query.trim().toLowerCase();
    return items.filter(({ req, bucket }) => {
      if (filter !== "all" && bucket !== filter) return false;
      if (!q) return true;
      const haystack = [
        req.title,
        req.requirement_id,
        req.project_name,
        req.project_id,
        req.next_action,
        ...req.repo_ids,
      ];
      return haystack.filter(Boolean).join(" ").toLowerCase().includes(q);
    });
  }, [items, filter, query]);

  const readyAdapters =
    doctor?.adapters.filter((a) => a.installed && a.authenticated && a.read_only_enforced).length ?? 0;
  const totalAdapters = doctor?.adapters.length ?? 0;
  const envHealthy = Boolean(doctor?.git_ok && readyAdapters > 0);

  const openEnv = () => {
    setEnvOpen((open) => !open);
    if (!envOpen) {
      window.setTimeout(() => envSection.current?.scrollIntoView({ behavior: "smooth", block: "nearest" }), 60);
    }
  };

  return (
    <div className="overview">
      <header className="overview-hero">
        <div>
          <h1>需求工作台</h1>
          <div className="overview-subtitle">
            {doctor && (
              <span className="muted">
                当前工作区 · <strong>{doctor.project_name}</strong>
              </span>
            )}
            {doctor && (
              <button
                type="button"
                className={`env-pill ${envHealthy ? "" : "warn"}`.trim()}
                onClick={openEnv}
                title="点击展开环境预检详情"
              >
                <span className="dot" aria-hidden="true" />
                <span>{doctor.git_ok ? `Git ${doctor.orig_branch ?? "正常"}` : "Git 异常"}</span>
                <span className="muted">·</span>
                <span>
                  {readyAdapters}/{totalAdapters} Agent 就绪
                </span>
              </button>
            )}
          </div>
        </div>
        <div className="inline-actions">
          <button
            type="button"
            className="secondary"
            aria-expanded={mode === "roles"}
            onClick={() => setMode(mode === "roles" ? "list" : "roles")}
          >
            岗位配置
          </button>
          <button
            type="button"
            className="secondary"
            aria-expanded={mode === "projects"}
            onClick={() => setMode(mode === "projects" ? "list" : "projects")}
          >
            项目仓库
            {projects.length > 0
              ? ` (${projects.length} 项目 · ${projects.reduce((s, p) => s + p.repositories.length, 0)} 仓)`
              : ""}
          </button>
          <button
            type="button"
            className="primary"
            aria-expanded={mode === "new"}
            onClick={() => setMode("new")}
          >
            <IconPlus size={15} />
            <span>新建需求</span>
          </button>
        </div>
      </header>

      {error && (
        <p className="notice danger" role="alert">
          {error}
        </p>
      )}

      {mode === "roles" && (
        <RolesConfigDrawer
          projects={projects}
          onSaved={async () => {
            await reloadProjects();
            setDoctorVersion((v) => v + 1);
          }}
          onClose={() => setMode("list")}
        />
      )}

      {mode === "projects" && (
        <ProjectManager
          projects={projects}
          repoReadiness={repoReadiness}
          onSaved={reloadProjects}
          onCreateRequirement={(projectId) => {
            setSelectedNewProjectId(projectId);
            setMode("new");
          }}
          onClose={() => setMode("list")}
        />
      )}

      {mode === "new" && (
        <NewRequirementDrawer
          projects={projects}
          repoReadiness={repoReadiness}
          initialProjectId={selectedNewProjectId}
          onCreatedRequirement={onSelectRequirement}
          onRefreshProjects={reloadProjects}
          onManageProjects={() => setMode("projects")}
          onCancel={() => setMode("list")}
        />
      )}

      {items && items.length > 0 && (
        <div className="runs-toolbar">
          <div className="filter-pills" role="group" aria-label="状态筛选">
            {(
              [
                ["all", "全部", counts.all],
                ["active", "进行中", counts.active],
                ["waiting", "待处理", counts.waiting],
                ["completed", "已完成", counts.completed],
              ] as const
            )
              .filter(([key, , count]) => key === "all" || count > 0)
              .map(([key, label, count]) => (
                <button
                  key={key}
                  type="button"
                  className="filter-pill"
                  aria-pressed={filter === key}
                  onClick={() => setFilter(key)}
                >
                  <span>{label}</span>
                  <span className="count">{count}</span>
                </button>
              ))}
          </div>
          {items.length > 1 && (
            <div className="search-box">
              <IconSearch size={14} />
              <input
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder="筛选需求标题、项目、仓库或 ID…"
                aria-label="筛选需求记录"
              />
            </div>
          )}
        </div>
      )}

      <section className="panel runs-panel" aria-label="需求列表">
        {!error && items === null && <p className="empty-state">正在读取需求记录…</p>}
        {items?.length === 0 && (
          <p className="empty-state">暂无需求记录，点击右上角「新建需求」开始第一次交付。</p>
        )}
        {filtered && items && items.length > 0 && filtered.length === 0 && (
          <p className="empty-state">没有符合当前筛选条件的记录。</p>
        )}

        {filtered?.map(({ req }) => {
          const badge = reqBadgeInfo[req.status];
          const modeLabel = requirementModeLabel[req.entry_mode ?? "standard"];
          const repoSummary =
            req.repo_ids.length > 0
              ? req.repo_ids.length <= 2
                ? req.repo_ids.join(" · ")
                : `${req.repo_ids.slice(0, 2).join(" · ")} 等 ${req.repo_ids.length} 仓`
              : `${req.writable_count} 仓`;
          return (
            <button
              key={req.requirement_id}
              type="button"
              className="run-list-item"
              onClick={() => onSelectRequirement(req.requirement_id)}
            >
              <div className="run-list-main">
                <span className="run-list-title">{req.title}</span>
                <div className="run-list-meta">
                  <span>{req.project_name || req.project_id}</span>
                  <span className="meta-tag">{modeLabel}</span>
                  <span className="meta-tag">{repoSummary}</span>
                  <span className="meta-tag">v{req.version}</span>
                  {req.next_action && (
                    <span className={`next-action-tag ${badge.tone}`}>{req.next_action}</span>
                  )}
                  <span className="tabular">{formatDateTime(req.created_at)}</span>
                </div>
              </div>

              <div className="run-list-right">
                <div className="mini-stages" aria-label="三阶段进度">
                  {stages.map((st) => {
                    const stInfo = statusInfo(req.stage_states?.[st] ?? "PENDING");
                    return (
                      <span key={st} className={`mini-stage-seg ${stInfo.tone}`}>
                        <span className="dot" aria-hidden="true" />
                        <span>{shortStageLabel[st]}</span>
                      </span>
                    );
                  })}
                </div>
                <span className={`badge ${badge.tone}`}>
                  <span className="badge-dot" aria-hidden="true" />
                  {badge.label}
                </span>
              </div>

              <span className="run-list-arrow" aria-hidden="true">
                <IconChevronRight size={17} />
              </span>
            </button>
          );
        })}
      </section>

      <section className="panel" ref={envSection} aria-labelledby="env-heading">
        <div className="env-card-header">
          <button
            type="button"
            className="env-toggle-btn"
            aria-expanded={envOpen}
            onClick={() => setEnvOpen((open) => !open)}
          >
            {envOpen ? <IconChevronDown size={16} /> : <IconChevronRight size={16} />}
            <span id="env-heading">环境检查</span>
            {doctor && (
              <span className={`badge ${envHealthy ? "good" : "warning"}`}>
                <span className="badge-dot" aria-hidden="true" />
                {doctor.git_ok ? `Git 正常 · ${doctor.orig_branch ?? "HEAD"}` : "Git 待检查"}
              </span>
            )}
          </button>
          <button
            type="button"
            className="secondary compact"
            onClick={() => {
              setEnvOpen(true);
              setDoctorVersion((version) => version + 1);
            }}
          >
            <IconRefresh size={13} />
            <span>重新检查</span>
          </button>
        </div>

        {envOpen && (
          <div className="env-body">
            {doctor && !doctor.git_ok && <p className="notice warning">{doctor.git_detail}</p>}
            {doctorError && (
              <p className="notice danger" role="alert">
                {doctorError}
              </p>
            )}
            {!doctor && !doctorError && <p className="muted">正在读取预检结果…</p>}
            {doctor && (
              <div className="table-wrap" style={{ marginTop: 0 }}>
                <table>
                  <thead>
                    <tr>
                      <th>Agent</th>
                      <th>版本</th>
                      <th>认证状态</th>
                      <th>只读模式</th>
                      <th>结构化输出</th>
                      <th>会话续聊</th>
                      <th>实时进度</th>
                    </tr>
                  </thead>
                  <tbody>
                    {doctor.adapters.map((agent) => (
                      <tr key={agent.cli_name}>
                        <td>
                          <strong className="mono">{agent.cli_name}</strong>
                        </td>
                        <td className="mono">
                          {agent.installed ? agent.cli_version : <span className="muted">未安装</span>}
                        </td>
                        <td>
                          {agent.authenticated ? (
                            <span className="badge good">
                              <span className="badge-dot" aria-hidden="true" />
                              已认证
                            </span>
                          ) : (
                            <span className="muted">{agent.auth_detail}</span>
                          )}
                        </td>
                        <td>
                          {agent.read_only_enforced ? (
                            <span className="cap-yes">
                              <IconCheck size={14} /> 支持
                            </span>
                          ) : (
                            <span className="cap-no">{agent.sandbox_error || "—"}</span>
                          )}
                        </td>
                        <td>
                          {agent.structured_output ? (
                            <span className="cap-yes">
                              <IconCheck size={14} /> 支持
                            </span>
                          ) : (
                            <span className="cap-no">—</span>
                          )}
                        </td>
                        <td>
                          {agent.session_resume ? (
                            <span className="cap-yes">
                              <IconCheck size={14} /> 支持
                            </span>
                          ) : (
                            <span className="cap-no">—</span>
                          )}
                        </td>
                        <td>
                          {agent.stream_progress ? (
                            <span className="cap-yes">
                              <IconCheck size={14} /> 支持
                            </span>
                          ) : (
                            <span className="cap-no">—</span>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            {doctor?.roles && doctor.roles.length > 0 && (
              <div className="table-wrap" style={{ marginTop: 12 }}>
                <table>
                  <thead>
                    <tr>
                      <th>岗位</th>
                      <th>CLI</th>
                      <th>模型</th>
                      <th>技能 / MCP</th>
                      <th>来源</th>
                      <th>状态</th>
                    </tr>
                  </thead>
                  <tbody>
                    {doctor.roles.map((r) => (
                      <tr key={r.role_name}>
                        <td>
                          <strong className="mono">{r.role_name}</strong>
                        </td>
                        <td className="mono">{r.cli}</td>
                        <td className="mono">
                          {r.model ?? <span className="muted">默认</span>}
                          {r.reasoning_effort ? ` (${r.reasoning_effort})` : ""}
                        </td>
                        <td>
                          {r.skills.length > 0 ? r.skills.join(", ") : <span className="muted">—</span>}
                          {r.mcps.length > 0 ? ` · MCP: ${r.mcps.join(", ")}` : ""}
                        </td>
                        <td>
                          <span className="file-chip">{r.source}</span>
                        </td>
                        <td>
                          {r.ready ? (
                            <span className="badge good">
                              <span className="badge-dot" aria-hidden="true" />
                              就绪
                            </span>
                          ) : (
                            <span className="badge danger" title={r.errors.join("; ")}>
                              <span className="badge-dot" aria-hidden="true" />
                              {r.errors[0] || "异常"}
                            </span>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        )}
      </section>
    </div>
  );
}
