import { useEffect, useState } from "react";
import { apiFetch, RunSnapshot } from "../api/client";
import { stepName } from "./model";

type Value = string | string[] | number | null;
type Scope = "project" | "shared";
type Action = { status: "running" | "completed" | "failed"; revision?: number; url?: string; error?: string };
type Suggestion = {
  id: string;
  kind: "configuration" | "code";
  title: string;
  rationale: string;
  verification: string;
  evidence_ids: string[];
  target?: string;
  before: Value;
  after: Value;
  proposed_fix?: string;
};
type Report = {
  id: string;
  state: "running" | "completed" | "failed";
  conclusion?: string;
  created_at: string;
  run_revision: string;
  metrics: { label: string; value: string }[];
  evidence: { id: string; step?: string; detail: string; invocation_id?: string; event_seq?: number }[];
  evidence_ids: string[];
  suggestions: Suggestion[];
  error?: string;
};
type ReviewList = { reviews: Report[]; actions: Record<string, Action>; source_repo: string };
type Preview = { before: Value; after: Value; token: string; project_overrides: string[]; override_values: Record<string, Value>; synchronize: string[] };
type Version = { revision: number; scope: string; value: string | null; created_at: string };

const send = <T,>(url: string, body?: unknown) =>
  apiFetch<T>(url, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });

function renderValue(value: Value) {
  if (Array.isArray(value)) return value.length ? value.map((rule) => "• " + rule).join("\n") : "空规则列表";
  return value === null ? "未设置" : String(value);
}

function ConfigurationDiff({ before, after }: { before: Value; after: Value }) {
  return (
    <div className="review-diff">
      <div><strong>修改前</strong><pre>{renderValue(before)}</pre></div>
      <div><strong>修改后</strong><pre>{renderValue(after)}</pre></div>
    </div>
  );
}

