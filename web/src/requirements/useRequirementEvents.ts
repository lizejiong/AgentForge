import { useEffect, useRef, useState } from "react";
import { type SSEEvent, type StreamStatus } from "../api/client";
import { requirementsApi } from "../api/requirements";
import { describeEvent } from "../run/model";

export function useRequirementEvents(requirementId: string, onMilestone?: () => void) {
  const [raw, setRaw] = useState<SSEEvent[]>([]);
  const [milestones, setMilestones] = useState<SSEEvent[]>([]);
  const [stream, setStream] = useState<StreamStatus>("connecting");
  const reconnect = useRef(() => {});
  const onMilestoneRef = useRef(onMilestone);
  onMilestoneRef.current = onMilestone;

  useEffect(() => {
    const lifecycle = new AbortController();
    let source: EventSource | undefined;
    let cursor = 0;
    let buffer: SSEEvent[] = [];
    let flushTimer: number | undefined;
    let initialBurstDone = false;

    setRaw([]);
    setMilestones([]);

    const flushEvents = () => {
      flushTimer = undefined;
      const batch = buffer;
      buffer = [];
      const important = batch.filter((event) => describeEvent(event) !== null);
      setRaw((current) => [...current, ...batch].slice(-500));
      if (important.length) {
        setMilestones((current) => [...current, ...important]);
        if (initialBurstDone) {
          onMilestoneRef.current?.();
        }
      }
      initialBurstDone = true;
    };

    const receive = (event: SSEEvent) => {
      if (lifecycle.signal.aborted || event.seq <= cursor) return;
      cursor = event.seq;
      buffer.push(event);
      if (flushTimer === undefined) flushTimer = window.setTimeout(flushEvents, 40);
    };

    const connect = () => {
      source?.close();
      setStream("connecting");
      const connection = requirementsApi.subscribeEvents(requirementId, cursor, receive, (status) => {
        if (lifecycle.signal.aborted || source !== connection) return;
        setStream(status);
        if (status === "connected") {
          window.setTimeout(() => {
            initialBurstDone = true;
          }, 300);
        }
      });
      source = connection;
    };

    reconnect.current = connect;
    connect();
    return () => {
      lifecycle.abort();
      source?.close();
      window.clearTimeout(flushTimer);
    };
  }, [requirementId]);

  return { milestones, raw, stream, reconnect: reconnect.current };
}
