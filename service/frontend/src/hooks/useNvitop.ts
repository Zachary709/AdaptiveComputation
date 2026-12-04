import { useEffect, useState } from "react";

import { api } from "../api";
import type { NodeDocument, NvitopPayload } from "../types";

export interface NvitopState {
  payload: NvitopPayload | null;
  error: string;
}

export function useNvitopMap(nodes: NodeDocument[]): Record<string, NvitopState> {
  const [data, setData] = useState<Record<string, NvitopState>>({});
  const aliases = nodes.map((node) => node.alias);
  const key = aliases.join("|");

  useEffect(() => {
    if (!key) return;
    const controller = new AbortController();
    const pending = new Set<string>();
    const aliases = key.split("|");

    async function load(alias: string, retry: boolean) {
      if (pending.has(alias)) return;
      pending.add(alias);
      try {
        const suffix = retry ? "?retry=1" : "";
        const payload = await api<NvitopPayload>(
          `/api/v1/nodes/${encodeURIComponent(alias)}/nvitop${suffix}`,
          { signal: controller.signal },
        );
        if (!controller.signal.aborted) {
          setData((current) => ({ ...current, [alias]: { payload, error: "" } }));
        }
      } catch (caught) {
        if (!controller.signal.aborted) {
          setData((current) => {
            const last = current[alias]?.payload;
            return {
              ...current,
              [alias]: { payload: last?.sampling === "nvml" ? null : last ?? null, error: String(caught) },
            };
          });
        }
      } finally {
        pending.delete(alias);
      }
    }

    for (const alias of aliases) void load(alias, true);
    const timer = window.setInterval(() => {
      for (const alias of aliases) void load(alias, false);
    }, 5000);
    return () => {
      controller.abort();
      window.clearInterval(timer);
    };
  }, [key]);

  return Object.fromEntries(aliases.filter((alias) => alias in data).map((alias) => [alias, data[alias]]));
}