function SuggestionCard({ item, report, url, data, refresh }: {
  item: Suggestion; report: Report; url: string; data: ReviewList;
  refresh: () => Promise<void>;
}) {
  const [scope, setScope] = useState<Scope>("project");
  const [syncAll, setSyncAll] = useState(false);
  const [selected, setSelected] = useState<string[]>([]);
  const [overrides, setOverrides] = useState<string[]>([]);
  const [preview, setPreview] = useState<Preview>();
  const [versions, setVersions] = useState<Version[]>();
  const [restore, setRestore] = useState<{ revision: number; scope: Scope; preview: Preview }>();
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const action = (kind: string) => data.actions[[report.id, item.id, kind].join("/")];
  const pr = action("pr");
  const published = action(scope);

  const execute = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError("");
    try {
      await fn();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const options = { scope, synchronize_all: scope === "shared" && syncAll,
    synchronize: scope === "shared" && !syncAll ? selected : [] };

  const prepareRestore = (revision: number, restoreScope: Scope) => void execute(async () => {
    setRestore(undefined);
    const next = await send<Preview>(url + "/restore", { revision, scope: restoreScope });
    setRestore({ revision, scope: restoreScope, preview: next });
  });

  return (
    <article className="finding-card">
      <h4>{item.title}</h4>
      <p>{item.rationale}</p>
      <p><strong>验证方式</strong> {item.verification}</p>
      <p className="muted">证据 {item.evidence_ids.map((id) => <a key={id} href={"#" + report.id + "-" + id}
        onClick={() => {
          const fact = document.getElementById(report.id + "-" + id);
          const details = fact?.closest("details");
          if (details) details.open = true;
        }}>{id} </a>)}</p>
      {item.kind === "code" ? (
        <>
          <p>{item.proposed_fix}</p>
          <p className="muted">目标仓库 {data.source_repo}</p>
          {pr?.url ? <a href={pr.url} target="_blank" rel="noreferrer">查看草稿 PR</a> : (
            <button type="button" className="secondary compact" disabled={busy || pr?.status === "running"}
              onClick={() => void execute(async () => { await send(url + "/pull-request"); await refresh(); })}>
              {pr?.status === "running" ? "正在准备草稿 PR…" : pr?.status === "failed" ? "重试创建草稿 PR" : "创建草稿 PR"}
            </button>
          )}
          {pr?.error && <p role="alert" className="notice danger">{pr.error}</p>}
        </>
      ) : (
        <>
          <p><code>{item.target}</code></p>
          <ConfigurationDiff before={item.before} after={item.after} />
          <div className="inline-actions">
            <label>发布范围{" "}
              <select value={scope} onChange={(event) => {
                setScope(event.target.value as Scope);
                setPreview(undefined);
                setSyncAll(false);
                setSelected([]);
              }}>
                <option value="project">当前项目</option>
                <option value="shared">共享默认</option>
              </select>
            </label>
            {!published && <button type="button" className="secondary compact" disabled={busy}
              onClick={() => void execute(async () => {
                setPreview(undefined);
                const next = await send<Preview>(url + "/preview", options);
                setOverrides(next.project_overrides);
                setPreview(next);
              })}>预览发布</button>}
            <button type="button" className="secondary compact" disabled={busy}
              onClick={() => void execute(async () => setVersions(await apiFetch<Version[]>(url + "/versions")))}>查看版本</button>
            {published?.revision && <span role="status">已发布版本 {published.revision}</span>}
          </div>
          {scope === "shared" && overrides.length > 0 && !published && (
            <fieldset>
              <legend>同步已有项目配置</legend>
              <label><input type="checkbox" checked={syncAll} onChange={(event) => {
                setSyncAll(event.target.checked);
                setPreview(undefined);
              }} /> 全部项目</label>
              {overrides.map((id) => <label key={id} className="review-project">
                <input type="checkbox" disabled={syncAll} checked={syncAll || selected.includes(id)}
                  onChange={(event) => {
                    setSelected(event.target.checked ? [...selected, id] : selected.filter((entry) => entry !== id));
                    setPreview(undefined);
                  }} /> {id}
              </label>)}
            </fieldset>
          )}
          {preview && !published && (
            <section className="finding-card" aria-label="发布预览">
              <strong>{scope === "shared" ? "共享默认值" : "当前项目"} · 发布预览</strong>
              <ConfigurationDiff before={preview.before} after={preview.after} />
              {scope === "shared" && (
                <p>继承共享配置的项目将使用新版。{preview.synchronize.length > 0
                  ? "将同步 " + preview.synchronize.join("、") + " 在此目标上的覆盖配置。"
                  : "已有项目覆盖继续生效。"}</p>
              )}
              {preview.synchronize.map((id) => (
                <div key={id}><code>{id}</code><ConfigurationDiff before={preview.override_values[id]} after={preview.after} /></div>
              ))}
              <button type="button" className="primary compact" disabled={busy}
                onClick={() => void execute(async () => {
                  await send(url + "/publish", { ...options, token: preview.token });
                  setPreview(undefined);
                  setVersions(undefined);
                  await refresh();
                })}>确认发布</button>
            </section>
          )}
          {versions && (
            <ul>{versions.map((version) => (
              <li key={version.revision}>
                版本 {version.revision} · {version.scope === "shared" ? "共享默认" : "当前项目"}
                <pre>{version.value === null || version.value.includes('{"follow_shared": true}') ? "继承共享默认" : renderValue(JSON.parse(version.value) as Value)}</pre>
                {!versions.some((other) => other.scope === version.scope && other.revision > version.revision) ? (
                  <button type="button" className="secondary compact" disabled={busy}
                    onClick={() => prepareRestore(0, version.scope === "shared" ? "shared" : "project")}>{version.scope === "shared" ? "恢复共享基线" : "移除项目覆盖"}</button>
                ) : (
                  <button type="button" className="secondary compact" disabled={busy}
                    onClick={() => prepareRestore(version.revision, version.scope === "shared" ? "shared" : "project")}>预览恢复此版本</button>
                )}
              </li>
            ))}{versions.length === 0 && <li>暂无发布记录</li>}</ul>
          )}
        </>
      )}
      {restore && (
        <section className="finding-card" aria-label="恢复预览">
          <strong>恢复预览 · {restore.scope === "shared" ? "共享默认" : "当前项目"}</strong>
          <ConfigurationDiff before={restore.preview.before} after={restore.preview.after} />
          <button type="button" className="primary compact" disabled={busy} onClick={() => void execute(async () => {
            const result = await send<Action>(url + "/restore", {
              revision: restore.revision, scope: restore.scope, token: restore.preview.token,
            });
            setRestore(undefined);
            setMessage("已恢复，新版本 " + result.revision);
            setVersions(await apiFetch<Version[]>(url + "/versions"));
          })}>确认恢复</button>
        </section>
      )}
      {message && <p role="status">{message}</p>}
      {error && <p role="alert" className="notice danger">{error}</p>}
    </article>
  );
}

export function RunReviewPanel({ run }: { run: RunSnapshot }) {
  const [data, setData] = useState<ReviewList>();
  const [chosen, setChosen] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const base = "/api/runs/" + encodeURIComponent(run.run_id) + "/reviews";
  const refresh = async () => setData(await apiFetch<ReviewList>(base));
  const report = data?.reviews.find((item) => item.id === chosen) ?? data?.reviews[0];
  const running = data?.reviews[0]?.state === "running" ||
    Object.values(data?.actions ?? {}).some((item) => item.status === "running");

  useEffect(() => {
    const abort = new AbortController();
    apiFetch<ReviewList>(base, { signal: abort.signal }).then(setData).catch((cause: Error) => {
      if (!abort.signal.aborted) setError(cause.message);
    });
    return () => abort.abort();
  }, [base]);

  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => {
      void apiFetch<ReviewList>(base).then(setData).catch((cause: Error) => setError(cause.message));
    }, 1800);
    return () => window.clearInterval(timer);
  }, [base, running]);

  async function start() {
    setBusy(true);
    setError("");
    try {
      const created = await send<Report>(base);
      setChosen(created.id);
      await refresh();
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const visibleEvidence = report?.evidence.filter((entry) => report.evidence_ids.includes(entry.id) ||
    report.suggestions.some((item) => item.evidence_ids.includes(entry.id))) ?? [];

  return (
    <section className="panel artifact-preview run-review" aria-label="运行复盘">
      <div className="section-heading">
        <h3>运行复盘</h3>
        <button type="button" className="secondary compact"
          disabled={busy || run.lock.locked || data?.reviews[0]?.state === "running"}
          onClick={() => void start()}>
          {data?.reviews[0]?.state === "running" ? "正在评测…" : report ? "重新评测" : "评测本次运行"}
        </button>
      </div>
      {error && <p role="alert" className="notice danger">{error}</p>}
      {Object.keys(run.configuration_versions ?? {}).length > 0 && (
        <details>
          <summary>本次使用的配置版本</summary>
          <ul>{Object.entries(run.configuration_versions ?? {}).map(([key, version]) => (
            <li key={key}><code>{key}</code> · 版本 {version}</li>
          ))}</ul>
        </details>
      )}
      {data && data.reviews.length > 1 && (
        <label>评测记录{" "}
          <select value={report?.id ?? ""} onChange={(event) => setChosen(event.target.value)}>
            {data.reviews.map((item) => <option key={item.id} value={item.id}>
              {new Date(item.created_at).toLocaleString()}
            </option>)}
          </select>
        </label>
      )}
      {report && data && (
        <>
          {report.conclusion && <p><strong>{report.conclusion}</strong></p>}
          {report.error && <p role="alert" className="notice danger">{report.error}</p>}
          <div className="file-chips">
            {report.metrics.map((item) => <span key={item.label} className="file-chip">{item.label} {item.value}</span>)}
          </div>
          {report.run_revision !== run.updated_at && <p className="notice warning">此报告对应较早的运行状态。</p>}
          {report.state === "completed" && report.suggestions.length === 0 && <p className="muted">本次没有可应用的改进建议。</p>}
          <details>
            <summary>查看运行证据</summary>
            <ul>{(visibleEvidence.length ? visibleEvidence : report.evidence.slice(0, 12)).map((entry) => (
              <li key={entry.id} id={report.id + "-" + entry.id}>
                {entry.step && <strong>{stepName(entry.step)} · </strong>}
                {entry.detail}
                {entry.event_seq && <span className="muted"> · 事件 #{entry.event_seq}</span>}
                {entry.invocation_id && <span className="muted"> · {entry.invocation_id}</span>}
              </li>
            ))}</ul>
          </details>
          {report.suggestions.map((item) => (
            <SuggestionCard key={item.id} item={item} report={report} data={data} refresh={refresh}
              url={[base, report.id, "suggestions", item.id].join("/")} />
          ))}
        </>
      )}
    </section>
  );
}
