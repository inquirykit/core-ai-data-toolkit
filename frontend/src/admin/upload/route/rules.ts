// Where each dropped file should go, and why. The rules read what the service already holds (the admin's buckets and tables, their fields, the files in a bucket, the
// models it lists) and the page the files were dropped on, and answer a place for each file with a reason in a few
// words, and what could run on it once it is there. An admin's own choice for a file wins over the rules.
//
// The rules, in order:
//   model weights, an empty file, the same bytes twice in the drop   -> left out
//   rows (CSV, TSV, JSON Lines, a JSON list)                         -> the table whose fields match its columns best,
//                                                                       else the table dropped on, else a new table
//   anything else                                                    -> the bucket dropped on, else one whose name
//                                                                       fits the kind, else the workspace's, else one
//                                                                       named for anything (inbox), else any, else a
//                                                                       new one; left out if it is there already
import type { Schemas } from "../../../shared/api";
import { fmtInt } from "../../../shared/format";
import { DEFAULT_WORKSPACE } from "../../data/data";
import { GROUP, type Dropped, type GroupKey } from "../read/sniff";

type WorkspaceEntry = Schemas["WorkspaceEntry"];

export type PlaceKind = "bucket" | "table" | "new-table" | "new-bucket" | "out";

export interface Place {
  id: string;
  kind: PlaceKind;
  /** Empty for "out". */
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
  /** The admin chose it, not the rules. */
  chosen?: boolean;
}

/** What the rules read of the service and the page. */
export interface Known {
  /** The page's workspace and table ("#/data/app/inbox"). */
  here: { workspace?: string; table?: string };
  workspaces: WorkspaceEntry[];
  /** Each table's fields by "workspace/table", for the workspaces read so far. */
  fields: Map<string, string[]>;
  /** The files found in a bucket, by "workspace/bucket": SHA-256 (its own, or its original's) to the file's name. */
  files: Map<string, Map<string, string>>;
  catalog: Record<string, string[]>;
  /** The name of the bucket the "New bucket" box would make. */
  newBucket: string;
}

export const OUT: Place = { id: "out", kind: "out", workspace: "", name: "Leave out" };

const placeId = (kind: PlaceKind, workspace: string, name: string) => `${kind}:${workspace}/${name}`;
const place = (kind: PlaceKind, workspace: string, name: string): Place => ({ id: placeId(kind, workspace, name), kind, workspace, name });
export const placeLabel = (p: Place) => (p.kind === "out" ? p.name : `${p.workspace} / ${p.name}`);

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

/** Where something new is made: the page's workspace, else the default one. */
const homeWorkspace = (known: Known) => known.here.workspace ?? DEFAULT_WORKSPACE;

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
  return { place: newBucket(known), why: "There is no bucket yet: one is made" };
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
  const workspace = homeWorkspace(known);
  const taken = new Set(known.workspaces.find((w) => w.name === workspace)?.tables.map((t) => t.name) ?? []);
  let name = tableName(d.name);
  for (let n = 2; taken.has(name); n++) name = `${tableName(d.name)}_${n}`;
  return { place: place("new-table", workspace, name), why: best?.fit.matched ? "No table's fields fit its columns well" : "No table has these columns" };
}

function nextFor(group: GroupKey, known: Known): Next | undefined {
  const n = NEXT[group];
  if (!n) return undefined;
  return { ...n, model: known.catalog[n.task]?.[0] };
}

/** The bucket the rules would send a file to, were it not there already: where to look for it. None for rows. */
export function bucketOf(d: Dropped, known: Known): Place | null {
  if (d.group === "model" || (importable(d) && d.list?.items.length)) return null;
  return bucketFor(d.group, known, holdings(known).buckets).place;
}

