/** Fetch + ReadableStream SSE client for real-time Chinese task progress.
 *
 * Uses fetch instead of browser EventSource because authentication is sent via
 * the custom ``Authorization: Bearer`` header (and reconnect replay uses
 * ``Last-Event-ID``). Falls back cleanly to polling when streaming is
 * unavailable or repeatedly interrupted.
 */

import { useEffect, useRef, useState } from "react";
import type { ApiClient } from "../api";

export const SSE_RECONNECT_BACKOFF_MS = [1000, 2000, 4000] as const;
/** A connection must last this long before the retry budget is refilled. */
export const SSE_STABLE_CONNECTION_MS = 10_000;

export interface TaskProgressEvent {
  event_id: number;
  type: string;
  stage: string | null;
  status: string | null;
  message: string;
  created_at: string | null;
  terminal: boolean;
}

export interface ParsedSseFrame {
  id?: string;
  event: string;
  data: string;
}

export interface SseStreamParser {
  feed(chunk: string): ParsedSseFrame[];
  flush(): ParsedSseFrame[];
}

/** Incremental WHATWG Server-Sent Events parser handling split/merged chunks. */
export function createSseParser(): SseStreamParser {
  let buffer = "";
  let eventName = "message";
  let eventId: string | undefined;
  let dataLines: string[] = [];

  const dispatch = (): ParsedSseFrame | null => {
    if (dataLines.length === 0) {
      eventName = "message";
      eventId = undefined;
      return null;
    }
    const frame: ParsedSseFrame = {
      event: eventName || "message",
      data: dataLines.join("\n"),
      ...(eventId !== undefined ? { id: eventId } : {}),
    };
    eventName = "message";
    eventId = undefined;
    dataLines = [];
    return frame;
  };

  const processLine = (rawLine: string, out: ParsedSseFrame[]) => {
    const line = rawLine.endsWith("\r") ? rawLine.slice(0, -1) : rawLine;
    if (line === "") {
      const frame = dispatch();
      if (frame) out.push(frame);
      return;
    }
    // Comment line (e.g. ": keepalive")
    if (line.startsWith(":")) return;

    const colonIndex = line.indexOf(":");
    const field = colonIndex === -1 ? line : line.slice(0, colonIndex);
    let value = colonIndex === -1 ? "" : line.slice(colonIndex + 1);
    if (value.startsWith(" ")) value = value.slice(1);

    if (field === "event") {
      eventName = value;
    } else if (field === "data") {
      dataLines.push(value);
    } else if (field === "id" && !value.includes("\0")) {
      eventId = value;
    }
  };

  return {
    feed(chunk: string): ParsedSseFrame[] {
      const out: ParsedSseFrame[] = [];
      buffer += chunk;
      let newlineIdx = buffer.indexOf("\n");
      while (newlineIdx !== -1) {
        const line = buffer.slice(0, newlineIdx);
        buffer = buffer.slice(newlineIdx + 1);
        processLine(line, out);
        newlineIdx = buffer.indexOf("\n");
      }
      return out;
    },
    flush(): ParsedSseFrame[] {
      const out: ParsedSseFrame[] = [];
      if (buffer.length > 0) {
        processLine(buffer, out);
        buffer = "";
      }
      const trailing = dispatch();
      if (trailing) out.push(trailing);
      return out;
    },
  };
}

function isAbortError(reason: unknown): boolean {
  return reason instanceof DOMException && reason.name === "AbortError";
}

function parseProgressPayload(raw: string): TaskProgressEvent | null {
  try {
    const parsed = JSON.parse(raw) as Partial<TaskProgressEvent>;
    if (
      typeof parsed.event_id !== "number" ||
      typeof parsed.message !== "string" ||
      !parsed.message
    ) {
      return null;
    }
    return {
      event_id: parsed.event_id,
      type: typeof parsed.type === "string" ? parsed.type : "stage_started",
      stage: typeof parsed.stage === "string" ? parsed.stage : null,
      status: typeof parsed.status === "string" ? parsed.status : null,
      message: parsed.message,
      created_at:
        typeof parsed.created_at === "string" ? parsed.created_at : null,
      terminal: Boolean(parsed.terminal),
    };
  } catch {
    return null;
  }
}

export interface TaskEventStreamState {
  steps: TaskProgressEvent[];
  connected: boolean;
  fallbackToPolling: boolean;
  lastEventId: number | null;
}

