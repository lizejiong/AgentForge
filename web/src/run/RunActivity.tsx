import { useLayoutEffect, useRef, useState } from "react";
import { SSEEvent, StreamStatus, TaskDAGItem } from "../api/client";
import { IconActivity, IconRefresh } from "../components/Icons";
import { describeEvent, displayTime, eventDetail } from "./model";

interface Props {
  events: SSEEvent[];
  raw: SSEEvent[];
  stream: StreamStatus;
  finished: boolean;
  tasks: TaskDAGItem[];
  selectedSeq?: number;
  onInspect: (event: SSEEvent) => void;
  onReconnect: () => void;
}

export function activityStatus(stream: StreamStatus, finished: boolean) {
  if (stream === "connected") return finished ? "历史记录" : "实时连接";
  if (stream === "reconnecting") return "正在重连";
  if (stream === "offline") return "连接中断";
  return "正在连接";
}

export function RunActivity({ events, raw, stream, finished, tasks, selectedSeq, onInspect, onReconnect }: Props) {
  const [showRaw, setShowRaw] = useState(false);
  const [following, setFollowing] = useState(true);
  const log = useRef<HTMLDivElement>(null);
  const visibleEvents = showRaw ? raw : events;

  useLayoutEffect(() => {
    const panel = log.current;
    if (!panel) return;
    if (following) panel.scrollTop = 0;
  }, [visibleEvents, following, showRaw]);

  const chooseView = (rawMode: boolean) => {
    setShowRaw(rawMode);
    setFollowing(true);
  };

  return (
    <aside id="run-activity" className="panel activity-panel" aria-labelledby="activity-heading">
      <div className="activity-head">
        <div className="section-heading">
          <div className="inline-actions" style={{ gap: 7 }}>
            <IconActivity size={15} />
            <h2 id="activity-heading">运行动态</h2>
          </div>
          <span
            className={[
              "stream-state",
              stream === "connected" && !finished ? "live" : "",
              stream === "offline" ? "offline" : "",
            ]
              .filter(Boolean)
              .join(" ")}
            role="status"
          >
            <span aria-hidden="true" />
            {activityStatus(stream, finished)}
          </span>
        </div>

        <div className="activity-toolbar">
          <div className="segmented" aria-label="事件显示方式">
            <button type="button" aria-pressed={!showRaw} onClick={() => chooseView(false)}>
              关键事件
            </button>
            <button type="button" aria-pressed={showRaw} onClick={() => chooseView(true)}>
              原始事件
            </button>
          </div>
          <div className="inline-actions" style={{ gap: 4 }}>
            {stream === "offline" && (
              <button type="button" className="text-button" onClick={onReconnect}>
                <IconRefresh size={12} />
                <span>重连</span>
              </button>
            )}
            {!following && (
              <button type="button" className="text-button" onClick={() => setFollowing(true)}>
                回到最新
              </button>
            )}
          </div>
        </div>
      </div>

      <div
        className="activity-log"
        ref={log}
        aria-label="事件列表"
        tabIndex={0}
        onScroll={(event) => setFollowing(event.currentTarget.scrollTop < 12)}
      >
        {showRaw && <p className="muted raw-caption">最近 {raw.length} 条脱敏事件</p>}
        {visibleEvents.length === 0 && (
          <p className="empty-state">{finished && stream === "connected" ? "没有可显示的历史事件" : "等待运行事件…"}</p>
        )}
        {showRaw ? (
          <ol className="raw-log">
            {raw
              .slice()
              .reverse()
              .map((event) => (
                <li key={event.seq}>
                  <div>
                    <time dateTime={event.ts}>{displayTime(event.ts)}</time>{" "}
                    <code>
                      #{event.seq} {event.event_type} {event.step_key}
                    </code>
                  </div>
                  <pre>{JSON.stringify(event.payload, null, 2)}</pre>
                </li>
              ))}
          </ol>
        ) : (
          <ol className="activity-list">
            {events
              .slice()
              .reverse()
              .map((event) => {
                const item = describeEvent(event, tasks);
                if (!item) return null;
                const detail = eventDetail(event);
                return (
                  <li key={event.seq}>
                    <button
                      type="button"
                      className={["activity-item", item.tone, selectedSeq === event.seq ? "selected" : ""]
                        .filter(Boolean)
                        .join(" ")}
                      onClick={() => onInspect(event)}
                      aria-pressed={selectedSeq === event.seq}
                    >
                      <span className="timeline-node" aria-hidden="true" />
                      <span className="activity-body">
                        <span className="activity-top">
                          <strong>{item.title}</strong>
                          <time dateTime={event.ts}>{displayTime(event.ts)}</time>
                        </span>
                        {detail && <small>{detail.slice(0, 120)}</small>}
                      </span>
                    </button>
                  </li>
                );
              })}
          </ol>
        )}
      </div>
    </aside>
  );
}
