// A table's imports (POST /db/{ws}/{table}/_import, ingest/imports.py): the format a file is read as, by its name,
// and what an import's task says it did; and the formats an export (GET .../_export) writes.
import type { paths } from "../../../shared/api-schema";
import type { Task } from "../../../shared/types";

/** The formats an import reads, as the route takes them. */
export type ImportFormat = NonNullable<NonNullable<paths["/db/{workspace}/{table}/_import"]["post"]["parameters"]["query"]>["_format"]>;

/** The formats an export writes, as the route takes them. */
export type ExportFormat = NonNullable<NonNullable<paths["/db/{workspace}/{table}/_export"]["get"]["parameters"]["query"]>["_format"]>;

/** Each format an export writes, as its button names it. */
export const EXPORTS: Record<ExportFormat, string> = { csv: "CSV", jsonl: "JSON Lines", parquet: "Parquet" };

/** The endings of the files an import reads, and the format each is: core/datafiles.py's FORMATS (tests/test_vocabularies.py). */
export const EXTENSIONS: Record<string, ImportFormat> = { csv: "csv", txt: "csv", tsv: "tsv", tab: "tsv", jsonl: "jsonl", ndjson: "jsonl", json: "json", parquet: "parquet", pq: "parquet" };

/** The files an import reads, as a file picker's accept list. */
export const IMPORT_FILES = Object.keys(EXTENSIONS).map((e) => `.${e}`).join(",");

/** The format of a file by its name's extension, or null for one an import does not read. */
export function importFormat(name: string): ImportFormat | null {
  const dot = name.lastIndexOf(".");
  return dot < 0 ? null : (EXTENSIONS[name.slice(dot + 1).toLowerCase()] ?? null);
}

/** What an import's task gives once it succeeded (ingest/imports.py's _run). */
export type ImportResult = { written: number; skipped: number; errors: string[] };

/** The result of an import that succeeded, or null. */
export function importResult(task: Pick<Task, "status" | "result">): ImportResult | null {
  const r = task.result as Partial<ImportResult> | null;
  return task.status === "succeeded" && r && typeof r.written === "number" ? { written: r.written, skipped: r.skipped ?? 0, errors: r.errors ?? [] } : null;
}

/** What an import did or does, in a few words. */
export function importSummary(task: Pick<Task, "status" | "result" | "message" | "error">): string {
  const result = importResult(task);
  if (result) return `${result.written} rows written${result.skipped ? `, ${result.skipped} skipped` : ""}`;
  if (task.status === "failed") return task.error ?? "Failed";
  if (task.status === "cancelled") return `Cancelled${task.message ? `: ${task.message}` : ""}`;
  return task.message || (task.status === "queued" ? "Waiting for its turn" : "Reading the file");
}
