// What the API keys section (KeysSection.tsx) needs that is not drawing: the
// expiry choices and the body a new key is made with, the list's query, a
// key's state and expiry in words, its grants as the editor
// (GrantsEditor.tsx) holds them, and the usage card's ranges and rows.

import type { Schemas } from "../../shared/api";
import { fmtAgo } from "../../shared/format";
import type { Status } from "../../shared/types";

/** A client key as GET /admin/keys lists it: never its token. */
export type ClientKey = Schemas["ClientKeyInfo"];
/** The reply that makes one: the key with its token, the only time it is shown. */
export type ClientKeyMade = Schemas["ClientKeyMade"];
export type KeyState = Schemas["ClientKeyInfo"]["state"];
export type KeyFilter = "" | KeyState;
/** What a key may reach (access/grants.py): a field left null leaves that alone. */
export type KeyGrants = Schemas["Grants"];
/** What a key may do at an entry; ``act:<name>`` in a key's grants runs only the action of that name. */
export type GrantAction = Schemas["GrantAction"];

/** A key's requests to one route over a range (GET /admin/keys/usage). */
export type KeyUsageRow = Schemas["KeyUsageRow"];

/** Keys per page. */
export const KEYS_PAGE = 50;

/** How long a new key lasts, in days; "" for never. */
export const EXPIRY_OPTIONS = [
  { value: "7", label: "7 days" },
  { value: "30", label: "30 days" },
  { value: "90", label: "90 days" },
  { value: "365", label: "A year" },
  { value: "", label: "Never" },
];
export const DEFAULT_EXPIRY = "90";

/** What POST /admin/keys takes, or what is wrong with the form. */
export function newKeyBody(
  name: string,
  expiry: string,
  grants: KeyGrants = {},
): { name: string; expires_in_days?: number; grants: KeyGrants } | string {
  const trimmed = name.trim();
  if (!trimmed) return "Name the key: the server or machine that will hold it.";
  if (trimmed.length > 100) return "A name has at most 100 characters.";
  return { name: trimmed, ...(expiry ? { expires_in_days: Number(expiry) } : {}), grants };
}

const ACTION_LABELS: Record<GrantAction, string> = { read: "Read", write: "Write", delete: "Delete", act: "Act" };
/** The actions, in the order the editor shows them, with their labels. */
export const ACTIONS = (Object.keys(ACTION_LABELS) as GrantAction[]).map((value) => ({ value, label: ACTION_LABELS[value] }));

/** One line of the editor: an entry (docs.notes, docs.*, *.*, docs._views), its actions, and with act the table's
 * actions it may run (with read, a docs._views line's views), as typed, comma-separated ("" for all). */
export type GrantRow = { entry: string; actions: GrantAction[]; only: string };
/** A key's grants as the editor holds them: the models as typed, comma-separated, and each limit as typed ("": none). */
export type GrantsForm = {
  limitTables: boolean;
  rows: GrantRow[];
  limitModels: boolean;
  models: string;
  manageModels: boolean;
  requestsPerMinute: string;
  inputsPerMinute: string;
  inFlight: string;
};

export const NEW_ROW: GrantRow = { entry: "", actions: ["read"], only: "" };
const isVerb = (a: string): a is GrantAction => ACTIONS.some((v) => v.value === a);

/** What an entry's ``only`` names, and the action naming them stands in for: a workspace's views (docs._views) are
 * run by read, or view:<name> for one; a table's actions by act, or act:<name>. */
export function namedBy(entry: string): { verb: GrantAction; prefix: string; what: string } {
  return entry.trim().endsWith("._views") ? { verb: "read", prefix: "view:", what: "views" } : { verb: "act", prefix: "act:", what: "actions" };
}

