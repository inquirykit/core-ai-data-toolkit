// One open desk: its cards (files with their versions, texts, notes), where each stands, the step and the cards each
// was made from, where the admin sends each, and how each send and each step goes. A reducer, so every change is one a
// test can take; the board reads it, and what the reading (read/), the steps (steps/) and the sending (send/) find
// comes back through it. spec.ts turns it into what the service keeps and back.
import type { Extra } from "./read/facts";
import type { Dropped } from "./read/sniff";
import type { After } from "./send/after";
import { columnsOf, holdsRows, readRows } from "./steps/rows";
import { renamed, settingKey, versionName, type Setting } from "./shrink/targets";

/** Where a card that was sent is. */
export interface SentTo {
  workspace: string;
  name: string;
  /** Its file in the bucket; null for rows imported. */
  file_id: string | null;
}

/** How a card's send went: waiting its turn, going up, in, or refused. */
export type Sent =
  | { state: "waiting" }
  /** Going up, or (``note``) what follows once it is up: an import's rows being added. */
  | { state: "sending"; sent: number; total: number; note?: string }
  | { state: "done"; note: string; at: SentTo }
  | { state: "failed"; why: string };

/** A card of words: a text (written, or made by a step), or a note, which is never sent nor read by a step. */
export interface TextCard {
  id: string;
  kind: "text" | "note";
  name: string;
  text: string;
}

/** The step that makes a card: which, with which model, asked what. */
export interface Step {
  action: string;
  model: string;
  prompt: string;
}

/** What a card is made from. */
export interface Making {
  step: Step;
  /** A source changed since the step ran, or it has not run. */
  stale: boolean;
  /** The cards it is made from, in the order the step reads them. */
  sources: string[];
  /** What the step wrote was changed by hand: only running this very card writes over it (steps/order.ts). */
  edited?: boolean;
}

/** A file's versions after the original, each a tab, and the one open: 0 is the original. */
export interface Versions {
  list: { name: string; setting: Setting }[];
  open: number;
}

/** How a card's step goes, or went; not kept past the page. */
export type Run = { state: "running" } | { state: "done"; note: string } | { state: "failed"; why: string };

export interface At {
  x: number;
  y: number;
}

/** The most a desk holds (desks/spec.py, held to it by tests/test_vocabularies.py): past one its save is refused. */
export const MOST_CARDS = 1000;
export const MOST_TEXT = 200_000;
export const MOST_SOURCES = 100;
export const MOST_VERSIONS = 20;
export const MOST_FIELDS = 20;

export interface Session {
  title: string;
  files: Dropped[];
  texts: TextCard[];
  at: ReadonlyMap<string, At>;
  making: ReadonlyMap<string, Making>;
  versions: ReadonlyMap<string, Versions>;
  runs: ReadonlyMap<string, Run>;
  /** A card's place, when the admin chose it (or NOWHERE): the rules' place otherwise (route/). */
  chosen: ReadonlyMap<string, string>;
  /** The buckets made on this desk, by place id: never the rules' pick while it is open (route/rules.ts). */
  made: string[];
  /** Whether a file's version is sent with its original, over the remembered choice. */
  keep: ReadonlyMap<string, boolean>;
  /** The workflows to start once files are in their bucket, by id (send/after.ts). */
  after: ReadonlyMap<string, After>;
  sent: ReadonlyMap<string, Sent>;
}

export const EMPTY: Session = {
  title: "",
  files: [],
  texts: [],
  at: new Map(),
  making: new Map(),
  versions: new Map(),
  runs: new Map(),
  chosen: new Map(),
  made: [],
  keep: new Map(),
  after: new Map(),
  sent: new Map(),
};

