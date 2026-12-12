import { useEffect, useState } from "react";
import {
  api,
  type ManagedConfigResponse,
  type ManagedHistoryEntry,
  type ManagedValue,
} from "../api/client";

function formatShortTime(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function formatPreview(entry: ManagedHistoryEntry, unit?: string | null): string {
  if (entry.cleared) return "已恢复默认";
  const val: ManagedValue = entry.value;
  if (val === null || val === undefined) return "不限制（留空）";
  if (Array.isArray(val)) {
    if (val.length === 0) return "空规则列表";
    const joined = val.join("；");
    return `${val.length} 条：${joined.length > 72 ? `${joined.slice(0, 72)}…` : joined}`;
  }
  if (typeof val === "number") {
    return unit ? `${val} ${unit}` : String(val);
  }
  const text = String(val).replace(/\s+/g, " ").trim();
  return text.length > 90 ? `${text.slice(0, 90)}…` : text;
}

export function ManagedHistoryInline({
  target,
  scope,
  unit,
  onRestored,
  onClose,
}: {
  target: string;
  scope: string;
  unit?: string | null;
  onRestored: (next: ManagedConfigResponse) => void;
  onClose: () => void;
}) {
  const [entries, setEntries] = useState<ManagedHistoryEntry[]>([]);
  const [loading, setLoading] = useState(true);
  const [restoringRev, setRestoringRev] = useState<number | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError("");
    api
      .getManagedHistory(target, scope, 10)
      .then((res) => {
        if (active) setEntries(res.entries);
      })
      .catch((cause) => {
        if (active) setError(String((cause as Error).message));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [target, scope]);

  const handleRestore = async (revision: number) => {
    setRestoringRev(revision);
    setError("");
    try {
      const next = await api.restoreManagedTarget(target, scope, revision);
      onRestored(next);
      const refreshed = await api.getManagedHistory(target, scope, 10);
      setEntries(refreshed.entries);
    } catch (cause) {
      setError(String((cause as Error).message));
    } finally {
      setRestoringRev(null);
    }
  };

  return (
    <div className="managed-history-box" role="region" aria-label="修改历史">
      <div className="managed-history-head">
        <span>最近修改记录（最多显示 10 条）</span>
        <button type="button" className="ghost compact" onClick={onClose}>
          收起
        </button>
      </div>
      {error && <p className="notice danger">{error}</p>}
      {loading ? (
        <p className="field-hint">正在加载历史记录…</p>
      ) : entries.length === 0 ? (
        <p className="field-hint">暂无修改记录，当前使用默认配置。</p>
      ) : (
        <ul className="managed-history-list">
          {entries.map((entry, idx) => (
            <li key={entry.revision} className="managed-history-row">
              <div className="managed-history-main">
                <div className="managed-history-meta">
                  <span className="mono">{formatShortTime(entry.created_at)}</span>
                  <span className={`managed-source-tag ${entry.source}`}>
                    {entry.source === "review" ? "复盘发布" : "手动编辑"}
                  </span>
                  {idx === 0 && <span className="managed-current-tag">当前生效</span>}
                </div>
                <p className="managed-history-preview" title={typeof entry.value === "string" ? entry.value : undefined}>
                  {formatPreview(entry, unit)}
                </p>
              </div>
              {idx > 0 && (
                <button
                  type="button"
                  className="secondary compact"
                  disabled={restoringRev !== null}
                  onClick={() => handleRestore(entry.revision)}
                >
                  {restoringRev === entry.revision ? "恢复中…" : "恢复到此版"}
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
