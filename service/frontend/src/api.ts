import { EventStreamContentType, fetchEventSource } from "@microsoft/fetch-event-source";

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export async function api<T>(
  path: string,
  options: { method?: string; body?: unknown; signal?: AbortSignal } = {},
): Promise<T> {
  const headers: Record<string, string> = {};
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  const response = await fetch(path, {
    method: options.method ?? "GET",
    headers,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
    signal: options.signal,
  });
  if (!response.ok) {
    const text = await response.text();
    throw new ApiError(response.status, text || response.statusText);
  }
  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

export type SnapshotStreamStatus =
  | { state: "connected" }
  | { state: "reconnecting" | "failed"; error: unknown };

class InvalidEventStreamError extends Error {}

export async function streamSnapshots(
  onSnapshot: (snapshotId: number | null) => void,
  signal: AbortSignal,
  onStatus?: (status: SnapshotStreamStatus) => void,
): Promise<void> {
  if (signal.aborted) return;
  await fetchEventSource("/api/v1/events", {
    signal,
    // 页面恢复统一由订阅层处理，避免与库的重试定时器并发重连。
    openWhenHidden: true,
    async onopen(response) {
      if (!response.ok) {
        throw new ApiError(response.status, (await response.text()) || response.statusText);
      }
      if (!response.headers.get("Content-Type")?.startsWith(EventStreamContentType)) {
        throw new InvalidEventStreamError("实时更新接口没有返回事件流");
      }
      if (!signal.aborted) onStatus?.({ state: "connected" });
    },
    onmessage(message) {
      if (signal.aborted || message.event !== "snapshot" || !message.data) return;
      const payload: unknown = JSON.parse(message.data);
      if (payload === null || typeof payload !== "object" || !("snapshot_id" in payload)) {
        throw new InvalidEventStreamError("实时更新返回了无效的快照事件");
      }
      const id = payload.snapshot_id;
      if (id !== null && (typeof id !== "number" || !Number.isSafeInteger(id))) {
        throw new InvalidEventStreamError("实时更新返回了无效的快照标识");
      }
      onSnapshot(id);
    },
    onclose() {
      if (!signal.aborted) throw new Error("实时更新连接已关闭");
    },
    onerror(error) {
      if (error instanceof InvalidEventStreamError || error instanceof SyntaxError ||
          error instanceof ApiError && error.status >= 400 && error.status < 500 &&
          error.status !== 408 && error.status !== 429) {
        throw error;
      }
      onStatus?.({ state: "reconnecting", error });
    },
  });
}

export function subscribeSnapshots(
  onSnapshot: (snapshotId: number | null) => void,
  onStatus: (status: SnapshotStreamStatus) => void,
): () => void {
  let current: AbortController | undefined;
  let stopped = false;

  function connect() {
    if (stopped) return;
    current?.abort();
    const controller = new AbortController();
    current = controller;
    const publish = (status: SnapshotStreamStatus) => {
      if (!controller.signal.aborted && current === controller) onStatus(status);
    };
    void streamSnapshots(onSnapshot, controller.signal, publish).catch((error) => {
      publish({ state: "failed", error });
    });
  }

  function resume() {
    if (!document.hidden) connect();
  }

  connect();
  document.addEventListener("visibilitychange", resume);
  window.addEventListener("online", resume);
  return () => {
    stopped = true;
    current?.abort();
    document.removeEventListener("visibilitychange", resume);
    window.removeEventListener("online", resume);
  };
}
