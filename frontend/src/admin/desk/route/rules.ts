// Where a card could go, and where it goes. Nothing is sent anywhere the admin did not say: a card goes to the place
// chosen for it, or to the bucket or table whose page the file was dropped on. For one without, the rules suggest a
// place when what the service holds gives a good reason, for the admin to take: a table whose fields match the rows'
// columns, or a bucket whose name fits the kind of file. A poor reason (it is the first bucket) is none, and nothing is
// suggested. Each comes with why, and what to look at before it is sent: the file is in that bucket already, it is a
// model's weights, or the place chosen for it has gone.
import type { Schemas } from "../../../shared/api";
import { DEFAULT_WORKSPACE, MAX_NAME, NAME_PATTERN } from "../../data/data";
import { GROUP, type Dropped, type GroupKey } from "../read/sniff";

type WorkspaceEntry = Schemas["WorkspaceEntry"];

export type PlaceKind = "bucket" | "table" | "new-table";

export interface Place {
  id: string;
  kind: PlaceKind;
  workspace: string;
  name: string;
}

export interface Route {
  /** Where it goes; none: it stays on the desk. */
  place?: string;
  /** Where it could go, while it stays: for the admin to take. */
  suggested?: string;
  /** Why it goes there, or could. */
  why?: string;
  /** What to look at before it is sent. */
  warn?: string;
}

/** What the rules read of the service. */
export interface Known {
  workspaces: WorkspaceEntry[];
  /** Each table's fields by "workspace/table", for the workspaces read so far. */
  fields: Map<string, string[]>;
  /** The files found in a bucket, by "workspace/bucket": SHA-256 (its own, or its original's) to the file's name. */
  files: Map<string, Map<string, string>>;
}

/** The choice of no place: the card stays on the desk, whatever page it was dropped on. */
export const NOWHERE = "nowhere";

export const place = (kind: PlaceKind, workspace: string, name: string): Place => ({ id: `${kind}:${workspace}/${name}`, kind, workspace, name });
/** The place an id names ("bucket:crm/photos"), there or not. */
export function placeOf(id: string): Place | null {
  const [, kind, workspace, name] = /^(bucket|table|new-table):([^/]+)\/(.+)$/.exec(id) ?? [];
  return kind ? place(kind as PlaceKind, workspace, name) : null;
}

export const placeLabel = (p: Place) => `${p.workspace} / ${p.name}`;

/** Words in a bucket's name, one or many of them, that say it holds a kind of file. */
const WORDS: Record<GroupKey, string[]> = {
  image: ["image", "img", "photo", "picture", "pic", "screenshot", "media"],
  audio: ["audio", "sound", "voice", "recording", "call", "podcast", "memo", "media"],
  video: ["video", "clip", "movie", "footage", "media"],
  document: ["doc", "document", "pdf", "paper", "report", "contract", "invoice"],
  data: ["data", "dataset", "csv", "raw", "export"],
  text: ["text", "note", "code", "script", "prompt", "doc", "document"],
  archive: ["archive", "zip", "backup"],
  model: ["model", "weight", "checkpoint"],
  other: [],
};

/** Its rows can be imported into a table (POST .../_import reads CSV, TSV, JSON Lines and a JSON list). */
export const importable = (d: Dropped) =>
  ["CSV table", "TSV table", "JSON Lines"].includes(d.kind) || (d.kind === "JSON" && d.list?.label === "Fields of the first item");

const norm = (s: string) => s.toLowerCase().replace(/[^a-z0-9]/g, "");

/** How well a file's columns fit a table's fields: the share they have in common, and the count. */
export function columnFit(columns: string[], fields: string[]): { score: number; matched: number; of: number } {
  const cols = new Set(columns.map(norm).filter((c) => c && c !== "id"));
  const have = new Set(fields.map(norm));
  if (!cols.size || !have.size) return { score: 0, matched: 0, of: cols.size };
  let matched = 0;
  for (const c of cols) if (have.has(c)) matched++;
  return { score: (2 * matched) / (cols.size + have.size), matched, of: cols.size };
}

/** A table name made from a file's name: letters, digits and single underscores, starting with a letter. */
export function tableName(fileName: string): string {
  const stem = fileName.replace(/\.[^.]+$/, "").toLowerCase();
  let name = stem.replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
  if (!/^[a-z]/.test(name)) name = `t_${name}`;
  return name.slice(0, 48).replace(/_+$/, "") || "rows";
}

const HOLDINGS = new WeakMap<readonly WorkspaceEntry[], { buckets: Place[]; tables: Place[] }>();

