import {
  createContext,
  createElement,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import type { SseEventEnvelope, SseStatus } from "./types";

const SSE_EVENT_TYPES = [
  "job_updated",
  "queue_changed",
  "publish_completed",
  "keys_changed",
  "analytics_updated",
] as const;

export type SseEventType = (typeof SSE_EVENT_TYPES)[number];
type Subscriber = (eventType: SseEventType, payload: SseEventEnvelope) => void;

const BACKOFF_MS = [1000, 2000, 5000, 15000];
const DEBOUNCE_MS = 250;

interface EventStreamContextValue {
  status: SseStatus;
  subscribe: (
    eventTypes: readonly SseEventType[],
    handler: Subscriber
  ) => () => void;
}

const EventStreamContext = createContext<EventStreamContextValue>({
  status: "offline",
  subscribe: () => () => {},
});

export function EventStreamProvider({
  enabled,
  children,
}: {
  enabled: boolean;
  children: ReactNode;
}) {
  const [status, setStatus] = useState<SseStatus>(enabled ? "reconnecting" : "offline");
  const subsRef = useRef<Set<{ types: Set<SseEventType>; handler: Subscriber }>>(
    new Set()
  );

  const subscribe = useCallback(
    (eventTypes: readonly SseEventType[], handler: Subscriber) => {
      const entry = { types: new Set<SseEventType>(eventTypes), handler };
      subsRef.current.add(entry);
      return () => {
        subsRef.current.delete(entry);
      };
    },
    []
  );

  useEffect(() => {
    if (!enabled) {
      setStatus("offline");
      return;
    }

    let disposed = false;
    let source: EventSource | null = null;
    let retryTimer: number | null = null;
    let debounceTimer: number | null = null;
    let attempt = 0;
    const pendingEvents = new Map<SseEventType, SseEventEnvelope>();

    const flush = () => {
      debounceTimer = null;
      const batch = Array.from(pendingEvents.entries());
      pendingEvents.clear();
      for (const [evtType, payload] of batch) {
        for (const sub of subsRef.current) {
          if (sub.types.has(evtType)) {
            sub.handler(evtType, payload);
          }
        }
      }
    };

    const scheduleDispatch = (evtType: SseEventType, payload: SseEventEnvelope) => {
      pendingEvents.set(evtType, payload);
      if (debounceTimer !== null) return;
      debounceTimer = window.setTimeout(flush, DEBOUNCE_MS);
    };

    const cleanupSource = () => {
      if (source) {
        source.close();
        source = null;
      }
    };

    const connect = () => {
      if (disposed) return;
      setStatus("reconnecting");
      const es = new EventSource("/api/events", { withCredentials: true });
      source = es;

      const markLive = () => {
        if (disposed) return;
        attempt = 0;
        setStatus("live");
      };

      es.addEventListener("open", markLive);
      es.addEventListener("connected", markLive);

      for (const evtType of SSE_EVENT_TYPES) {
        es.addEventListener(evtType, (rawEvt) => {
          markLive();
          let parsed: SseEventEnvelope = { ts: new Date().toISOString() };
          try {
            const msgEvt = rawEvt as MessageEvent<string>;
            if (msgEvt.data) {
              parsed = JSON.parse(msgEvt.data) as SseEventEnvelope;
            }
          } catch {
            // Keep envelope fallback
          }
          scheduleDispatch(evtType, parsed);
        });
      }

      es.addEventListener("error", () => {
        if (disposed) return;
        cleanupSource();
        setStatus("reconnecting");
        const delay = BACKOFF_MS[Math.min(attempt, BACKOFF_MS.length - 1)];
        attempt += 1;
        retryTimer = window.setTimeout(connect, delay);
      });
    };

    connect();

    return () => {
      disposed = true;
      if (retryTimer !== null) window.clearTimeout(retryTimer);
      if (debounceTimer !== null) window.clearTimeout(debounceTimer);
      cleanupSource();
      pendingEvents.clear();
    };
  }, [enabled]);

  const value = useMemo(() => ({ status, subscribe }), [status, subscribe]);
  return createElement(EventStreamContext.Provider, { value }, children);
}

export function useEventStreamStatus(): SseStatus {
  return useContext(EventStreamContext).status;
}

export function useEventSubscription(
  eventTypes: readonly SseEventType[],
  handler: Subscriber
): void {
  const { subscribe } = useContext(EventStreamContext);
  const handlerRef = useRef(handler);
  handlerRef.current = handler;
  const key = eventTypes.join(",");

  useEffect(() => {
    const types = key.split(",").filter(Boolean) as SseEventType[];
    if (types.length === 0) return;
    return subscribe(types, (evtType, payload) => {
      handlerRef.current(evtType, payload);
    });
  }, [key, subscribe]);
}
