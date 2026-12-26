import { useEffect, useState, type FormEvent } from "react";
import { requirementsApi, type ManagedRepository } from "../api/requirements";

const statusLabels: Record<string, string> = {
  provisioning: "克隆中 / 等待恢复",
  ready: "可用",
  error: "克隆失败",
  repair_required: "待修复",
};

function repositoryError(message: string) {
  if (message.startsWith("Git operation failed")) return "Git 操作失败。请核对远端地址与分支，或联系管理员检查凭据和网络。";
  if (message.includes("Managed repository identity is immutable")) return "该标识已登记。若此前克隆失败，请先清理并撤销失败登记再更正。";
  if (message.includes("AGENTFORGE_GIT_ALLOWED_HOSTS")) return "远端域名或端口未获准，请联系管理员检查 Git 白名单。";
  if (message.startsWith("Failed clone exists")) return "请先清理失败克隆，再重试或撤销登记。";
  return message;
}

export function ManagedRepositories({projectId, onChanged}: {projectId: string; onChanged: () => Promise<void> | void}) {
  const [rows, setRows] = useState<ManagedRepository[]>([]);
  const [remote, setRemote] = useState("");
  const [repoId, setRepoId] = useState("");
  const [branch, setBranch] = useState("main");
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [storage, setStorage] = useState<string>("");
  async function refresh() {
    const result = await requirementsApi.managedRepositories(projectId);
    setRows(result.repositories);
    try {
      const result = await requirementsApi.storage();
      setStorage(`仓库磁盘可用 ${(result.repositories.free_bytes / 1024 ** 3).toFixed(1)} GiB${result.repositories.ready && result.hub.ready ? "" : " · 空间不足，暂停写入操作"}`);
    } catch { setStorage(""); }
  }
  useEffect(() => { void refresh().catch((cause: Error) => setError(cause.message)); }, [projectId]);
  useEffect(() => {
    if (!busy && !rows.some(row => row.status === "provisioning")) return;
    const timer = window.setInterval(() => { void refresh().catch(() => {}); }, 1600);
    return () => window.clearInterval(timer);
  }, [busy, projectId, rows]);
  async function operation(key: string, action: () => Promise<unknown>) {
    setBusy(key);
    setError("");
    try { await action(); }
    catch (cause) { setError((cause as Error).message); }
    finally {
      // After restart or a lost response, refresh authoritative repository and project state.
      await Promise.resolve(onChanged()).catch((cause: Error) => setError(cause.message));
      await refresh().catch((cause: Error) => setError(cause.message));
      setBusy("");
    }
  }
  function submit(event: FormEvent) {
    event.preventDefault();
    void operation("clone", async () => {
      await requirementsApi.cloneManaged(projectId, { repo_id: repoId.trim(), remote: remote.trim(), branch: branch.trim() });
      setRepoId(""); setRemote("");
    });
  }
  return <details className="req-details">
    <summary>托管远端仓库{rows.length ? `（${rows.length}）` : ""}</summary>
    {storage && <p className="muted">{storage}</p>}
    {rows.map(row => <div className="project-repo-row" key={row.managed_repo_id}>
      <div className="project-repo-main">
        <strong>{row.repo_id} · {statusLabels[row.status] || row.status}</strong>
        <code className="muted">{row.remote} · {row.branch}</code>
        {row.last_fetch_at && <span className="muted">最近同步：{row.last_fetch_at}</span>}
        {row.cleanup_identity && <span className="muted">清理临时目录后可重试，或撤销登记并更正分支。</span>}
        {row.status === "repair_required" && <span className="muted">目录状态异常，请联系管理员核对仓库身份。</span>}
        {row.error && <span className="repo-cmd-warn">{repositoryError(row.error)}</span>}
      </div>
      <div className="inline-actions">
        {row.status === "ready" ? <button className="secondary compact" disabled={!!busy} onClick={() => void operation(row.repo_id, () => requirementsApi.fetchManaged(projectId, row.repo_id))}>Fetch</button> : row.status === "error" && !row.cleanup_identity &&
          <button className="secondary compact" disabled={!!busy} onClick={() => void operation(row.repo_id, () => requirementsApi.cloneManaged(projectId, {repo_id: row.repo_id, remote: row.remote, branch: row.branch}))}>重试克隆</button>}
        {row.status === "error" && !row.cleanup_identity && <button type="button" className="danger-btn compact" disabled={!!busy} onClick={() => {
          if (!window.confirm(`撤销 ${row.repo_id} 的失败登记？不会删除仓库文件。撤销后可更正地址或分支。`)) return;
          void operation(row.repo_id, async () => {
            await requirementsApi.withdrawManaged(projectId, row.repo_id, row.managed_repo_id);
            setRepoId(row.repo_id); setRemote(row.remote); setBranch(row.branch);
          });
        }}>撤销登记并更正</button>}
        {row.cleanup_identity && <button className="danger-btn compact" disabled={!!busy} onClick={() => {
          if (window.confirm("仅删除该失败克隆的临时目录，确认继续？")) void operation(row.repo_id, () => requirementsApi.cleanupManaged(projectId, row.repo_id, row.cleanup_identity!));
        }}>清理失败克隆</button>}
      </div>
    </div>)}
    <form className="form-stack" onSubmit={submit}>
      <label className="field-label">仓库标识<input required pattern="[A-Za-z0-9][A-Za-z0-9_\-]{0,63}" value={repoId} onChange={e => setRepoId(e.target.value)} /></label>
      <label className="field-label">远端 Git 地址<input required placeholder="https://github.com/org/repo.git" value={remote} onChange={e => setRemote(e.target.value)} /></label>
      <label className="field-label">默认远端分支<input required value={branch} onChange={e => setBranch(e.target.value)} /></label>
      <button className="secondary compact" disabled={!!busy} type="submit">{busy ? "操作进行中…" : "克隆托管仓库"}</button>
    </form>
    {error && <p className="notice danger" role="alert">{repositoryError(error)}</p>}
  </details>;
}