/** The admin's buckets and tables, by workspace; none that something else keeps. Every card asks, so listed once. */
function holdings({ workspaces }: Known): { buckets: Place[]; tables: Place[] } {
  let found = HOLDINGS.get(workspaces);
  if (!found) {
    const open = workspaces.filter((w) => !w.managed).flatMap((w) => w.tables.filter((t) => !t.kept).map((t) => place(t.bucket ? "bucket" : "table", w.name, t.name)));
    found = { buckets: open.filter((p) => p.kind === "bucket"), tables: open.filter((p) => p.kind === "table") };
    HOLDINGS.set(workspaces, found);
  }
  return found;
}

const isOurs = (known: Known, workspace?: string) => known.workspaces.some((w) => w.name === workspace && !w.managed);

/** Where something new is made: the workspace of the page (``here``), unless something else keeps it; else the default one. */
export const homeWorkspace = (known: Known, here: Dropped["here"]) => (isOurs(known, here?.workspace) ? here!.workspace! : DEFAULT_WORKSPACE);

/** The table or bucket of a workspace with a name, as the database matches names: ignoring case. */
const tableIn = (known: Known, workspace: string, name: string) =>
  known.workspaces.find((w) => w.name === workspace)?.tables.find((t) => t.name.toLowerCase() === name.toLowerCase());

/** The names of a workspace's tables and buckets, in lower case. */
const namesIn = (known: Known, workspace: string) => new Set(known.workspaces.find((w) => w.name === workspace)?.tables.map((t) => t.name.toLowerCase()) ?? []);

/** The new table a file's rows would make: named for the file, past the names its workspace has. */
function newTableFor(d: Dropped, known: Known): Place {
  const workspace = homeWorkspace(known, d.here);
  return place("new-table", workspace, freeName(known, workspace, tableName(d.name)));
}

/** The file is in this bucket already, by its hash or as a smaller copy's original: said on its route. */
function alreadyIn(d: Dropped, p: Place, known: Known): string | undefined {
  const there = d.sha256 && known.files.get(`${p.workspace}/${p.name}`)?.get(d.sha256);
  return there ? `Already in ${p.name} as ${there}` : undefined;
}

/** The bucket or table whose page a file was dropped on, when it takes the file: any bucket, and a table for rows. */
function droppedOn(d: Dropped, known: Known): { place: Place; why: string } | null {
  const { buckets, tables } = holdings(known);
  const at = (p: Place) => p.workspace === d.here?.workspace && p.name === d.here.table;
  const bucket = buckets.find(at);
  if (bucket) return { place: bucket, why: "The bucket whose page you dropped it on" };
  const table = importable(d) ? tables.find(at) : undefined;
  return table ? { place: table, why: `The table whose page you dropped it on; ${fitWords(d, known, table)}` } : null;
}

const fitOf = (d: Dropped, known: Known, t: Place) => columnFit(d.list?.items ?? [], known.fields.get(`${t.workspace}/${t.name}`) ?? []);
function fitWords(d: Dropped, known: Known, t: Place): string {
  const { matched, of } = fitOf(d, known, t);
  const rows = d.facts.find(([label]) => label === "Rows")?.[1];
  return `${matched} of ${of} columns match its fields${rows ? `; ${rows} rows` : ""}`;
}

/** The words of a name, one for many: "myPhotos_2026" is my, photo. Whole ones: "topics" is no pic. */
const wordsIn = (name: string) =>
  name
    .replace(/([a-z])([A-Z])/g, "$1 $2")
    .toLowerCase()
    .split(/[^a-z]+/)
    .flatMap((w) => [w, w.replace(/s$/, "")]);

/** How much of a table's fields and of the rows' columns must be the same for it to be suggested. */
const FITS = 0.5;

/** Where a card could well go, and why; null when there is no good reason for any place. */
export function suggest(d: Dropped, known: Known): { place: Place; why: string } | null {
  const { buckets, tables } = holdings(known);
  // A card its step has not made yet holds nothing to go by.
  if (!d.size) return null;
  if (importable(d)) {
    const [best] = tables.map((t) => ({ t, score: fitOf(d, known, t).score })).sort((a, b) => b.score - a.score);
    return best && best.score >= FITS ? { place: best.t, why: fitWords(d, known, best.t) } : null;
  }
  const named = buckets.find((b) => wordsIn(b.name).some((w) => WORDS[d.group].includes(w)));
  return named ? { place: named, why: `Its name, “${named.name}”, fits ${GROUP[d.group].label.toLowerCase()}` } : null;
}

/** Every place a card could be sent to: the buckets, and for rows the tables and a new one. */
export function choices(d: Dropped, known: Known): Place[] {
  const { buckets, tables } = holdings(known);
  return importable(d) ? [...buckets, ...tables, newTableFor(d, known)] : buckets;
}

