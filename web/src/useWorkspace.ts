import { useEffect, useRef, useState } from "react";
import { apiBase, errorText, request, type Health, type Workspace } from "./api";

// Events invalidate snapshots. At most one snapshot is in flight, with one trailing
// refresh if events arrive during the request. Reconnect always starts from a fresh snapshot.
export function useWorkspace() {
  const [state, setState] = useState<Workspace | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const [connection, setConnection] = useState<"connecting" | "live" | "offline">("connecting");
  const [error, setError] = useState("");
  const refresh = useRef<() => void>(() => {});
  useEffect(() => {
    const abort = new AbortController();
    let socket: WebSocket | undefined;
    let refreshTimer: number | undefined;
    let reconnectTimer: number | undefined;
    let busy = false;
    let dirty = false;
    const signal = abort.signal;

    function reconnect() {
      if (signal.aborted) return;
      setConnection("offline");
      window.clearTimeout(reconnectTimer);
      reconnectTimer = window.setTimeout(schedule, 1800);
    }

    function schedule() {
      if (signal.aborted) return;
      dirty = true;
      if (busy || refreshTimer !== undefined) return;
      refreshTimer = window.setTimeout(() => {
        refreshTimer = undefined;
        void synchronize();
      }, 70);
    }

    async function synchronize() {
      busy = true;
      dirty = false;
      try {
        const snapshot = await request<Workspace>("/state?message_limit=1", { signal });
        if (signal.aborted) return;
        setState(snapshot);
        if (!socket) {
          const info = await request<Health>("/health", { signal });
          if (signal.aborted) return;
          setHealth(info);
          const url = new URL(apiBase + "/ws", window.location.href);
          url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
          url.searchParams.set("after_seq", String(snapshot.latest_seq));
          socket = new WebSocket(url);
          socket.onopen = () => {
            if (!signal.aborted) setConnection("live");
          };
          socket.onmessage = ({ data }) => {
            const event = JSON.parse(data);
            if (event.type !== "ping") schedule();
          };
          socket.onclose = () => {
            socket = undefined;
            reconnect();
          };
        }
        setError("");
      } catch (err) {
        if (!signal.aborted) {
          setError(errorText(err));
          if (socket) socket.close();
          else reconnect();
        }
      } finally {
        busy = false;
        if (dirty) schedule();
      }
    }

    refresh.current = schedule;
    void synchronize();
    window.addEventListener("online", schedule);
    return () => {
      abort.abort();
      socket?.close();
      window.clearTimeout(refreshTimer);
      window.clearTimeout(reconnectTimer);
      window.removeEventListener("online", schedule);
    };
  }, []);
  return { state, health, connection, error, refresh: () => refresh.current() };
}
