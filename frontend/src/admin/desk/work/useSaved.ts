// Keeping an open desk in the service: what changed is saved once the changes stop for a moment, and at once when the
// desk is left or the page hidden. loadDesk waits for a save still on its way, so a desk opened again at once is the
// one that was left. Each save says which one it goes on from: a desk changed meanwhile by another tab or browser is
// not written over, and nothing more is saved here until the admin says which of the two stays.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { useAction } from "../../../shared/action";
import { ApiError, useApi, type ApiClient } from "../../../shared/api";
import { DESKS } from "../new-desk";
import type { DeskInfo, DeskSpec } from "../spec";

const SETTLE_MS = 800;

const saving = new Map<string, Promise<unknown>>();

/** The key of an open desk's load: forgotten, the desk is read anew. */
export const openDesk = (id: string | null) => ["desk", "open", id] as const;

export async function loadDesk(client: ApiClient, id: string): Promise<DeskInfo> {
  await saving.get(id);
  return client.get("/desks/{id}", { params: { path: { id } } });
}

/** Names a desk that is not open here: an open one is named in its session, which would be saved over this. */
export async function renameDesk(client: ApiClient, id: string, title: string): Promise<void> {
  const work = loadDesk(client, id).then(({ nodes, chat, updated }) =>
    client.put("/desks/{id}", { params: { path: { id }, query: { since: updated } }, body: { title, nodes, chat } }),
  );
  // Opened meanwhile, it waits for its name. A failure is this call's to tell.
  hold(id, work.catch(() => undefined));
  await work;
}

/** What loading the desk ``id`` waits for, until it is done. */
function hold(id: string, work: Promise<unknown>) {
  saving.set(id, work);
  void work.finally(() => saving.get(id) === work && saving.delete(id));
}

/** ``waiting``: it cannot be told yet what to save. ``changed``: the desk was changed elsewhere meanwhile. */
export type SaveState = "saved" | "saving" | "failed" | "waiting" | "changed";

export interface Saved {
  state: SaveState;
  retry(): void;
  /** Over what the other page saved, or that one instead of this. */
  keepThis(): void;
  openOther(): void;
}

/** ``spec``: the desk as it is now; null while it cannot be told yet (the buckets are not read). ``opened``: as it was
 * read, at ``since``. */
export function useSaved(id: string, spec: DeskSpec | null, opened: string, since: number): Saved {
  const client = useApi();
  const queries = useQueryClient();
  const from = useRef<number | undefined>(since);
  const put = useAction(
    async (desk: DeskSpec): Promise<"kept" | "changed"> => {
      try {
        from.current = (await client.put("/desks/{id}", { params: { path: { id }, query: { since: from.current } }, body: desk })).updated;
        return "kept";
      } catch (e) {
        if (e instanceof ApiError && e.status === 409) {
          // Said here too: the desk may have been left by now, and its header with it.
          toast.warning(`${desk.title} was changed in another tab or browser`, { description: "What was just changed here is not saved" });
          return "changed";
        }
        throw e;
      }
    },
    { invalidates: [DESKS], failed: "The desk was not saved" },
  );
  const text = useMemo(() => spec && JSON.stringify(spec), [spec]);
  const last = useRef(opened);
  const wanted = useRef<{ text: string; spec: DeskSpec } | null>(null);
  wanted.current = text ? { text, spec: spec! } : wanted.current;
  const [problem, setProblem] = useState<"failed" | "changed" | null>(null);
  const apart = useRef(false);
  const { run, busy } = put;

  const save = useCallback(() => {
    const now = wanted.current;
    if (!now || apart.current || now.text === last.current) return;
    const before = last.current;
    last.current = now.text;
    // One after another: an older save never lands after a newer one.
    const work = (saving.get(id) ?? Promise.resolve()).then(async () => {
      const kept = apart.current ? "changed" : await run(now.spec);
      apart.current = kept === "changed";
      setProblem(kept === "kept" ? null : (kept ?? "failed"));
      if (kept !== "kept" && last.current === now.text) last.current = before;
    });
    hold(id, work);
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

  const keepThis = useCallback(() => {
    apart.current = false;
    from.current = undefined;
    save();
  }, [save]);
  const openOther = useCallback(() => void queries.resetQueries({ queryKey: openDesk(id) }), [queries, id]);

  const dirty = text !== null && text !== last.current;
  const state = text === null ? "waiting" : problem === "changed" && !busy ? "changed" : busy || (dirty && !problem) ? "saving" : (problem ?? "saved");
  return { state, retry: save, keepThis, openOther };
}
