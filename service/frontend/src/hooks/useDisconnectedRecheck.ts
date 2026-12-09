import { useEffect, useRef, useState } from "react";

import { api } from "../api";
import type { InventoryJob } from "../types";

export function useDisconnectedRecheck(onComplete: () => Promise<void>) {
  const [job, setJob] = useState<InventoryJob | null>(null);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const request = useRef<AbortController | null>(null);
  const busy = starting || job?.status === "running";

  useEffect(() => () => request.current?.abort(), []);

  async function start() {
    if (busy || request.current !== null) return;
    const controller = new AbortController();
    request.current = controller;
    setStarting(true);
    setError("");
    setMessage("");
    try {
      const next = await api<InventoryJob>("/api/v1/inventory/recheck-disconnected", {
        method: "POST",
        signal: controller.signal,
      });
      if (!controller.signal.aborted) setJob(next);
    } catch (caught) {
      if (!controller.signal.aborted) setError(String(caught));
    } finally {
      if (request.current === controller) request.current = null;
      if (!controller.signal.aborted) setStarting(false);
    }
  }

  useEffect(() => {
    if (job?.status !== "running") return;
    const controller = new AbortController();
    let pending = false;
    const timer = window.setInterval(async () => {
      if (pending) return;
      pending = true;
      try {
        const next = await api<InventoryJob>(`/api/v1/jobs/${encodeURIComponent(job.id)}`, {
          signal: controller.signal,
        });
        if (controller.signal.aborted) return;
        setJob(next);
        if (next.status === "failed") {
          setError(next.error || "重新检测失败");
        } else if (next.status === "succeeded") {
          const checked = next.checked ?? 0;
          const recovered = next.recovered ?? 0;
          setMessage(`已检测 ${checked} 台，恢复 ${recovered} 台，仍断连 ${checked - recovered} 台`);
          void onComplete();
        }
      } catch (caught) {
        if (!controller.signal.aborted) {
          setError(String(caught));
          setJob(null);
        }
      } finally {
        pending = false;
      }
    }, 1000);
    return () => {
      window.clearInterval(timer);
      controller.abort();
    };
  }, [job?.id, job?.status, onComplete]);

  return { busy, error, message, start };
}
