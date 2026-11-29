// One upload: the files dropped, where the admin put each, the new buckets the admin made, a file's own size and
// whether its original is sent too, and how each send went. A reducer, so every change is one step a test can take; the board
// reads it, and what the reading (read/) and the sending (send/) find comes back through it.
import type { Extra } from "./read/facts";
import type { Dropped } from "./read/sniff";
import type { Place } from "./route/rules";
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
  /** The new buckets the admin made with the dialog, in the order made: made on Upload, each before its first file. */
  newBuckets: Place[];
  /** The one of them named for the new bucket files go to when there is no bucket; null while that one is uploads. */
  fallback: string | null;
  /** A file's own size, over its kind's. */
  sizes: ReadonlyMap<string, Setting>;
  /** Whether a file made smaller is sent with its original, over the kinds' choice. */
  keep: ReadonlyMap<string, boolean>;
  sent: ReadonlyMap<string, Sent>;
}

export const EMPTY: Session = { files: [], chosen: new Map(), newBuckets: [], fallback: null, sizes: new Map(), keep: new Map(), sent: new Map() };

export type Action =
  | { type: "add"; files: Dropped[] }
  | { type: "read"; id: string; extra: Extra }
  | { type: "remove"; id: string }
  | { type: "clear" }
  | { type: "choose"; ids: string[]; place: string | null }
  /**
   * The new bucket dialog's answer: ``place`` (a new bucket, or a bucket there already) takes the files ``ids``. When
   * it renames the new bucket ``from`` (or moves it to another workspace), it takes that one's place and its files.
   */
  | { type: "bucket"; place: Place; ids: string[]; from?: string }
  /** A new bucket taken off the board: the files put in it go back to the rules' places. */
  | { type: "unbucket"; id: string }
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
      return EMPTY;
    case "choose": {
      const chosen = new Map(state.chosen);
      for (const id of action.ids) {
        if (action.place) chosen.set(id, action.place);
        else chosen.delete(id);
      }
      return { ...state, chosen };
    }
    case "bucket": {
      const { place, ids, from } = action;
      const at = state.newBuckets.findIndex((p) => p.id === from);
      const newBuckets = state.newBuckets.filter((p) => p.id !== from && p.id !== place.id);
      if (place.kind === "new-bucket") newBuckets.splice(at < 0 ? newBuckets.length : Math.min(at, newBuckets.length), 0, place);
      const chosen = new Map(state.chosen);
      if (from) for (const [id, p] of chosen) if (p === from) chosen.set(id, place.id);
      for (const id of ids) chosen.set(id, place.id);
      // The new bucket renamed is the one files go to when there is no bucket (uploads, not one made here, or the one
      // named for it): the name given is that one's from now on.
      const renamesFallback = from !== undefined && (at < 0 || from === state.fallback);
      const fallback = renamesFallback ? (place.kind === "new-bucket" ? place.id : null) : state.fallback;
      return { ...state, newBuckets, chosen, fallback };
    }
    case "unbucket":
      return {
        ...state,
        newBuckets: state.newBuckets.filter((p) => p.id !== action.id),
        chosen: new Map([...state.chosen].filter(([, p]) => p !== action.id)),
        fallback: state.fallback === action.id ? null : state.fallback,
      };
    case "size":
      return { ...state, sizes: put(state.sizes, action.id, action.setting) };
    case "keep":
      return { ...state, keep: put(state.keep, action.id, action.keep) };
    case "sent":
      return { ...state, sent: put(state.sent, action.id, action.sent) };
  }
}