export type Action =
  | { type: "title"; title: string }
  /** Files put on the desk, each at its place, with the version it opens with and, for one a step makes, the step. */
  | { type: "add"; files: Dropped[]; at: At[]; version?: (d: Dropped) => Setting | undefined; making?: Making }
  | { type: "write"; card: TextCard; at: At; making?: Making }
  | { type: "read"; id: string; extra: Extra }
  /** A file's bytes: found again, or (``made``) what its step made. ``whole``: they are all there is of it, so its versions go. */
  | { type: "arrived"; id: string; file: Dropped; made?: boolean; whole?: boolean }
  | { type: "gone"; id: string }
  | { type: "remove"; ids: string[] }
  /** Cards removed put back, as they were in ``from``. */
  | { type: "back"; ids: string[]; from: Session }
  | { type: "move"; at: [string, At][] }
  /** A text's words, typed, or (``made``) what its step wrote. */
  | { type: "text"; id: string; text: string; made?: boolean }
  /** The step of one card, or of several at once. */
  | { type: "step"; ids: string[]; step: Partial<Step> }
  /** A card made an input of a step's card, or taken from it. */
  | { type: "link"; from: string; to: string; off?: boolean }
  /** How a step goes. It is up to date (``stale`` false) from when it reads its sources, so what changes while it runs
   * marks it again; one that fails is as out of date as it was. */
  | { type: "run"; id: string; run: Run | null; stale?: boolean }
  /** Cards named anew; null gives a file back the name it was dropped with. */
  | { type: "rename"; names: [string, string | null][] }
  /** Files' own fields set, each of the names given (a value of null takes that field off). */
  | { type: "fields"; fields: [string, Record<string, string | null>][] }
  | { type: "choose"; ids: string[]; place: string | null }
  /** A bucket made with the New bucket dialog, and the cards sent there. */
  | { type: "made"; place: string; ids: string[] }
  /** The version with a setting opened, added first when the file has none like it. */
  | { type: "version"; id: string; setting: Setting }
  | { type: "open"; id: string; open: number }
  /** The open version's setting changed; one added when the original is open. */
  | { type: "set"; id: string; setting: Setting }
  | { type: "unversion"; id: string; index: number }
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

/** ``map`` without ``keys``; the map itself when it has none of them. */
function without<V>(map: ReadonlyMap<string, V>, keys: ReadonlySet<string>): ReadonlyMap<string, V> {
  return [...keys].some((k) => map.has(k)) ? new Map([...map].filter(([k]) => !keys.has(k))) : map;
}

/** Every card: the files, then the texts and notes. */
export const cardsOf = (s: Session): (Dropped | TextCard)[] => [...s.files, ...s.texts];
export const cardOf = (s: Session, id: string): Dropped | TextCard | undefined => s.files.find((d) => d.id === id) ?? s.texts.find((t) => t.id === id);

/** The card is on its way: what is sent of it, and where, cannot change until it is there or stopped. */
export const goingUp = (sent: Sent | undefined): boolean => sent?.state === "waiting" || sent?.state === "sending";

/** Each file marked when its bytes are those of a file before it. */
function marked(files: Dropped[]): Dropped[] {
  const seen = new Set<string>();
  return files.map((d) => {
    const duplicate = Boolean(d.sha256 && seen.has(d.sha256));
    if (d.sha256) seen.add(d.sha256);
    return duplicate === Boolean(d.duplicate) ? d : { ...d, duplicate };
  });
}

/** The cards made from ``id``, and those made from them. */
export function madeFrom(making: ReadonlyMap<string, Making>, id: string): Set<string> {
  const out = new Set<string>();
  const look = [id];
  for (let at = look.pop(); at !== undefined; at = look.pop()) {
    for (const [card, m] of making) {
      if (!m.sources.includes(at) || out.has(card)) continue;
      out.add(card);
      look.push(card);
    }
  }
  return out;
}

/** What a card shows changed: it is not as it was sent, and what is made from it is out of date. */
function changed(state: Session, id: string): Session {
  const later = madeFrom(state.making, id);
  const making = [...later].some((c) => !state.making.get(c)!.stale)
    ? new Map([...state.making].map(([c, m]) => [c, later.has(c) ? { ...m, stale: true } : m] as const))
    : state.making;
  return { ...state, making, sent: without(state.sent, new Set([id])) };
}

/** The versions of a file, changed by ``to``; the cards made from it are out of date when the open one is another. */
function versioned(state: Session, id: string, to: (v: Versions) => Versions): Session {
  if (goingUp(state.sent.get(id))) return state;
  const was = state.versions.get(id) ?? { list: [], open: 0 };
  const now = to(was);
  if (now === was) return state;
  const next = { ...state, versions: put(state.versions, id, now.list.length ? now : null) };
  const key = (v: Versions) => (v.open ? settingKey(v.list[v.open - 1].setting) : "");
  return key(was) === key(now) ? next : changed(next, id);
}

const opened = (v: Versions, setting: Setting): Versions => {
  if (setting.level === "original") return v.open ? { ...v, open: 0 } : v;
  const at = v.list.findIndex((x) => settingKey(x.setting) === settingKey(setting));
  if (at >= 0) return { ...v, open: at + 1 };
  if (v.list.length >= MOST_VERSIONS) return v;
  return { list: [...v.list, { name: versionName(setting), setting }], open: v.list.length + 1 };
};

