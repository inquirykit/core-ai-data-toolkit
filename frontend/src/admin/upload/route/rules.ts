// Where each dropped file should go, and why. The rules read what the service already holds (the admin's buckets and
// tables, their fields, the files in a bucket, the models it lists) and the page the files were dropped on, and
// answer a place for each file with a reason in a few words, what could run on it once it is there, and what to look
// at before it is sent. Every file goes somewhere: one that should not go up is removed from the board by the admin.
// An admin's own choice for a file wins over the rules, and the new buckets the admin makes (named, in a workspace)
// are places like the others; none is made on the service before Upload.
//
// The rules, in order:
//   rows (CSV, TSV, JSON Lines, a JSON list)   -> the table whose fields match its columns best, else the table
//                                                 dropped on, else a new table
//   anything else                              -> the bucket dropped on, else one whose name fits the kind, else the
//                                                 workspace's, else one named for anything (inbox), else any, else a
//                                                 new one (uploads, or the name the admin gave it); said when it is
//                                                 there already, or is a model's weights
import type { Schemas } from "../../../shared/api";
import { fmtInt } from "../../../shared/format";
import { DEFAULT_WORKSPACE, MAX_NAME, NAME_PATTERN } from "../../data/data";
import { GROUP, type Dropped, type GroupKey } from "../read/sniff";

type WorkspaceEntry = Schemas["WorkspaceEntry"];

export type PlaceKind = "bucket" | "table" | "new-table" | "new-bucket";

export interface Place {
  id: string;
  kind: PlaceKind;
  workspace: string;
  name: string;
}

export interface Next {
  task: string;
  label: string;
  /** The first model the service lists for the task; none when it lists none. */
  model?: string;
}

export interface Route {
  place: string;
  why: string;
  next?: Next;
  /** What to look at before it is sent: it is in its bucket already, or is a model's weights. */
  warn?: string;
  /** The admin chose it, not the rules. */
  chosen?: boolean;
}

/** What the rules read of the service and the page, and the new buckets the admin made on the board. */
export interface Known {
  /** The page's workspace and table ("#/data/app/inbox"). */
  here: { workspace?: string; table?: string };
  workspaces: WorkspaceEntry[];
  /** Each table's fields by "workspace/table", for the workspaces read so far. */
  fields: Map<string, string[]>;
  /** The files found in a bucket, by "workspace/bucket": SHA-256 (its own, or its original's) to the file's name. */
  files: Map<string, Map<string, string>>;
  catalog: Record<string, string[]>;
  /** The new buckets the admin made with the board's dialog, in the order made; each is made on Upload, before its first file. */
  newBuckets: Place[];
  /** The one of them the admin named for the new bucket files go to when there is no bucket (else it is uploads). */
  fallback: string | null;
}

const place = (kind: PlaceKind, workspace: string, name: string): Place => ({ id: `${kind}:${workspace}/${name}`, kind, workspace, name });
export const placeLabel = (p: Place) => `${p.workspace} / ${p.name}`;

/** Words in a bucket's name that say it holds a kind of file. */
const WORDS: Record<GroupKey, string[]> = {
  image: ["image", "img", "photo", "picture", "pic", "screenshot", "media"],
  audio: ["audio", "sound", "voice", "recording", "call", "podcast", "memo", "media"],
  video: ["video", "clip", "movie", "footage", "media"],
  document: ["doc", "pdf", "paper", "report", "contract", "invoice"],
  data: ["data", "dataset", "csv", "raw", "export"],
  text: ["text", "note", "code", "script", "prompt", "doc"],
  archive: ["archive", "zip", "backup"],
  model: ["model", "weight", "checkpoint"],
  other: [],
};

/** Words in a bucket's name that say it takes any file. */
const GENERAL = ["inbox", "upload", "incoming", "files", "misc", "general", "drop"];

