// One upload: the files dropped (each under the name it goes up as), where the admin put each, the buckets made on the board, a file's own size and
// whether its original is sent too, the workflows to run once the files are in, and how each send went. A reducer, so every change is one step a test can take; the board
// reads it, and what the reading (read/) and the sending (send/) find comes back through it.
import type { Extra } from "./read/facts";
import type { Dropped } from "./read/sniff";
import type { After } from "./send/after";
import type { Setting } from "./shrink/targets";

/** How a file's send went: waiting its turn, going up, in, or refused. */
export type Sent =
  | { state: "waiting" }
  /** Going up, or (``note``) what follows once it is up: an import's rows being added. */
  | { state: "sending"; sent: number; total: number; note?: string }
  | { state: "done"; note: string }
  | { state: "failed"; why: string };

export interface Session {
  files: Dropped[];
  /** A file's place, when the admin chose it: the rules' place otherwise (route/). */
  chosen: ReadonlyMap<string, string>;
  /** The buckets made on this board, by place id: shown, empty or not, and never the rules' pick (route/rules.ts). */
  made: string[];
  /** A file's own size, over its kind's. */
  sizes: ReadonlyMap<string, Setting>;
  /** Whether a file made smaller is sent with its original, over the kinds' choice. */
  keep: ReadonlyMap<string, boolean>;
  /** The workflows to start once files are in their bucket, by id (send/after.ts). */
  after: ReadonlyMap<string, After>;
  sent: ReadonlyMap<string, Sent>;
}

export const EMPTY: Session = { files: [], chosen: new Map(), made: [], sizes: new Map(), keep: new Map(), after: new Map(), sent: new Map() };

export type Action =
  | { type: "add"; files: Dropped[] }
  | { type: "read"; id: string; extra: Extra }
  | { type: "remove"; id: string }
  /** Files named anew; null gives one back the name it was dropped with. */
  | { type: "rename"; names: [string, string | null][] }
  /** Files' own fields set, each of the names given (a value of null takes that field off). */
  | { type: "fields"; fields: [string, Record<string, string | null>][] }
  | { type: "clear" }
  | { type: "choose"; ids: string[]; place: string | null }
  /** A bucket made with the New bucket dialog, and the files put in it. */
  | { type: "made"; place: string; ids: string[] }
  | { type: "size"; id: string; setting: Setting | null }
  | { type: "keep"; id: string; keep: boolean | null }
  /** A workflow to start once files are in, or (null) not. */
  | { type: "after"; id: string; after: After | null }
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
    case "rename": {
      const to = new Map(action.names);
      return { ...state, files: state.files.map((d) => (to.has(d.id) ? { ...d, name: to.get(d.id) ?? d.file.name } : d)) };
    }
    case "fields": {
      const to = new Map(action.fields);
      return {
        ...state,
        files: state.files.map((d) => {
          const set = to.get(d.id);
          if (!set) return d;
          const fields = Object.fromEntries(Object.entries({ ...d.fields, ...set }).filter((e): e is [string, string] => e[1] !== null));
          return { ...d, fields: Object.keys(fields).length ? fields : undefined };
        }),
      };
    }
    case "clear":
      return EMPTY;
    case "choose": {
      const chosen = new Map(state.chosen);
      for (const id of action.ids) {
        if (action.place) chosen.set(id, action.place);
        else chosen.delete(id);
      }
      return { ...state, chosen };
    }
    case "made": {
      const chosen = new Map(state.chosen);
      for (const id of action.ids) chosen.set(id, action.place);
      return { ...state, chosen, made: state.made.includes(action.place) ? state.made : [...state.made, action.place] };
    }
    case "size":
      return { ...state, sizes: put(state.sizes, action.id, action.setting) };
    case "keep":
      return { ...state, keep: put(state.keep, action.id, action.keep) };
    case "after":
      return { ...state, after: put(state.after, action.id, action.after) };
    case "sent":
      return { ...state, sent: put(state.sent, action.id, action.sent) };
  }
}
