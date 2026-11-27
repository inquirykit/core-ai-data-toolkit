// Table refs (ref fields, as the API calls them) as the Data section shows them
// (DataRefs.tsx): the refs of a table and of the tables naming it, the ids a
// page's rows name, and the row typed in the editor with a ref set. The names
// of rows, and how many rows name each, are the server's (db/refs.py).
import { parseJsonObject } from "../../shared/json";
import { type FieldInfo, type Row, type TableInfo } from "./data";

/** The fields the server names a row by (db/refs.py's NAMING), which the graph labels its nodes by too. */
export const NAMING = ["name", "title", "label"];

/** The table refs among a table's declared fields. */
export const tableRefs = (fields: FieldInfo[]): FieldInfo[] => fields.filter((f) => f.type === "ref" && f.to);

/** What a table ref holds in a row: the ids it names (none for a value that is no id). */
export function idsOf(value: unknown): string[] {
  return (Array.isArray(value) ? value : [value]).filter((v): v is string => typeof v === "string");
}

/** The ids the rows name by the table ref ``field``, each once. */
export const namedIds = (rows: Row[], field: string): string[] => [...new Set(rows.flatMap((r) => idsOf(r[field])))];

/** A table ref of another table naming a table's rows. */
export interface Referrer {
  table: string;
  field: FieldInfo;
}

/** The table refs of the workspace's tables naming ``table``'s rows. */
export const referrers = (tables: TableInfo[], table: string): Referrer[] =>
  tables.flatMap((t) => t.fields.filter((f) => f.type === "ref" && f.to === table).map((field) => ({ table: t.name, field })));

/** The column of a table's rows a referrer is shown in: "orders:customer", as _expand names the step back (no field has a ":"). */
export const backColumn = (r: Referrer): string => `${r.table}:${r.field.name}`;

/** What a referrer's column is headed by: its table, and its field when another ref of that table names the rows too. */
export const backLabel = (r: Referrer, all: Referrer[]): string =>
  all.some((o) => o.table === r.table && o.field.name !== r.field.name) ? `${r.table} · ${r.field.name}` : r.table;

/**
 * The row typed in the editor with its table ref ``field`` naming ``ids`` (a list for a list, else the first, or
 * null when none), the other fields as they were; or what is wrong with the text.
 */
export function withRef(text: string, field: FieldInfo, ids: string[]): { text: string } | { error: string } {
  const parsed = parseJsonObject(text, { what: "The row" });
  if (!parsed.ok) return { error: `${parsed.error}: fix it to pick a row` };
  const row = { ...parsed.value, [field.name]: field.list ? ids : (ids[0] ?? null) };
  return { text: JSON.stringify(row, null, 2) };
}