/** An entry's grants as the editor's line: act:<name> ones (view:<name>) are act (read), with their names in ``only``. */
function grantRow(entry: string, granted: string[]): GrantRow {
  const { verb, prefix } = namedBy(entry);
  const names = granted.filter((a) => a.startsWith(prefix)).map((a) => a.slice(prefix.length));
  const verbs = granted.filter(isVerb);
  const actions = names.length && !verbs.includes(verb) ? [...verbs, verb] : verbs;
  return { entry, actions: ACTIONS.map((a) => a.value).filter((a) => actions.includes(a)), only: verbs.includes(verb) ? "" : names.join(", ") };
}

/** A line's grants as the API takes them: with act (read of views) and names in ``only``, act:<name> (view:<name>)
 * for each in its place. */
function rowGrants(row: GrantRow): string[] {
  const { verb, prefix } = namedBy(row.entry);
  const names = row.only.split(",").map((n) => n.trim()).filter(Boolean);
  if (!row.actions.includes(verb) || !names.length) return row.actions;
  return [...row.actions.filter((a) => a !== verb), ...names.map((n) => prefix + n)];
}
export const NO_GRANTS: GrantsForm = {
  limitTables: false,
  rows: [NEW_ROW],
  limitModels: false,
  models: "",
  manageModels: false,
  requestsPerMinute: "",
  inputsPerMinute: "",
  inFlight: "",
};

/** The editor's form for a key's grants. */
export function grantsForm(grants: KeyGrants): GrantsForm {
  const rows = Object.entries(grants.tables ?? {}).map(([entry, actions]) => grantRow(entry, actions));
  return {
    limitTables: grants.tables != null,
    rows: rows.length ? rows : [NEW_ROW],
    limitModels: grants.models != null,
    models: (grants.models ?? []).join(", "),
    manageModels: Boolean(grants.manage_models),
    requestsPerMinute: String(grants.limits?.requests_per_minute ?? ""),
    inputsPerMinute: String(grants.limits?.inputs_per_minute ?? ""),
    inFlight: String(grants.limits?.in_flight ?? ""),
  };
}

/** A limit as typed: null when empty; a whole number of at least 1, or the form says what is wrong. */
function limit(typed: string): number | null {
  const text = typed.trim();
  if (!text) return null;
  const n = Number(text);
  if (!Number.isInteger(n) || n < 1) throw new Error(`A limit is a whole number of at least 1, not "${text}"`);
  return n;
}

/** The grants the form says, as the API takes them. Entries add up, so a table named on two lines gets both lines'
 * actions (all of a table's actions, where one line says act for all of them). */
export function grantsBody(form: GrantsForm): KeyGrants {
  const tables: Record<string, string[]> = {};
  for (const row of form.rows) {
    const entry = row.entry.trim();
    if (!entry) continue;
    const { verb, prefix } = namedBy(entry);
    const all = [...new Set([...(tables[entry] ?? []), ...rowGrants(row)])];
    const verbs = ACTIONS.map((a) => a.value).filter((a) => all.includes(a));
    tables[entry] = [...verbs, ...all.filter((a) => a.startsWith(prefix) && !verbs.includes(verb))];
  }
  return {
    tables: form.limitTables ? tables : null,
    models: form.limitModels ? form.models.split(",").map((m) => m.trim()).filter(Boolean) : null,
    manage_models: form.manageModels,
    limits: { requests_per_minute: limit(form.requestsPerMinute), inputs_per_minute: limit(form.inputsPerMinute), in_flight: limit(form.inFlight) },
  };
}

/** A line's actions with ``action`` turned on or off, in the editor's order. */
export function toggled(actions: GrantAction[], action: GrantAction, on: boolean): GrantAction[] {
  return ACTIONS.map((a) => a.value).filter((a) => (a === action ? on : actions.includes(a)));
}

