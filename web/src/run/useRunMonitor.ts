import { useEffect, useRef, useState } from "react";
import { api, RunSnapshot, SSEEvent, StreamStatus } from "../api/client";
import { describeEvent, terminalRun } from "./model";

export function useRunMonitor(runId: string) {
  const [run, setRun] = useState<RunSnapshot | null>(null);
  const [error, setError] = useState("");
  const [raw, setRaw] = useState<SSEEvent[]>([]);
  const [milestones, setMilestones] = useState<SSEEvent[]>([]);
  const [stream, setStream] = useState<StreamStatus>("connecting");
  const refresh = useRef(() => {});
  const reconnect = useRef(() => {});

  useEffect(() => {
    const lifecycle = new AbortController();
    let source: EventSource | undefined;
    let latestRun: RunSnapshot | null = null;
    let cursor = 0;
    let buffer: SSEEvent[] = [];
    let flushTimer: number | undefined;
    let refreshTimer: number | undefined;
    let reading = false;
    let readAgain = false;

    const readSnapshot = async () => {
      if (lifecycle.signal.aborted) return;
      if (reading) {
        readAgain = true;
        return;
      }
      reading = true;
      try {
        latestRun = await api.getRun(runId, lifecycle.signal);
        if (!lifecycle.signal.aborted) {
          setRun(latestRun);
          setError("");
        }
      } catch (cause) {
        if (!lifecycle.signal.aborted) setError((cause as Error).message);
      } finally {
        reading = false;
        if (readAgain) {
          readAgain = false;
          queueSnapshot();
        }
      }
    };

    const queueSnapshot = () => {
      if (lifecycle.signal.aborted || refreshTimer !== undefined) return;
      refreshTimer = window.setTimeout(() => {
        refreshTimer = undefined;
        void readSnapshot();
      }, 160);
    };

    const flushEvents = () => {
      flushTimer = undefined;
      const batch = buffer;
      buffer = [];
      const important = batch.filter((event) => describeEvent(event) !== null);
      setRaw((current) => [...current, ...batch].slice(-500));
      if (important.length) setMilestones((current) => [...current, ...important]);
    };

    const receive = (event: SSEEvent) => {
      if (lifecycle.signal.aborted || event.seq <= cursor) return;
      cursor = event.seq;
      buffer.push(event);
      if (flushTimer === undefined) flushTimer = window.setTimeout(flushEvents, 25);
      if (event.event_type !== "invocation.progress" && event.event_type !== "invocation.session_captured") {
        queueSnapshot();
      }
    };

    const connect = () => {
      source?.close();
      setStream("connecting");
      const connection = api.subscribeEvents(runId, cursor, receive, (status) => {
        if (lifecycle.signal.aborted || source !== connection) return;
        setStream(status);
        if (status === "connected") queueSnapshot();
      });
      source = connection;
    };

    refresh.current = () => { void readSnapshot(); };
    reconnect.current = connect;
    void readSnapshot();
    connect();
    // Older runs can advance steps without emitting an event.
    const fallback = window.setInterval(() => {
      if (!latestRun || !terminalRun(latestRun.status)) queueSnapshot();
    }, 5000);
    window.addEventListener("focus", queueSnapshot);
    return () => {
      lifecycle.abort();
      source?.close();
      window.clearInterval(fallback);
      window.clearTimeout(flushTimer);
      window.clearTimeout(refreshTimer);
      window.removeEventListener("focus", queueSnapshot);
    };
  }, [runId]);

  return { run, error, milestones, raw, stream, refresh: refresh.current, reconnect: reconnect.current };
}
