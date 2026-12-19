// Running the steps: a card asked to run has the out-of-date cards it is made from run first, each card once however
// many wait for it; a few at a time, as the service answers one model's requests in its own order anyway. What a step
// makes goes to its card, and a failure is said on it.
import { useCallback, useEffect, useMemo, useRef, type Dispatch, type RefObject } from "react";
import { toast } from "sonner";
import { message } from "../../../shared/errors";
import { useApi } from "../../../shared/api";
import { goingUp, settingsOf, type Action, type Session } from "../session";
import type { Squeezed } from "../shrink/targets";
import { inputOf } from "../steps/inputs";
import { runOrder } from "../steps/order";
import type { Source } from "../steps/run";
import { missing, stepOf } from "../steps/steps";
import { limited } from "./limited";

const AT_ONCE = 3;
const WAIT_MS = 200;

/** Until the service has said its own (GET /tasks). */
const LIMITS = { max_generation_length: 512, max_input_chars: 20_000, max_audio_bytes: 25 * 1024 * 1024 };
/** How long what a step wrote over can be put back. */
const BACK_MS = 20_000;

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
  const limits = useRef(LIMITS);
  limits.current = client.useQuery("get", "/tasks", undefined, { staleTime: Infinity }).data?.limits ?? limits.current;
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
      if (text) return { id, name: text.name, text: text.text };
      for (;;) {
        signal.throwIfAborted();
        const d = latest.current.files.find((f) => f.id === id);
        if (!d) throw new Error("A card it is made from is gone");
        if (d.away === "gone") throw new Error(`${d.name} has no bytes in this browser: drop it again`);
        const open = settingsOf(latest.current.versions).has(id);
        const sq = shrunk.current.get(id);
        if (!d.away && d.ready && (!open || (sq && sq.state !== "working"))) return { id, name: d.name, file: { d, blob: open && sq?.blob ? sq.blob : d.file } };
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
            return step.run({ client, id, sources, model: m.step.model, prompt: m.step.prompt, limits: limits.current, signal: ctrl.signal });
          });
          // What cannot be had again by running it: words changed by hand, and an image, as no two are the same.
          const text = latest.current.texts.find((t) => t.id === id);
          const file = latest.current.files.find((f) => f.id === id);
          const back = latest.current.making.get(id)?.edited ? () => dispatch({ type: "text", id, text: text!.text }) : file && !file.away && (() => void put(id, file.file));
          const putBack = async (e: { preventDefault(): void }) => {
            if (goingUp(latest.current.sent.get(id))) {
              // The message stays, to be pressed again.
              e.preventDefault();
              toast.info("It is being sent: put it back once it is there");
              return;
            }
            await (back as () => unknown)();
            // As far from its sources as it was; one running again by now says so itself.
            if (was && latest.current.runs.get(id)?.state !== "running") dispatch({ type: "run", id, run: null, stale: true });
          };
          if ("text" in result) dispatch({ type: "text", id, text: result.text, made: true });
          else await put(id, result.file);
          if (back) toast(`${(text ?? file)!.name} was made again`, { description: text ? "What you had changed in it was written over" : undefined, duration: BACK_MS, action: { label: "Put back", onClick: (e) => void putBack(e) } });
          dispatch({ type: "run", id, run: result.note ? { state: "done", note: result.note } : null });
          return true;
        } catch (e) {
          // What it held is as far from its sources as it was before.
          dispatch({ type: "run", id, run: aborted(e) ? null : { state: "failed", why: message(e) }, ...(was && { stale: true }) });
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
          // Nor is one written over while it goes up: it would say it is sent over what it no longer holds.
          if (goingUp(latest.current.sent.get(card))) {
            dispatch({ type: "run", id, run: { state: "failed", why: card === id ? "It is being sent: run it once it is there" : "A card it is made from is being sent: run it once that is there" } });
            return;
          }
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
