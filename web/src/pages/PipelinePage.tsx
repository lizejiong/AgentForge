import React, { useEffect, useState } from "react";
import { api, RunSnapshot, SSEEvent, TaskDAGItem } from "../api/client";

interface Props {
  run: RunSnapshot | null;
  onRefresh: () => void;
}

export const PipelinePage: React.FC<Props> = ({ run, onRefresh }) => {
  const [events, setEvents] = useState<SSEEvent[]>([]);
  const [tasks, setTasks] = useState<TaskDAGItem[]>([]);
  const [logsOpen, setLogsOpen] = useState(true);
  const [actionMsg, setActionMsg] = useState<string | null>(null);

  useEffect(() => {
    if (!run) return;
    setEvents([]);
    const es = api.subscribeEvents(run.run_id, (ev) => {
      setEvents((prev) => [...prev.slice(-200), ev]);
    });
    return () => es.close();
  }, [run?.run_id]);

  useEffect(() => {
    if (!run) return;
    api
      .getTasksDag(run.run_id)
      .then((res) => setTasks(res.tasks))
      .catch(() => setTasks([]));
  }, [run?.run_id, run?.updated_at]);

  if (!run) return <div className="card">请先在总览页选择一个 Run。</div>;

  const stages = ["stage1", "stage2", "stage3"];

  // Group tasks by wave number
  const waveMap = new Map<number, TaskDAGItem[]>();
  for (const t of tasks) {
    const w = t.wave ?? 1;
    if (!waveMap.has(w)) waveMap.set(w, []);
    waveMap.get(w)!.push(t);
  }
  const sortedWaves = Array.from(waveMap.entries()).sort((a, b) => a[0] - b[0]);

  const stepStatusMap = new Map<string, { status: string; commit: string | null }>();
  for (const s of run.steps) {
    if (s.cycle === run.current_cycle) {
      stepStatusMap.set(s.step_key, { status: s.status, commit: s.commit_sha });
    }
  }

  const doCancel = async () => {
    try {
      await api.cancel(run.run_id);
      setActionMsg("已发送协作取消请求");
      onRefresh();
    } catch (e) {
      setActionMsg(String(e));
    }
  };

  const doResume = async () => {
    try {
      await api.resume(run.run_id);
      setActionMsg("已触发 Resume");
      onRefresh();
    } catch (e) {
      setActionMsg(String(e));
    }
  };

  return (
    <div>
      <div className="row" style={{ justifyContent: "space-between", marginBottom: 12 }}>
        <h1>流水线与 Task DAG 监控 — {run.run_slug}</h1>
        <div className="row">
          <button className="primary" onClick={doResume}>Resume</button>
          <button className="danger" onClick={doCancel}>Cancel</button>
        </div>
      </div>

      {actionMsg && <div className="alert">{actionMsg}</div>}
      {run.lock.locked && run.lock.possibly_stuck && (
        <div className="alert">
          原执行器可能卡住（PID {run.lock.owner_pid}，心跳已超时），系统遵循文件锁原则不会强行接管。
        </div>
      )}
      {run.status === "CANCEL_PENDING_CLEANUP" && (
        <div className="alert err">
          任务已停止调度，进程清理待确认。工作目录已保留以防损坏，请在残留进程退出后再次点击 Cancel 或执行 `af clean`。
        </div>
      )}

      <div className="card">
        <h3>三阶段进度（Cycle {run.current_cycle} | 跨阶段回退: {run.cross_stage_rollbacks}）</h3>
        <div className="row">
          {stages.map((st) => (
            <span
              key={st}
              className={`badge ${run.current_stage === st ? "info" : "ok"}`}
              style={{ padding: "8px 16px", fontSize: 14 }}
            >
              {st.toUpperCase()} {run.current_stage === st ? `(${run.status})` : ""}
            </span>
          ))}
        </div>
      </div>

      {sortedWaves.length > 0 && (
        <div className="card">
          <h3>波次 Task DAG 视图（波内先完先合，失败阻断下一波）</h3>
          <div className="wave-board">
            {sortedWaves.map(([waveNum, waveTasks]) => (
              <div key={waveNum} className="wave-col">
                <strong>Wave {waveNum}</strong>
                {waveTasks.map((t) => {
                  const st = stepStatusMap.get(`S2-Task:${t.id}`);
                  const statusStr = st?.status ?? "PENDING";
                  const badgeCls =
                    statusStr === "COMPLETED" ? "ok" : statusStr === "FAILED" ? "err" : "warn";
                  return (
                    <div key={t.id} className="task-card">
                      <div className="row" style={{ justifyContent: "space-between" }}>
                        <strong><code>{t.id}</code></strong>
                        <span className={`badge ${badgeCls}`}>{statusStr}</span>
                      </div>
                      <div style={{ marginTop: 4 }}>{t.title}</div>
                      {t.depends_on.length > 0 && (
                        <div style={{ fontSize: 11, color: "var(--muted)", marginTop: 4 }}>
                          依赖: {t.depends_on.join(", ")}
                        </div>
                      )}
                      {t.expected_files.length > 0 && (
                        <div style={{ fontSize: 11, color: "var(--muted)", marginTop: 2 }}>
                          文件: {t.expected_files.join(", ")}
                        </div>
                      )}
                      {st?.commit && (
                        <div style={{ fontSize: 11, color: "#86efac", marginTop: 2 }}>
                          Commit: <code>{st.commit.slice(0, 8)}</code>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            ))}
          </div>
        </div>
      )}

      <div className="card">
        <h3>步骤与门禁状态明细</h3>
        <table>
          <thead>
            <tr>
              <th>周期</th>
              <th>阶段</th>
              <th>步骤 / 任务</th>
              <th>门禁状态</th>
              <th>尝试次数</th>
              <th>Commit</th>
            </tr>
          </thead>
          <tbody>
            {run.steps.map((s) => (
              <tr key={`${s.cycle}-${s.step_key}`}>
                <td>{s.cycle}</td>
                <td>{s.stage}</td>
                <td><code>{s.step_key}</code></td>
                <td>
                  <span className={`badge ${s.status === "COMPLETED" ? "ok" : s.status === "FAILED" ? "err" : "warn"}`}>
                    {s.status}
                  </span>
                </td>
                <td>{s.attempt}</td>
                <td><code>{s.commit_sha?.slice(0, 8) ?? "-"}</code></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="card">
        <h3>外部 Agent 调用明细（InvocationRecord — 与门禁验收分离展示）</h3>
        <div className="row" style={{ marginBottom: 8 }}>
          <span className="badge info">总调用: {run.cost.invocation_count}</span>
          <span className="badge info">总耗时: {run.cost.total_duration_ms} ms</span>
          <span className="badge info">费用: ${run.cost.total_cost_usd.toFixed(4)}</span>
        </div>
        <table>
          <thead>
            <tr>
              <th>Invocation ID</th>
              <th>步骤</th>
              <th>CLI</th>
              <th>模式</th>
              <th>进程退出原因</th>
              <th>耗时(ms)</th>
            </tr>
          </thead>
          <tbody>
            {run.invocations.map((inv) => (
              <tr key={inv.invocation_id}>
                <td><code>{inv.invocation_id}</code></td>
                <td>{inv.step_key}</td>
                <td>{inv.cli_name}</td>
                <td>{inv.mode}</td>
                <td>
                  <span className={`badge ${inv.exit_reason === "succeeded" ? "ok" : "err"}`}>
                    {inv.exit_reason}
                  </span>
                </td>
                <td>{inv.duration_ms}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="card">
        <div className="row" style={{ justifyContent: "space-between" }}>
          <h3>实时脱敏事件流（events.jsonl SSE，CLI ↔ Web 互通）</h3>
          <button className="secondary" onClick={() => setLogsOpen(!logsOpen)}>
            {logsOpen ? "折叠" : "展开"}
          </button>
        </div>
        {logsOpen && (
          <pre className="code" style={{ maxHeight: 280, overflowY: "auto" }}>
            {events.length === 0
              ? "等待事件..."
              : events
                  .map((e) => `#${e.seq} [${e.ts}] ${e.event_type} ${e.step_key ?? ""} ${JSON.stringify(e.payload)}`)
                  .join("\n")}
          </pre>
        )}
      </div>
    </div>
  );
};
