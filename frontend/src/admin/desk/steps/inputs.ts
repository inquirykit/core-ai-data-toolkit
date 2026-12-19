// What the desk's cards are to the steps, and the model a step starts with: the last one used for its task here, else the
// one that is loaded. None otherwise: a model is several gigabytes to load, so the admin says which.
import type { Schemas } from "../../../shared/api";
import { readLocal, writeLocal } from "../../../shared/storage";
import { cardOf, type Session } from "../session";
import type { Input } from "./steps";

/** What a card is to a step; null for a note, or a card that is not there. */
export function inputOf(s: Session, id: string): Input | null {
  const card = cardOf(s, id);
  if (!card) return null;
  if ("file" in card) return card.group;
  return card.kind === "text" ? "text-card" : null;
}

const STORED = "desk.models";

export function modelFor(tasks: string[], catalog: Schemas["CatalogTask"][]): string {
  if (!tasks.length) return "";
  const used = readLocal<Record<string, string>>(STORED);
  const listed = catalog.filter((c) => tasks.includes(c.task));
  const last = tasks.map((t) => used[t]).find((m) => m && listed.some((c) => c.any_id || c.models.some((x) => x.id === m)));
  return last ?? listed.flatMap((c) => c.models).find((m) => m.status === "loaded")?.id ?? "";
}

export const rememberModel = (task: string, model: string) => writeLocal(STORED, { ...readLocal<Record<string, string>>(STORED), [task]: model });