/** What could run on a file of the group once it is uploaded: a task the service has models for. */
const NEXT: Partial<Record<GroupKey, { task: string; label: string }>> = {
  audio: { task: "speech-to-text", label: "Transcribe" },
  image: { task: "vision-language", label: "Describe" },
  document: { task: "embedding", label: "Read and embed its text" },
  text: { task: "embedding", label: "Embed" },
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

/** The admin's buckets and tables, by workspace; none that something else keeps. */
export function holdings(known: Known) {
  const buckets: Place[] = [];
  const tables: Place[] = [];
  for (const w of known.workspaces) {
    if (w.managed) continue;
    for (const t of w.tables) {
      if (t.kept) continue;
      (t.bucket ? buckets : tables).push(place(t.bucket ? "bucket" : "table", w.name, t.name));
    }
  }
  return { buckets, tables };
}

/** Where something new is made: the page's workspace, unless something else keeps it; else the default one. */
export const homeWorkspace = (known: Known) =>
  known.workspaces.some((w) => w.name === known.here.workspace && !w.managed) ? known.here.workspace! : DEFAULT_WORKSPACE;

/** The table or bucket of a workspace with a name, as the database matches names: ignoring case. */
const tableIn = (known: Known, workspace: string, name: string) =>
  known.workspaces.find((w) => w.name === workspace)?.tables.find((t) => t.name.toLowerCase() === name.toLowerCase());

/** The names of a workspace's tables and buckets, in lower case. */
const namesIn = (known: Known, workspace: string) => new Set(known.workspaces.find((w) => w.name === workspace)?.tables.map((t) => t.name.toLowerCase()) ?? []);

/** What holds a new place's name already: a bucket (a new bucket's files go into it) or a table (it cannot be made). */
export function takenBy(known: Known, p: Place): "bucket" | "table" | null {
  if (p.kind !== "new-bucket" && p.kind !== "new-table") return null;
  const t = tableIn(known, p.workspace, p.name);
  return t ? (t.bucket ? "bucket" : "table") : null;
}

/** The new table a file's rows would make: named for the file, past the names its workspace has. */
function newTableFor(d: Dropped, known: Known): Place {
  const workspace = homeWorkspace(known);
  const taken = namesIn(known, workspace);
  let name = tableName(d.name);
  for (let n = 2; taken.has(name); n++) name = `${tableName(d.name)}_${n}`;
  return place("new-table", workspace, name);
}

/** The file is in this bucket already, by its hash or as a smaller copy's original: said on its route. */
function alreadyIn(d: Dropped, p: Place, known: Known): string | undefined {
  const there = d.sha256 && known.files.get(`${p.workspace}/${p.name}`)?.get(d.sha256);
  return there ? `Already in ${p.name} as ${there}` : undefined;
}

function bucketFor(group: GroupKey, known: Known, buckets: Place[]): { place: Place; why: string } {
  const { workspace, table } = known.here;
  const here = buckets.find((b) => b.workspace === workspace && b.name === table);
  if (here) return { place: here, why: "The bucket whose page you dropped on" };
  const words = WORDS[group];
  const named = buckets.find((b) => words.some((w) => b.name.toLowerCase().includes(w)));
  if (named) return { place: named, why: `Its name, “${named.name}”, fits ${GROUP[group].label.toLowerCase()}` };
  const inWorkspace = buckets.find((b) => b.workspace === workspace);
  if (inWorkspace) return { place: inWorkspace, why: "The bucket of the workspace you are in" };
  const general = buckets.find((b) => GENERAL.some((w) => b.name.toLowerCase().includes(w)));
  if (general) return { place: general, why: `Its name, “${general.name}”, takes any file` };
  const home = buckets.find((b) => b.workspace === DEFAULT_WORKSPACE);
  if (home) return { place: home, why: "The default workspace's bucket: no name fits better" };
  if (buckets.length) return { place: buckets[0], why: buckets.length === 1 ? "The only bucket" : "The first bucket: no name fits better" };
  return { place: fallbackBucket(known), why: "There is no bucket yet: one is made" };
}

function tableFor(d: Dropped, known: Known, tables: Place[]): { place: Place; why: string } {
  const columns = d.list?.items ?? [];
  let best: { place: Place; fit: ReturnType<typeof columnFit> } | null = null;
  for (const t of tables) {
    const fields = known.fields.get(`${t.workspace}/${t.name}`);
    if (!fields) continue;
    const fit = columnFit(columns, fields);
    // The page's own table wins a tie.
    const isHere = t.workspace === known.here.workspace && t.name === known.here.table;
    if (!best || fit.score > best.fit.score || (fit.score === best.fit.score && isHere)) best = { place: t, fit };
  }
  if (best && best.fit.score >= 0.5) {
    return { place: best.place, why: `${best.fit.matched} of ${best.fit.of} columns match its fields` };
  }
  const here = tables.find((t) => t.workspace === known.here.workspace && t.name === known.here.table);
  if (here && best?.place === here && best.fit.score >= 0.25) {
    return { place: here, why: `The table you dropped on; ${best.fit.matched} of ${best.fit.of} columns match` };
  }
  return { place: newTableFor(d, known), why: best?.fit.matched ? "No table's fields fit its columns well" : "No table has these columns" };
}

function nextFor(group: GroupKey, known: Known): Next | undefined {
  const n = NEXT[group];
  if (!n) return undefined;
  return { ...n, model: known.catalog[n.task]?.[0] };
}

/** The bucket the rules would send a file to, were it not there already: where to look for it. None for rows. */
export function bucketOf(d: Dropped, known: Known): Place | null {
  if (importable(d) && d.list?.items.length) return null;
  return bucketFor(d.group, known, holdings(known).buckets).place;
}

/** The rules' place for one file: the place, why, and what could run on it there. */
export function suggest(d: Dropped, known: Known): { place: Place; route: Route } {
  const { buckets, tables } = holdings(known);
  // A bucket's page takes whatever is dropped on it (or picked with its Upload button), rows too.
  const onBucket = buckets.find((b) => b.workspace === known.here.workspace && b.name === known.here.table);
  if (importable(d) && d.list?.items.length && !onBucket) {
    const t = tableFor(d, known, tables);
    const rows = d.facts.find(([label]) => label === "Rows")?.[1];
    return { place: t.place, route: { place: t.place.id, why: rows ? `${t.why}; ${rows} rows` : t.why } };
  }
  const b = bucketFor(d.group, known, buckets);
  const warn = alreadyIn(d, b.place, known) ?? (d.group === "model" ? "Weights load from a model folder or the Hub, not a bucket" : undefined);
  return { place: b.place, route: { place: b.place.id, why: b.why, next: nextFor(d.group, known), ...(warn && { warn }) } };
}

/**
 * Every place a file could be sent instead: the buckets, the tables for rows, a new table, the new buckets the admin
 * made, and the one made when there is no bucket.
 */
export function choices(d: Dropped, known: Known): Place[] {
  const { buckets, tables } = holdings(known);
  const out = [...buckets];
  if (importable(d)) out.push(...tables, newTableFor(d, known));
  out.push(...known.newBuckets);
  if (!buckets.length) out.push(fallbackBucket(known));
  return [...new Map(out.map((p) => [p.id, p])).values()];
}

/** A bucket's name made from words: letters, digits and single underscores, starting with a letter. */
export function bucketName(words: string): string {
  let name = words.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, MAX_NAME);
  if (name && !/^[a-z]/.test(name)) name = `b_${name}`;
  return name || "uploads";
}