/** The rules' place for one file: the place, why, and what could run on it there. */
export function suggest(d: Dropped, known: Known): { place: Place; route: Route } {
  const out = (why: string) => ({ place: OUT, route: { place: OUT.id, why } });
  if (d.group === "model") return out("Weights load from a model folder or the Hub, not a bucket");
  if (d.size === 0) return out("Empty: there is nothing to keep");
  if (d.duplicate) return out("The same bytes as another file in this drop");
  const { buckets, tables } = holdings(known);
  if (importable(d) && d.list?.items.length) {
    const t = tableFor(d, known, tables);
    const rows = d.facts.find(([label]) => label === "Rows")?.[1];
    return { place: t.place, route: { place: t.place.id, why: rows ? `${t.why}; ${rows} rows` : t.why } };
  }
  const b = bucketFor(d.group, known, buckets);
  const there = d.sha256 && known.files.get(`${b.place.workspace}/${b.place.name}`)?.get(d.sha256);
  if (there) return out(`Already in ${placeLabel(b.place)} as ${there}`);
  return { place: b.place, route: { place: b.place.id, why: b.why, next: nextFor(d.group, known) } };
}

/** Every place a file could be sent instead: the buckets, the tables for rows, a new table, or nowhere. */
export function choices(d: Dropped, known: Known): Place[] {
  const { buckets, tables } = holdings(known);
  const out = [...buckets];
  if (importable(d)) out.push(...tables, place("new-table", homeWorkspace(known), tableName(d.name)));
  const fresh = newBucket(known);
  if (!buckets.some((b) => b.workspace === fresh.workspace && b.name === fresh.name)) out.push(fresh);
  return [...out, OUT];
}

/** A bucket's name from what was typed: letters, digits and single underscores, starting with a letter. */
export function bucketName(typed: string): string {
  let name = typed.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 48);
  if (name && !/^[a-z]/.test(name)) name = `b_${name}`;
  return name || "uploads";
}

/** The bucket the "New bucket" box would make, in the page's workspace. */
export const newBucket = (known: Known): Place => place("new-bucket", homeWorkspace(known), known.newBucket);

/**
 * The boxes the board shows, in order: the places files go to, then the admin's other buckets (and tables, when rows
 * were dropped) to drag files into, the new bucket, and last the files left out.
 */
export function shownPlaces(items: Dropped[], plan: Plan, known: Known): Place[] {
  const used = new Set([...plan.routes.values()].map((r) => r.place));
  const { buckets, tables } = holdings(known);
  const shown = plan.places.filter((p) => p.kind !== "out" && used.has(p.id));
  const has = (p: Place) => shown.some((s) => s.id === p.id);
  shown.push(...buckets.filter((b) => !has(b)).slice(0, 6));
  if (items.some(importable)) shown.push(...tables.filter((t) => !has(t)).slice(0, 4));
  const fresh = newBucket(known);
  if (!has(fresh) && !buckets.some((b) => b.workspace === fresh.workspace && b.name === fresh.name)) shown.push(fresh);
  return [...shown, OUT];
}

export interface Plan {
  places: Place[];
  routes: Map<string, Route>;
}

/** Each file's route, the rules' unless the admin chose (``chosen``: file id to place id), and the places used. */
export function plan(items: Dropped[], known: Known, chosen: ReadonlyMap<string, string>): Plan {
  const places = new Map<string, Place>([[OUT.id, OUT]]);
  const routes = new Map<string, Route>();
  for (const d of items) {
    const s = suggest(d, known);
    const pick = chosen.get(d.id);
    if (pick && pick !== s.route.place) {
      const p = choices(d, known).find((c) => c.id === pick);
      if (p) {
        places.set(p.id, p);
        routes.set(d.id, { place: p.id, why: "You put it here", chosen: true, next: p.kind === "bucket" || p.kind === "new-bucket" ? nextFor(d.group, known) : undefined });
        continue;
      }
    }
    places.set(s.place.id, s.place);
    routes.set(d.id, s.route);
  }
  // Out last, the rest in the order the files first name them.
  const order = [...places.values()].filter((p) => p.kind !== "out");
  return { places: [...order, OUT], routes };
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