export function useTaskEventStream({
  api,
  conversationId,
  taskId,
  enabled,
  onDone,
  onUnauthorized,
}: {
  api: ApiClient;
  conversationId: number | null;
  taskId: number | null;
  enabled: boolean;
  onDone?: () => void;
  onUnauthorized?: () => void;
}): TaskEventStreamState {
  const [steps, setSteps] = useState<TaskProgressEvent[]>([]);
  const [connected, setConnected] = useState(false);
  const [fallbackToPolling, setFallbackToPolling] = useState(false);
  const [lastEventId, setLastEventId] = useState<number | null>(null);

  const onDoneRef = useRef(onDone);
  const onUnauthorizedRef = useRef(onUnauthorized);
  onDoneRef.current = onDone;
  onUnauthorizedRef.current = onUnauthorized;

  // Reset collected steps when switching conversation or task.
  useEffect(() => {
    setSteps([]);
    setLastEventId(null);
    setConnected(false);
    setFallbackToPolling(false);
  }, [conversationId, taskId]);

  useEffect(() => {
    if (!enabled || !conversationId || !taskId) {
      setConnected(false);
      return;
    }

    if (
      typeof api.streamTaskEvents !== "function" ||
      typeof ReadableStream === "undefined" ||
      typeof TextDecoder === "undefined"
    ) {
      setConnected(false);
      setFallbackToPolling(true);
      return;
    }

    let cancelled = false;
    let finished = false;
    let reconnectAttempt = 0;
    let openedAt: number | null = null;
    let currentLastEventId: number | null = null;
    let controller: AbortController | null = null;
    let reconnectTimer: number | null = null;

    const clearReconnectTimer = () => {
      if (reconnectTimer !== null) {
        window.clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
    };

    const scheduleReconnect = () => {
      if (cancelled || finished) return;
      if (document.visibilityState === "hidden") return;
      if (openedAt !== null && Date.now() - openedAt >= SSE_STABLE_CONNECTION_MS) {
        reconnectAttempt = 0;
      }
      openedAt = null;
      if (reconnectAttempt >= SSE_RECONNECT_BACKOFF_MS.length) {
        setConnected(false);
        setFallbackToPolling(true);
        return;
      }
      const delay = SSE_RECONNECT_BACKOFF_MS[reconnectAttempt];
      reconnectAttempt += 1;
      clearReconnectTimer();
      reconnectTimer = window.setTimeout(() => {
        void connect();
      }, delay);
    };

    const handleFrames = (frames: ParsedSseFrame[]) => {
      for (const frame of frames) {
        if (frame.id && /^\d+$/.test(frame.id)) {
          const parsedId = Number(frame.id);
          if (currentLastEventId === null || parsedId > currentLastEventId) {
            currentLastEventId = parsedId;
            setLastEventId(parsedId);
          }
        }
        if (frame.event === "done") {
          finished = true;
          setConnected(false);
          onDoneRef.current?.();
          return;
        }
        if (frame.event === "progress") {
          const item = parseProgressPayload(frame.data);
          if (!item) continue;
          if (
            currentLastEventId === null ||
            item.event_id > currentLastEventId
          ) {
            currentLastEventId = item.event_id;
            setLastEventId(item.event_id);
          }
          setSteps((prev) =>
            prev.some((existing) => existing.event_id === item.event_id)
              ? prev
              : [...prev, item],
          );
        }
      }
    };

    const connect = async () => {
      if (cancelled || finished || document.visibilityState === "hidden") return;
      controller?.abort();
      const activeController = new AbortController();
      controller = activeController;

      try {
        const response = await api.streamTaskEvents(conversationId, taskId, {
          lastEventId: currentLastEventId,
          signal: activeController.signal,
        });
        if (cancelled || activeController.signal.aborted) return;

        if (response.status === 401) {
          finished = true;
          setConnected(false);
          onUnauthorizedRef.current?.();
          return;
        }
        if (!response.ok || !response.body) {
          setConnected(false);
          scheduleReconnect();
          return;
        }

        openedAt = Date.now();
        setFallbackToPolling(false);
        setConnected(true);

        const reader = response.body.getReader();
        const decoder = new TextDecoder("utf-8");
        const parser = createSseParser();

        while (!cancelled && !finished) {
          const { done, value } = await reader.read();
          if (cancelled || activeController.signal.aborted) {
            await reader.cancel().catch(() => undefined);
            return;
          }
          if (done) {
            const tail = decoder.decode();
            if (tail) handleFrames(parser.feed(tail));
            handleFrames(parser.flush());
            break;
          }
          if (value) {
            const text = decoder.decode(value, { stream: true });
            handleFrames(parser.feed(text));
            if (finished) {
              await reader.cancel().catch(() => undefined);
              return;
            }
          }
        }

        if (!cancelled && !finished) {
          setConnected(false);
          scheduleReconnect();
        }
      } catch (reason) {
        if (cancelled || isAbortError(reason)) return;
        setConnected(false);
        scheduleReconnect();
      }
    };

    const handleVisibility = () => {
      if (document.visibilityState === "hidden") {
        clearReconnectTimer();
        controller?.abort();
        setConnected(false);
      } else if (!finished) {
        clearReconnectTimer();
        reconnectAttempt = 0;
        void connect();
      }
    };

    document.addEventListener("visibilitychange", handleVisibility);
    void connect();

    return () => {
      cancelled = true;
      clearReconnectTimer();
      controller?.abort();
      document.removeEventListener("visibilitychange", handleVisibility);
    };
  }, [api, conversationId, taskId, enabled]);

  return { steps, connected, fallbackToPolling, lastEventId };
}
