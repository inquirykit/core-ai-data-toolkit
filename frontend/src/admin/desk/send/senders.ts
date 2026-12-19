// Which cards a desk sends: those that go somewhere, and of them those that can go now.
import type { Dropped } from "../read/sniff";
import type { Plan } from "../route/rules";
import { asFile, type Session } from "../session";

/** The cards that go somewhere: every file, and the texts given a place (one stays on the desk until then). */
export function senders(s: Session): Dropped[] {
  return [...s.files, ...s.texts.filter((t) => t.kind === "text" && s.chosen.has(t.id)).map(asFile)];
}

/** Whether a step's card holds what it makes: not while it runs, nor before it has. */
const made = (s: Session, d: Dropped) => !s.making.has(d.id) || (d.size > 0 && s.runs.get(d.id)?.state !== "running");

/** Whether a card can go now: its bytes are here, it has a place, and it is not there yet. */
export const sendable = (s: Session, plan: Plan, d: Dropped) => !d.away && made(s, d) && plan.routes.has(d.id) && s.sent.get(d.id)?.state !== "done";
