import { RunSnapshot, TaskDAGItem } from "../api/client";
import { CopyChip } from "../components/CopyChip";
import { formatDuration, formatTokens, Stage, stageSteps, statusInfo, stepName } from "./model";

export function StageStepsView({ run, stage, tasks }: { run: RunSnapshot; stage: Stage; tasks: TaskDAGItem[] }) {
  const steps = stageSteps(run, stage);
  const history = run.steps.filter((step) => step.stage === stage && step.cycle !== run.current_cycle);
  const completed = steps.filter((step) => step.status === "COMPLETED").length;

  if (!steps.length && !history.length) {
    return <p className="empty-state">这个阶段还没有步骤记录。</p>;
  }

  return (
    <div>
      <div className="details-summary-strip">
        <div className="metric-card">
          <span>当前轮次完成度</span>
          <strong>
            {completed} / {steps.length}
          </strong>
        </div>
        <div className="metric-card">
          <span>当前轮次</span>
          <strong>第 {run.current_cycle} 轮</strong>
        </div>
        {history.length > 0 && (
          <div className="metric-card">
            <span>历史轮次记录</span>
            <strong>{history.length} 条</strong>
          </div>
        )}
      </div>

      <div className="table-wrap" style={{ marginTop: 0 }}>
        <table>
          <thead>
            <tr>
              <th>步骤</th>
              <th>状态</th>
              <th>轮次</th>
              <th>尝试次数</th>
              <th>提交</th>
            </tr>
          </thead>
          <tbody>
            {[...steps, ...history].map((step) => {
              const state = statusInfo(step.status);
              return (
                <tr key={step.cycle + ":" + step.step_key}>
                  <td>
                    <strong>{stepName(step.step_key, tasks)}</strong>
                    <small className="block muted mono">{step.step_key}</small>
                  </td>
                  <td>
                    <span className={`badge ${state.tone}`}>
                      <span className="badge-dot" aria-hidden="true" />
                      {state.label}
                    </span>
                  </td>
                  <td className="tabular">第 {step.cycle} 轮</td>
                  <td className="tabular">{step.attempt || "—"}</td>
                  <td>
                    {step.commit_sha ? (
                      <CopyChip text={step.commit_sha} display={step.commit_sha.slice(0, 8)} />
                    ) : (
                      <span className="muted">—</span>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export function TaskWavesView({ run, tasks }: { run: RunSnapshot; tasks: TaskDAGItem[] }) {
  const steps = stageSteps(run, "stage2");
  const waves = [...new Set(tasks.map((task) => task.wave ?? 1))].sort((a, b) => a - b);

  if (!tasks.length) {
    return <p className="empty-state">当前阶段尚未生成任务波次。</p>;
  }

  return (
    <div className="wave-groups">
      {waves.map((wave) => {
        const waveTasks = tasks.filter((task) => (task.wave ?? 1) === wave);
        return (
          <div className="wave-group" key={wave}>
            <div className="wave-group-header">
              <span className="wave-badge">波次 {wave}</span>
              <span className="muted">{waveTasks.length} 个并行任务</span>
            </div>
            <div className="task-grid">
              {waveTasks.map((task) => {
                const record = steps.find((step) => step.step_key === "S2-Task:" + task.id);
                const state = statusInfo(record?.status ?? "PENDING");
                return (
                  <article key={task.id} className="task-card">
                    <div className="task-card-head">
                      <strong>{task.title}</strong>
                      <span className={`badge ${state.tone}`}>
                        <span className="badge-dot" aria-hidden="true" />
                        {state.label}
                      </span>
                    </div>
                    <div className="inline-actions" style={{ gap: 6 }}>
                      <code className="file-chip">{task.id}</code>
                      {record?.commit_sha && (
                        <CopyChip text={record.commit_sha} display={record.commit_sha.slice(0, 8)} />
                      )}
                    </div>
                    {task.depends_on.length > 0 && (
                      <p className="muted" style={{ fontSize: 12 }}>
                        依赖：{task.depends_on.join("、")}
                      </p>
                    )}
                    {task.expected_files.length > 0 && (
                      <div className="task-files">
                        {task.expected_files.map((file) => (
                          <span key={file} className="file-chip">
                            {file}
                          </span>
                        ))}
                      </div>
                    )}
                  </article>
                );
              })}
            </div>
          </div>
        );
      })}
    </div>
  );
}

export function InvocationsView({ run, tasks }: { run: RunSnapshot; tasks: TaskDAGItem[] }) {
  if (!run.invocations.length) {
    return <p className="empty-state">还没有 Agent 调用记录。</p>;
  }

  const maxDuration = Math.max(...run.invocations.map((call) => call.duration_ms), 1);
  const totalTokens = run.cost.total_input_tokens + run.cost.total_output_tokens;

  return (
    <div>
      <div className="details-summary-strip">
        <div className="metric-card">
          <span>累计调用</span>
          <strong>{run.cost.invocation_count} 次</strong>
        </div>
        <div className="metric-card">
          <span>累计耗时</span>
          <strong>{formatDuration(run.cost.total_duration_ms)}</strong>
        </div>
        {totalTokens > 0 && (
          <div className="metric-card">
            <span>Token 用量</span>
            <strong>
              {formatTokens(run.cost.total_input_tokens)} / {formatTokens(run.cost.total_output_tokens)}
            </strong>
          </div>
        )}
        {run.cost.total_cost_usd > 0 && (
          <div className="metric-card">
            <span>累计费用</span>
            <strong>${run.cost.total_cost_usd.toFixed(4)}</strong>
          </div>
        )}
      </div>

      {run.cost.by_role && Object.keys(run.cost.by_role).length > 0 && (
        <div className="details-summary-strip" style={{ marginTop: 10 }}>
          {Object.entries(run.cost.by_role).map(([roleName, breakdown]) => (
            <div className="metric-card" key={roleName}>
              <span>岗位 · {roleName}</span>
              <strong>
                {breakdown.invocation_count} 次 · {formatDuration(breakdown.duration_ms)}
              </strong>
            </div>
          ))}
        </div>
      )}

      <div className="table-wrap" style={{ marginTop: 0 }}>
        <table>
          <thead>
            <tr>
              <th>步骤</th>
              <th>岗位</th>
              <th>CLI / 模型</th>
              <th>权限 / 技能</th>
              <th>退出状态</th>
              <th>耗时</th>
            </tr>
          </thead>
          <tbody>
            {run.invocations.map((call) => {
              const pct = Math.max(4, Math.round((call.duration_ms / maxDuration) * 100));
              const ok = call.exit_reason === "succeeded";
              return (
                <tr key={call.invocation_id}>
                  <td>
                    <strong>{stepName(call.step_key, tasks)}</strong>
                    <small className="block muted mono">
                      {call.invocation_id}
                      {call.trigger_reason && call.trigger_reason !== "initial"
                        ? ` · ${call.trigger_reason}`
                        : ""}
                    </small>
                  </td>
                  <td>
                    <span className="file-chip">{call.role_name ?? "coder"}</span>
                  </td>
                  <td className="mono">
                    {call.cli_name}
                    {call.model ? <small className="block muted">{call.model}</small> : null}
                  </td>
                  <td>
                    <span className="file-chip">{call.mode}</span>
                    {call.skills_used && call.skills_used.length > 0 && (
                      <small className="block muted">Skills: {call.skills_used.join(", ")}</small>
                    )}
                  </td>
                  <td>
                    <span className={`badge ${ok ? "good" : "warning"}`}>
                      <span className="badge-dot" aria-hidden="true" />
                      {call.exit_reason}
                    </span>
                  </td>
                  <td>
                    <div className="duration-cell">
                      <span className="duration-bar" aria-hidden="true">
                        <span style={{ width: `${pct}%` }} />
                      </span>
                      <span>{(call.duration_ms / 1000).toFixed(1)} 秒</span>
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}
