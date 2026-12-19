// Which cards a desk sends: those given a place, and of them those that can go now.
import type { Dropped } from "../read/sniff";
import type { Plan } from "../route/rules";
import { asFile, type Session } from "../session";

/** The cards that could go somewhere: all but the notes. */
export const senders = (s: Session): Dropped[] => [...s.files, ...s.texts.filter((t) => t.kind === "text").map(asFile)];

/** Whether a step's card holds what it makes: not while it runs, nor before it has. */
const made = (s: Session, d: Dropped) => !s.making.has(d.id) || (d.size > 0 && s.runs.get(d.id)?.state !== "running");

/** Whether a card can go now: its bytes are here, it has a place, and it is not there yet. */
export const sendable = (s: Session, plan: Plan, d: Dropped) => !d.away && made(s, d) && Boolean(plan.routes.get(d.id)?.place) && s.sent.get(d.id)?.state !== "done";

/** The cards that could go now, but for a place: none before the plan is made. */
export const placeless = (s: Session, plan: Plan): string[] =>
  senders(s)
    .filter((d) => d.size > 0 && !d.away && s.sent.get(d.id)?.state !== "done" && plan.routes.has(d.id) && !plan.routes.get(d.id)!.place)
    .map((d) => d.id);
