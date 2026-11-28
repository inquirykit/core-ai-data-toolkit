// One upload: the files dropped, where the admin put each, the new bucket's name, a file's own size and whether its
// original is sent too, and how each send went. A reducer, so every change is one step a test can take; the board
// reads it, and what the reading (read/) and the sending (send/) find comes back through it.
import type { Extra } from "./read/facts";
import type { Dropped } from "./read/sniff";
import type { Setting } from "./shrink/targets";

/** How a file's send went: waiting its turn, going up, in, or refused. */
export type Sent = { state: "waiting" } | { state: "sending"; sent: number; total: number } | { state: "done"; note: string } | { state: "failed"; why: string };

export interface Session {
  files: Dropped[];
  /** A file's place, when the admin chose it: the rules' place otherwise (route/). */
  chosen: ReadonlyMap<string, string>;
  /** What was typed for the new bucket's name. */
  newName: string;
  /** A file's own size, over its kind's. */
  sizes: ReadonlyMap<string, Setting>;
  /** Whether a file made smaller is sent with its original, over the kinds' choice. */
  keep: ReadonlyMap<string, boolean>;
  sent: ReadonlyMap<string, Sent>;
}

export const EMPTY: Session = { files: [], chosen: new Map(), newName: "uploads", sizes: new Map(), keep: new Map(), sent: new Map() };

export type Action =
  | { type: "add"; files: Dropped[] }
  | { type: "read"; id: string; extra: Extra }
  | { type: "remove"; id: string }
  | { type: "clear" }
  | { type: "choose"; ids: string[]; place: string | null }
  /** The new bucket's name typed, and its place's id before and after: the files in it stay in it. */
  | { type: "rename"; typed: string; from: string; to: string }
  | { type: "size"; id: string; setting: Setting | null }
  | { type: "keep"; id: string; keep: boolean | null }
  | { type: "sent"; id: string; sent: Sent };

/** ``map`` with ``key`` set to ``value``, or taken out for null. */
function put<V>(map: ReadonlyMap<string, V>, key: string, value: V | null): ReadonlyMap<string, V> {
  const next = new Map(map);
  if (value === null) next.delete(key);
  else next.set(key, value);
  return next;
}

/** Each file marked when its bytes are those of a file dropped before it. */
function marked(files: Dropped[]): Dropped[] {
  const seen = new Set<string>();
  return files.map((d) => {
    const duplicate = Boolean(d.sha256 && seen.has(d.sha256));
    if (d.sha256) seen.add(d.sha256);
    return duplicate === Boolean(d.duplicate) ? d : { ...d, duplicate };
  });
}

export function session(state: Session, action: Action): Session {
  switch (action.type) {
    case "add":
      return { ...state, files: [...state.files, ...action.files] };
    case "read":
      return { ...state, files: marked(state.files.map((d) => (d.id === action.id ? { ...d, ...action.extra, ready: true } : d))) };
    case "remove": {
      const { id } = action;
      return {
        ...state,
        files: marked(state.files.filter((d) => d.id !== id)),
        chosen: put(state.chosen, id, null),
        sizes: put(state.sizes, id, null),
        keep: put(state.keep, id, null),
        sent: put(state.sent, id, null),
      };
    }
    case "clear":
      return { ...EMPTY, newName: state.newName };
    case "choose": {
      const chosen = new Map(state.chosen);
      for (const id of action.ids) {
        if (action.place) chosen.set(id, action.place);
        else chosen.delete(id);
      }
      return { ...state, chosen };
    }
    case "rename": {
      const { from, to } = action;
      const chosen = from === to ? state.chosen : new Map([...state.chosen].map(([id, p]) => [id, p === from ? to : p]));
      return { ...state, newName: action.typed, chosen };
    }
    case "size":
      return { ...state, sizes: put(state.sizes, action.id, action.setting) };
    case "keep":
      return { ...state, keep: put(state.keep, action.id, action.keep) };
    case "sent":
      return { ...state, sent: put(state.sent, action.id, action.sent) };
  }
}