/** The first name past those a workspace has (its tables and buckets, and the new buckets made for it). */
function freeName(known: Known, workspace: string, base: string): string {
  const taken = namesIn(known, workspace);
  for (const p of known.newBuckets) if (p.workspace === workspace) taken.add(p.name.toLowerCase());
  let name = base;
  for (let n = 2; taken.has(name); n++) name = `${base}_${n}`;
  return name;
}

/**
 * The new bucket files go to when there is no bucket: the one the admin named for it, else uploads (the first free
 * name) in the page's workspace.
 */
export function fallbackBucket(known: Known): Place {
  const named = known.newBuckets.find((p) => p.id === known.fallback);
  if (named) return named;
  const workspace = homeWorkspace(known);
  const taken = namesIn(known, workspace);
  let name = "uploads";
  for (let n = 2; taken.has(name); n++) name = `uploads_${n}`;
  return place("new-bucket", workspace, name);
}

/** The name the dialog offers for a new bucket: its files' kind ("images"), when they are of one, else uploads; free. */
export function suggestName(known: Known, workspace: string, groups: GroupKey[]): string {
  const kinds = [...new Set(groups)];
  return freeName(known, workspace, kinds.length === 1 && kinds[0] !== "other" ? bucketName(GROUP[kinds[0]].label) : "uploads");
}

