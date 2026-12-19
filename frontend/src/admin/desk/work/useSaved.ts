// Keeping an open desk in the service: what changed is saved once the changes stop for a moment, and at once when the
// desk is left or the page hidden. loadDesk waits for a save still on its way, so a desk opened again at once is the
// one that was left.
import { useCallback, useEffect, useRef, useState } from "react";
import { useAction } from "../../../shared/action";
import { key, useApi, type ApiClient } from "../../../shared/api";
import type { DeskInfo, DeskSpec } from "../spec";

const SETTLE_MS = 800;
export const DESKS = key("/desks");

const saving = new Map<string, Promise<unknown>>();

export async function loadDesk(client: ApiClient, id: string): Promise<DeskInfo> {
  await saving.get(id);
  return client.get("/desks/{id}", { params: { path: { id } } });
}

export type SaveState = "saved" | "saving" | "failed";

/** ``spec``: the desk as it is now; null while it cannot be told yet (the buckets are not read). */
export function useSaved(id: string, spec: DeskSpec | null, opened: string): { state: SaveState; retry(): void } {
  const client = useApi();
  const put = useAction((desk: DeskSpec) => client.put("/desks/{id}", { params: { path: { id } }, body: desk }), { invalidates: [DESKS], failed: "The desk was not saved" });
  const text = spec && JSON.stringify(spec);
  const last = useRef(opened);
  const wanted = useRef<{ text: string; spec: DeskSpec } | null>(null);
  wanted.current = text ? { text, spec: spec! } : wanted.current;
  const [failed, setFailed] = useState(false);
  const { run, busy } = put;

  const save = useCallback(() => {
    const now = wanted.current;
    if (!now || now.text === last.current) return;
    const before = last.current;
    last.current = now.text;
    // One after another: an older save never lands after a newer one.
    const work = (saving.get(id) ?? Promise.resolve()).then(async () => {
      const kept = await run(now.spec);
      setFailed(!kept);
      if (!kept && last.current === now.text) last.current = before;
    });
    saving.set(id, work);
    void work.finally(() => saving.get(id) === work && saving.delete(id));
  }, [id, run]);

  useEffect(() => {
    if (text === null || text === last.current) return;
    const settle = setTimeout(save, SETTLE_MS);
    return () => clearTimeout(settle);
  }, [text, save]);
  useEffect(() => {
    const hide = () => document.visibilityState === "hidden" && save();
    document.addEventListener("visibilitychange", hide);
    return () => {
      document.removeEventListener("visibilitychange", hide);
      save();
    };
  }, [save]);

  const dirty = text !== null && text !== last.current;
  return { state: busy || (dirty && !failed) ? "saving" : failed ? "failed" : "saved", retry: save };
}
