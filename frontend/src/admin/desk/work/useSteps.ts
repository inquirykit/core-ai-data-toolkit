// Running the steps: a card asked to run has the out-of-date cards it is made from run first, each card once however
// many wait for it; a few at a time, as the service answers one model's requests in its own order anyway. What a step
// makes goes to its card, and a failure is said on it.
import { useCallback, useEffect, useMemo, useRef, type Dispatch, type RefObject } from "react";
import { useApi } from "../../../shared/api";
import { settingsOf, type Action, type Session } from "../session";
import type { Squeezed } from "../shrink/targets";
import { inputOf } from "../steps/inputs";
import { runOrder } from "../steps/order";
import type { Source } from "../steps/run";
import { missing, stepOf } from "../steps/steps";
import { limited } from "./limited";

const AT_ONCE = 3;
const WAIT_MS = 200;

const aborted = (e: unknown) => e instanceof DOMException && e.name === "AbortError";

export function useSteps(
  latest: RefObject<Session>,
  shrunk: RefObject<ReadonlyMap<string, Squeezed>>,
  dispatch: Dispatch<Action>,
  put: (id: string, file: File) => Promise<void>,
): { run(id: string): void; stop(id: string): void } {
  const api = useApi();
  // So the traces tell these requests from others.
  const client = useMemo(() => api.with({ "X-Trace-Tag": "desk" }), [api]);
  const limits = client.useQuery("get", "/playground/limits", undefined, { staleTime: Infinity });
  const most = useRef(512);
  most.current = limits.data?.max_generation_length ?? most.current;
  const limit = useMemo(() => limited(AT_ONCE), []);
  const running = useRef(new Map<string, { done: Promise<boolean>; ctrl: AbortController }>());
  useEffect(() => {
    const all = running.current;
    return () => all.forEach((r) => r.ctrl.abort());
  }, []);

  /** A card as the step reads it: its open version, waited for while it is made. */
  const source = useCallback(
    async (id: string, signal: AbortSignal): Promise<Source> => {
      const text = latest.current.texts.find((t) => t.id === id);
      if (text) return { name: text.name, text: text.text };
      for (;;) {
        signal.throwIfAborted();
        const d = latest.current.files.find((f) => f.id === id);
        if (!d) throw new Error("A card it is made from is gone");
        if (d.away === "gone") throw new Error(`${d.name} has no bytes in this browser: drop it again`);
        const open = settingsOf(latest.current.versions).has(id);
        const sq = shrunk.current.get(id);
        if (!d.away && d.ready && (!open || (sq && sq.state !== "working"))) return { name: d.name, file: { d, blob: open && sq?.blob ? sq.blob : d.file } };
        await new Promise((r) => setTimeout(r, WAIT_MS));
      }
    },
    [latest, shrunk],
  );

  const one = useCallback(
    (id: string): Promise<boolean> => {
      const had = running.current.get(id);
      if (had) return had.done;
      const ctrl = new AbortController();
      const work = async (): Promise<boolean> => {
        const asked = latest.current.making.get(id);
        const step = asked && stepOf(asked.step.action);
        if (!asked || !step) return false;
        const why = missing(step, asked.sources.map((s) => inputOf(latest.current, s)).filter((i) => i !== null), asked.step.model, asked.step.prompt);
        if (why) {
          dispatch({ type: "run", id, run: { state: "failed", why } });
          return false;
        }
        dispatch({ type: "run", id, run: { state: "running" } });
        let was = asked.stale;
        try {
          const result = await limit(async () => {
            // Its turn may come late: the step as it is now, and up to date from here on.
            const m = latest.current.making.get(id);
            if (!m) throw new DOMException("Taken off the desk", "AbortError");
            ctrl.signal.throwIfAborted();
            was = m.stale;
            dispatch({ type: "run", id, run: { state: "running" }, stale: false });
            const sources = await Promise.all(m.sources.map((s) => source(s, ctrl.signal)));
            return step.run({ client, id, sources, model: m.step.model, prompt: m.step.prompt, mostTokens: most.current, signal: ctrl.signal });
          });
          if ("text" in result) dispatch({ type: "text", id, text: result.text });
          else await put(id, result.file);
          dispatch({ type: "run", id, run: result.note ? { state: "done", note: result.note } : null });
          return true;
        } catch (e) {
          // What it held is as far from its sources as it was before.
          dispatch({ type: "run", id, run: aborted(e) ? null : { state: "failed", why: e instanceof Error ? e.message : String(e) }, ...(was && { stale: true }) });
          return false;
        }
      };
      const done = work().finally(() => running.current.delete(id));
      running.current.set(id, { done, ctrl });
      return done;
    },
    [latest, dispatch, client, limit, source, put],
  );

  const run = useCallback(
    (id: string) =>
      void (async () => {
        // Those out of date run in their order, and a failure among them stops what waits for it.
        for (const card of runOrder(latest.current.making, id, (card) => running.current.has(card))) {
          // One that was running when this was asked for may be done by now: it is not run twice.
          if (card !== id && !latest.current.making.get(card)?.stale && !running.current.has(card)) continue;
          if (await one(card)) continue;
          if (card !== id) dispatch({ type: "run", id, run: { state: "failed", why: "A card it is made from did not run" } });
          return;
        }
      })(),
    [latest, one, dispatch],
  );
  const stop = useCallback((id: string) => running.current.get(id)?.ctrl.abort(), []);
  return useMemo(() => ({ run, stop }), [run, stop]);
}