/** What a name typed for a new bucket comes to in a workspace: the bucket to make, one there already, or why not. */
export type Naming = { make: Place } | { use: Place } | { refused: string };

const NAME = new RegExp(`^(?:${NAME_PATTERN})$`);

export function nameBucket(known: Known, workspace: string, typed: string): Naming {
  const name = typed.trim();
  if (!name) return { refused: "Give it a name" };
  if (name.length > MAX_NAME || !NAME.test(name)) return { refused: `Up to ${MAX_NAME} letters, digits and single underscores, starting with a letter` };
  const t = tableIn(known, workspace, name);
  if (t?.bucket && !t.kept) return { use: place("bucket", workspace, t.name) };
  if (t) return { refused: t.bucket ? `${workspace} / ${t.name} is kept by something else: choose another name` : `${workspace} has a table called ${t.name}: choose another name` };
  const made = known.newBuckets.find((p) => p.workspace === workspace && p.name.toLowerCase() === name.toLowerCase());
  return { make: made ?? place("new-bucket", workspace, name) };
}

/**
 * The boxes the board shows, in order: the places files go to, then the admin's other buckets (and tables, when rows
 * were dropped) to drag files into, and the new buckets the admin made last.
 */
export function shownPlaces(items: Dropped[], plan: Plan, known: Known): Place[] {
  const used = new Set([...plan.routes.values()].map((r) => r.place));
  const { buckets, tables } = holdings(known);
  const shown = plan.places.filter((p) => used.has(p.id));
  const has = (p: Place) => shown.some((s) => s.id === p.id);
  shown.push(...buckets.filter((b) => !has(b)).slice(0, 6));
  if (items.some(importable)) shown.push(...tables.filter((t) => !has(t)).slice(0, 4));
  shown.push(...known.newBuckets.filter((p) => !has(p)));
  return shown;
}

export interface Plan {
  places: Place[];
  routes: Map<string, Route>;
}

/** Each file's route, the rules' unless the admin chose (``chosen``: file id to place id), and the places used. */
export function plan(items: Dropped[], known: Known, chosen: ReadonlyMap<string, string>): Plan {
  const places = new Map<string, Place>();
  const routes = new Map<string, Route>();
  for (const d of items) {
    const s = suggest(d, known);
    const pick = chosen.get(d.id);
    if (pick && pick !== s.route.place) {
      const p = choices(d, known).find((c) => c.id === pick);
      if (p) {
        places.set(p.id, p);
        const warn = p.kind === "bucket" ? alreadyIn(d, p, known) : undefined;
        const next = p.kind === "bucket" || p.kind === "new-bucket" ? nextFor(d.group, known) : undefined;
        routes.set(d.id, { place: p.id, why: "You put it here", chosen: true, next, ...(warn && { warn }) });
        continue;
      }
    }
    places.set(s.place.id, s.place);
    routes.set(d.id, s.route);
  }
  // In the order the files first name them.
  return { places: [...places.values()], routes };
}

/** "≈ 1,240 rows" for a place's files that are rows, "3 files" for the rest. */
export function placeSummary(p: Place, items: Dropped[]): string {
  if (p.kind === "table" || p.kind === "new-table") {
    let rows = 0;
    let rough = false;
    for (const d of items) {
      const r = d.facts.find(([label]) => label === "Rows")?.[1] ?? "";
      if (r.startsWith("≈")) rough = true;
      rows += Number(r.replace(/[^0-9]/g, "")) || 0;
    }
    return `${rough ? "≈ " : ""}${fmtInt(rows)} ${rows === 1 && !rough ? "row" : "rows"} from ${items.length === 1 ? "1 file" : `${items.length} files`}`;
  }
  return items.length === 1 ? "1 file" : `${items.length} files`;
}