/** What a key may reach in a few words, for the list: "Every table and model", "2 table entries · 1 model". */
export function grantsText(grants: KeyGrants): string {
  if (grants.tables == null && grants.models == null && !grants.manage_models) return "Every table and model";
  const tables = grants.tables == null ? "every table" : plural(Object.keys(grants.tables).length, "table entry", "table entries");
  const models = grants.models == null ? "every model" : plural(grants.models.length, "model", "models");
  return [tables, models, ...(grants.manage_models ? ["manages models"] : [])].join(" · ");
}

/** A key's limits in words, for the list: "600 requests/min · 4 at once"; "" for none. */
export function limitsText(limits: KeyGrants["limits"]): string {
  const words: [number | null | undefined, string][] = [
    [limits?.requests_per_minute, "requests/min"],
    [limits?.inputs_per_minute, "inputs/min"],
    [limits?.in_flight, "at once"],
  ];
  return words
    .filter(([n]) => n != null)
    .map(([n, unit]) => `${n} ${unit}`)
    .join(" · ");
}

/** Every entry of a key's grants, one a line, for the list's tooltip. */
export function grantsDetail(grants: KeyGrants): string | undefined {
  const tables = Object.entries(grants.tables ?? {}).map(([entry, actions]) => `${entry}: ${actions.join(", ") || "none"}`);
  return [...tables, ...(grants.models ?? []), limitsText(grants.limits)].filter(Boolean).join("\n") || undefined;
}

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** GET /admin/keys's query for a filter and a page. */
export function keysQuery(state: KeyFilter, cursor?: string) {
  return { limit: KEYS_PAGE, state: state || undefined, cursor };
}

const STATES: Record<KeyState, Status> = {
  live: { label: "Live", color: "var(--good)" },
  expired: { label: "Expired", color: "var(--warning)" },
  revoked: { label: "Revoked", color: "var(--critical)" },
};

export const keyStatus = (state: KeyState): Status => STATES[state];

export const STATE_OPTIONS = (Object.keys(STATES) as KeyState[]).map((value) => ({ value, label: STATES[value].label }));

/** When a key expires, in words: "Never", "in 3 d", or how long ago it did. */
export function expiryText(key: Pick<ClientKey, "expires_at">, now = Date.now() / 1000): string {
  if (key.expires_at == null) return "Never";
  const left = key.expires_at - now;
  if (left <= 0) return fmtAgo(key.expires_at);
  if (left < 3600) return `in ${Math.max(1, Math.round(left / 60))} min`;
  if (left < 86400) return `in ${(left / 3600).toFixed(1)} h`;
  return `in ${Math.round(left / 86400)} d`;
}

// --------------------------------------------------------------- usage
/** The ranges the usage card shows, in seconds back from now. */
export const USAGE_RANGES = [
  { value: "86400", label: "Last 24 hours" },
  { value: "604800", label: "Last 7 days" },
  { value: "2592000", label: "Last 30 days" },
  { value: "7776000", label: "Last 90 days" },
];

/** GET /admin/keys/usage's query for a range: its start to the minute, so the query stays the same for a minute. */
export const usageQuery = (range: string, now = Date.now() / 1000) => ({ since: Math.floor(now / 60) * 60 - Number(range) });

/** A usage row's requests, whatever their outcome. */
export const requestsOf = (r: KeyUsageRow): number => r.ok + r.refused + r.throttled + r.failed;

/** A usage row's average time, of the requests not throttled (whose time is not counted); null when all were. */
export function averageMs(r: KeyUsageRow): number | null {
  const timed = r.ok + r.refused + r.failed;
  return timed ? r.duration_ms / timed : null;
}

/** The keys a range's rows count, once each, as the key filter offers them: by name and id (names may repeat after a
 * rotation), or by id alone (api_key, unknown, none). */
export function usageKeys(rows: KeyUsageRow[]): { value: string; label: string }[] {
  const keys = new Map(rows.map((r) => [r.key_id, r.name ? `${r.name} · ${r.key_id}` : r.key_id]));
  return [...keys].map(([value, label]) => ({ value, label }));
}
