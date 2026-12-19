// Sending what is on the desk to where each card goes (send/): how far each got, a few times a second; then what it
// changed is loaded again wherever the page shows it, and the workflows ticked for a bucket start.
import { useEffect, useRef, type Dispatch, type RefObject } from "react";
import { toast } from "sonner";
import { useAction } from "../../../shared/action";
import { useApi } from "../../../shared/api";
import { unlocated } from "../read/exif";
import type { Dropped } from "../read/sniff";
import type { Plan } from "../route/rules";
import { runAfter } from "../send/after";
import { sendAll, type Part } from "../send/send";
import type { Action, Sent, Session } from "../session";
import { sendable, senders } from "../send/senders";
import type { Defaults, Squeezed } from "../shrink/targets";

/** What a send changes: the rows of buckets and tables, the workspaces, the queue (imports), and where the desk looks
 * for files already sent. */
const SENT_CHANGES = [["db"], ["get", "/db"], ["get", "/db/{workspace}"], ["get", "/db/{workspace}/{table}"], ["get", "/queue"], ["desk", "there"]] as const;

interface What {
  latest: RefObject<Session>;
  plan: Plan;
  shrunk: ReadonlyMap<string, Squeezed>;
  keep(d: Dropped): boolean;
  defaults: Defaults;
  dispatch: Dispatch<Action>;
}

export function useSending({ latest, plan, shrunk, keep, defaults, dispatch }: What) {
  const client = useApi();
  const ctrl = useRef<AbortController | null>(null);
  // The parts of each file that are in (its version, its original), kept for a try again of one that failed.
  const parts = useRef(new Map<string, Set<Part>>());
  const send = useAction(
    async (ids?: string[]) => {
      const s = latest.current;
      const files = senders(s).filter((d) => sendable(s, plan, d) && (!ids || ids.includes(d.id)));
      for (const d of files) if (s.sent.get(d.id)?.state !== "failed") parts.current.delete(d.id);
      const told = new Map<string, number>();
      const filled = new Set<string>();
      const report = (id: string, sent: Sent) => {
        const place = plan.routes.get(id)?.place;
        if (sent.state === "done" && place) filled.add(place);
        if (sent.state === "sending") {
          const share = Math.floor((sent.sent / Math.max(1, sent.total)) * 50);
          if (told.get(id) === share) return;
          told.set(id, share);
        }
        dispatch({ type: "sent", id, sent });
      };
      ctrl.current = new AbortController();
      try {
        const bare = (d: Dropped) => (d.at && !defaults.keepLocation ? unlocated(d.file) : Promise.resolve(null));
        await sendAll(files, { client, plan, shrunk, keep, unlocated: bare, report, parts: parts.current, signal: ctrl.current.signal });
        const ran = await runAfter(client, s.after, filled);
        if (ran.started.length) toast.success(`Started ${ran.started.join(", ")}`, { description: "Its run is queued: the Workflows section follows it" });
        if (ran.failed.length) toast.error("A workflow could not start", { description: ran.failed.join("; ") });
      } finally {
        ctrl.current = null;
      }
    },
    { invalidates: SENT_CHANGES, failed: "The sending stopped" },
  );
  // What is sent is told to this desk alone, so sending stops with it: a card sent after it closed would not say so, and
  // would be sent again.
  useEffect(
    () => () => {
      if (!ctrl.current) return;
      ctrl.current.abort();
      toast.info("Sending stopped as the desk closed", { description: "What was not sent yet is still on it" });
    },
    [],
  );
  useEffect(() => {
    if (!send.busy) return;
    const ask = (e: BeforeUnloadEvent) => e.preventDefault();
    addEventListener("beforeunload", ask);
    return () => removeEventListener("beforeunload", ask);
  }, [send.busy]);
  return { send, stop: () => ctrl.current?.abort() };
}