export function session(state: Session, action: Action): Session {
  switch (action.type) {
    case "title":
      return { ...state, title: action.title };
    case "add": {
      const at = new Map(state.at);
      const versions = new Map(state.versions);
      const making = new Map(state.making);
      action.files.forEach((d, i) => {
        at.set(d.id, action.at[i]);
        const setting = action.version?.(d);
        if (setting && setting.level !== "original") versions.set(d.id, { list: [{ name: versionName(setting), setting }], open: 1 });
        if (action.making) making.set(d.id, action.making);
      });
      return { ...state, files: [...state.files, ...action.files], at, versions, making };
    }
    case "write":
      return {
        ...state,
        texts: [...state.texts, { ...action.card, text: action.card.text.slice(0, MOST_TEXT) }],
        at: put(state.at, action.card.id, action.at),
        making: action.making ? put(state.making, action.card.id, action.making) : state.making,
      };
    case "read":
      return { ...state, files: marked(state.files.map((d) => (d.id === action.id ? { ...d, ...action.extra, ready: true } : d))) };
    case "arrived": {
      const { id, file, made, whole } = action;
      // What a step made is named for what it is: the card was named before there was anything in it.
      const name = (d: Dropped) => (made && file.ext ? renamed(d.name, file.ext) : d.name);
      const files = state.files.map((d) => (d.id === id ? { ...file, id, name: name(d), folder: d.folder, fields: d.fields } : d));
      const next = { ...state, files, versions: whole ? put(state.versions, id, null) : state.versions };
      return made ? changed(next, id) : next;
    }
    case "gone":
      return { ...state, files: state.files.map((d) => (d.id === action.id ? { ...d, away: "gone" } : d)) };
    case "remove": {
      const ids = new Set(action.ids);
      const making = new Map([...without(state.making, ids)].map(([id, m]) => [id, m.sources.some((s) => ids.has(s)) ? { ...m, sources: m.sources.filter((s) => !ids.has(s)) } : m] as const));
      return {
        ...state,
        files: marked(state.files.filter((d) => !ids.has(d.id))),
        texts: state.texts.filter((t) => !ids.has(t.id)),
        at: without(state.at, ids),
        making,
        versions: without(state.versions, ids),
        runs: without(state.runs, ids),
        chosen: without(state.chosen, ids),
        keep: without(state.keep, ids),
        sent: without(state.sent, ids),
      };
    }
    case "back": {
      const ids = new Set(action.ids);
      const { from } = action;
      const join = <V>(now: ReadonlyMap<string, V>, was: ReadonlyMap<string, V>) => new Map([...now, ...[...was].filter(([id]) => ids.has(id))]);
      const here = new Set([...from.files, ...from.texts].map((c) => c.id).filter((id) => ids.has(id) || state.at.has(id)));
      // They get back their sources, and the cards made from them get them back, as far as those are still there.
      const making = new Map(state.making);
      for (const [id, m] of from.making) {
        if (ids.has(id) || (making.has(id) && m.sources.some((x) => ids.has(x)))) making.set(id, { ...m, sources: m.sources.filter((x) => here.has(x)) });
      }
      return {
        ...state,
        files: marked([...state.files, ...from.files.filter((d) => ids.has(d.id))]),
        texts: [...state.texts, ...from.texts.filter((t) => ids.has(t.id))],
        at: join(state.at, from.at),
        making,
        versions: join(state.versions, from.versions),
        chosen: join(state.chosen, from.chosen),
        keep: join(state.keep, from.keep),
        sent: join(state.sent, from.sent),
      };
    }
    case "move": {
      const at = new Map(state.at);
      for (const [id, p] of action.at) if (at.has(id)) at.set(id, p);
      return { ...state, at };
    }
    case "text": {
      const text = action.text.slice(0, MOST_TEXT);
      const { edited, ...m } = state.making.get(action.id) ?? {};
      // Emptied, there is nothing of the admin's to keep.
      const mine = !action.made && Boolean(text);
      const same = state.texts.find((t) => t.id === action.id)?.text === text;
      if (same && !(action.made && edited)) return state;
      const making = "step" in m ? put(state.making, action.id, { ...(m as Making), ...(mine && { edited: true }) }) : state.making;
      if (same) return { ...state, making };
      return changed({ ...state, making, texts: state.texts.map((t) => (t.id === action.id ? { ...t, text } : t)) }, action.id);
    }
    case "step": {
      // A card asked the same of the same model already is not out of date for it.
      const ids = new Set(action.ids.filter((id) => Object.entries(action.step).some(([k, v]) => state.making.get(id)?.step[k as keyof Step] !== v)));
      return { ...state, making: new Map([...state.making].map(([id, m]) => [id, ids.has(id) ? { ...m, step: { ...m.step, ...action.step }, stale: true } : m] as const)) };
    }
    case "link": {
      const m = state.making.get(action.to);
      if (!m || m.sources.includes(action.from) !== Boolean(action.off)) return state;
      if (!action.off && m.sources.length >= MOST_SOURCES) return state;
      // Nothing is made from itself, through others or not.
      if (!action.off && (action.from === action.to || madeFrom(state.making, action.to).has(action.from))) return state;
      const sources = action.off ? m.sources.filter((s) => s !== action.from) : [...m.sources, action.from];
      return { ...state, making: put(state.making, action.to, { ...m, sources, stale: true }) };
    }
    case "run": {
      const { id, run, stale } = action;
      const m = state.making.get(id);
      // Stopped or failed after the card was taken off: nothing is kept for it.
      if (!m) return state;
      return { ...state, runs: put(state.runs, id, run), making: stale === undefined || stale === m.stale ? state.making : put(state.making, id, { ...m, stale }) };
    }
    case "rename": {
      const to = new Map(action.names);
      return {
        ...state,
        files: state.files.map((d) => (to.has(d.id) ? { ...d, name: to.get(d.id) ?? d.file.name } : d)),
        texts: state.texts.map((t) => (to.get(t.id) ? { ...t, name: to.get(t.id)! } : t)),
      };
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
    case "choose": {
      const chosen = new Map(state.chosen);
      const moved = new Set<string>();
      for (const id of action.ids) {
        if (goingUp(state.sent.get(id))) continue;
        if (chosen.get(id) !== (action.place ?? undefined)) moved.add(id);
        if (action.place) chosen.set(id, action.place);
        else chosen.delete(id);
      }
      return { ...state, chosen, sent: without(state.sent, moved) };
    }
    case "made": {
      const next = session(state, { type: "choose", ids: action.ids, place: action.place });
      return next.made.includes(action.place) ? next : { ...next, made: [...next.made, action.place] };
    }
    case "version":
      return versioned(state, action.id, (v) => opened(v, action.setting));
    case "open":
      return versioned(state, action.id, (v) => (v.open === action.open || action.open > v.list.length ? v : { ...v, open: action.open }));
    case "set":
      return versioned(state, action.id, (v) =>
        v.open ? { ...v, list: v.list.map((x, i) => (i === v.open - 1 ? { name: x.name === versionName(x.setting) ? versionName(action.setting) : x.name, setting: action.setting } : x)) } : opened(v, action.setting),
      );
    case "unversion":
      return versioned(state, action.id, (v) => ({
        list: v.list.filter((_, i) => i !== action.index - 1),
        open: v.open === action.index ? 0 : v.open > action.index ? v.open - 1 : v.open,
      }));
    case "keep":
      return { ...state, keep: put(state.keep, action.id, action.keep) };
    case "after":
      return { ...state, after: put(state.after, action.id, action.after) };
    case "sent":
      return { ...state, sent: put(state.sent, action.id, action.sent) };
  }
}

/** The setting each file's open version is made by; none for one whose original is open. */
export function settingsOf(versions: ReadonlyMap<string, Versions>): ReadonlyMap<string, Setting> {
  return new Map([...versions].filter(([, v]) => v.open).map(([id, v]) => [id, v.list[v.open - 1].setting]));
}

const TEXT_FILES = new WeakMap<TextCard, Dropped>();

/** A text, or the rows it holds, as the file it is sent as: the same one while its words and its name are the same. */
export function asFile(t: TextCard): Dropped {
  let d = TEXT_FILES.get(t);
  if (!d) {
    const rows = holdsRows(t.name) ? readRows(t.text) : null;
    const file = new File([t.text], t.name, { type: rows ? "application/jsonl" : "text/plain" });
    const is = rows
      ? { ext: "jsonl", group: "data" as const, kind: "JSON Lines", facts: [["Rows", String(rows.length)]] as [string, string][], list: { label: "Fields of the rows", items: columnsOf(rows) } }
      : { ext: "txt", group: "text" as const, kind: "Text", facts: [] };
    d = { id: t.id, file, name: t.name, size: file.size, told: "extension", ready: true, ...is };
    TEXT_FILES.set(t, d);
  }
  return d;
}