/** A bucket's name made from words: letters, digits and single underscores, starting with a letter. */
export function bucketName(words: string): string {
  let name = words.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, MAX_NAME);
  if (name && !/^[a-z]/.test(name)) name = `b_${name}`;
  return name || "uploads";
}

/** The first name past those a workspace has (its tables and buckets). */
function freeName(known: Known, workspace: string, base: string): string {
  const taken = namesIn(known, workspace);
  let name = base;
  for (let n = 2; taken.has(name); n++) name = `${base}_${n}`;
  return name;
}

/** The name the dialog offers for a new bucket: its files' kind ("images"), when they are of one, else uploads; free. */
export function suggestName(known: Known, workspace: string, groups: GroupKey[]): string {
  const kinds = [...new Set(groups)];
  return freeName(known, workspace, kinds.length === 1 && kinds[0] !== "other" ? bucketName(GROUP[kinds[0]].label) : "uploads");
}

/** What a name typed for a new bucket comes to in a workspace: the bucket to make (as it will be), one there already, or why not. */
export type Naming = { make: Place } | { use: Place } | { refused: string };

const NAME = new RegExp(`^(?:${NAME_PATTERN})$`);

export function nameBucket(known: Known, workspace: string, typed: string): Naming {
  const name = typed.trim();
  if (!name) return { refused: "Give it a name" };
  if (name.length > MAX_NAME || !NAME.test(name)) return { refused: `Up to ${MAX_NAME} letters, digits and single underscores, starting with a letter` };
  const t = tableIn(known, workspace, name);
  if (t?.bucket && !t.kept) return { use: place("bucket", workspace, t.name) };
  if (t) return { refused: t.bucket ? `${workspace} / ${t.name} is kept by something else: choose another name` : `${workspace} has a table called ${t.name}: choose another name` };
  return { make: place("bucket", workspace, name) };
}

/** The place chosen for a card, while it can go there; else why it cannot. */
function chosenPlace(d: Dropped, known: Known, id: string): { place: Place } | { warn: string } {
  const p = placeOf(id);
  if (p?.kind === "new-table") {
    // By its own name, whatever the card is called now. One made since is not the table that was chosen: rows go into
    // it only when the admin says so.
    if (tableIn(known, p.workspace, p.name)) return { warn: `${placeLabel(p)} has been made since it was chosen as a new table: choose it to add the rows there` };
    if (importable(d) && isOurs(known, p.workspace)) return { place: p };
  }
  const open = choices(d, known).find((c) => c.id === id);
  return open ? { place: open } : { warn: `${p ? placeLabel(p) : id}, chosen for it, is not there any more` };
}

/** Where a card goes: the place chosen for it, else the one whose page it was dropped on; else what is suggested. */
export function routeOf(d: Dropped, known: Known, chosen?: string): Route {
  const look = (p?: Place) => (p && alreadyIn(d, p, known)) ?? (d.group === "model" ? "Weights load from a model folder or the Hub, not a bucket" : undefined);
  const route = (r: Route, warn?: string): Route => (warn ? { ...r, warn } : r);
  const picked = chosen && chosen !== NOWHERE ? chosenPlace(d, known, chosen) : null;
  if (picked && "place" in picked) return route({ place: picked.place.id, why: "Chosen on this desk" }, look(picked.place));
  const on = chosen ? null : droppedOn(d, known);
  if (on) return route({ place: on.place.id, why: on.why }, look(on.place));
  const s = suggest(d, known);
  return route(s ? { suggested: s.place.id, why: s.why } : {}, picked?.warn ?? look(s?.place));
}

export interface Plan {
  /** The places cards go to, in the order the cards first name them. */
  places: Place[];
  routes: Map<string, Route>;
}

/** Each card's route (``chosen``: card id to place id), and the places used. */
export function plan(items: Dropped[], known: Known, chosen: ReadonlyMap<string, string>): Plan {
  const routes = new Map(items.map((d) => [d.id, routeOf(d, known, chosen.get(d.id))]));
  const places = new Map([...routes.values()].flatMap((r) => (r.place ? [[r.place, placeOf(r.place)!]] : [])));
  return { places: [...places.values()], routes };
}

/** The places suggested for these cards, with the cards each is suggested for. */
export function suggestedFor({ routes }: Plan, ids: readonly string[]): Map<string, string[]> {
  const by = new Map<string, string[]>();
  for (const id of ids) {
    const to = routes.get(id)?.suggested;
    if (to) by.set(to, [...(by.get(to) ?? []), id]);
  }
  return by;
}
