// Files on their way to a desk: dropped or pasted on any page of /admin, or picked with a page's own Upload button. They
// wait here until a desk is open to take them, which Drop.tsx sees to, with the place of the page they came from.
import type { At } from "./session";

export interface Incoming {
  files: File[];
  /** The folders each file was in, for those dropped in one. */
  folders?: ReadonlyMap<File, string>;
  /** Where in the window they were dropped, when a desk was open there. */
  client?: At;
  /** The bucket or table of the page they were dropped on: where they most likely go. */
  here?: { workspace?: string; table?: string };
}

let waiting: Incoming[] = [];
const listeners = new Set<() => void>();

export function hand(drop: Incoming): void {
  if (!drop.files.length) return;
  waiting.push(drop);
  listeners.forEach((tell) => tell());
}

/** What waits, taken: each drop goes to one desk. */
export function taken(): Incoming[] {
  const drops = waiting;
  waiting = [];
  return drops;
}

/** ``tell`` is called each time files are handed over, until the reply is. */
export function onIncoming(tell: () => void): () => void {
  listeners.add(tell);
  return () => void listeners.delete(tell);
}
