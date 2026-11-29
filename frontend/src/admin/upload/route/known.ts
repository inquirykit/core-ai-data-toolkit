// What the rules read of the service, while the board is open: the workspaces with their buckets and tables, the
// fields of the tables (once rows were dropped), the models it lists (what could run on a file), the page's place,
// and, for each file whose hash is read, whether the bucket it goes to has it already (its bytes, or a smaller copy
// made from them: original_sha256).
import { useMemo, useRef } from "react";
import { useQueries } from "@tanstack/react-query";
import { ApiError, useApi, type ApiClient } from "../../../shared/api";
import { useHash } from "../../../shared/browser";
import { locationFromHash } from "../../data/data";
import type { Dropped } from "../read/sniff";
import { bucketOf, importable, type Known, type Place } from "./rules";

const NO_CATALOG: Record<string, string[]> = {};

/** What the board holds that the rules read: the files, where the admin put them, the new buckets made. */
export interface Board {
  files: Dropped[];
  chosen: ReadonlyMap<string, string>;
  newBuckets: Place[];
  fallback: string | null;
}

/** ``sent``: the files already sent, which are not looked for (they would be found where they were just sent). */
export function useKnown(open: boolean, { files, chosen, newBuckets, fallback }: Board, sent: ReadonlySet<string>): { known: Known; reading: boolean; error: string | null } {
  const client = useApi();
  const hash = useHash(String);
  const here = useMemo(() => {
    const at = locationFromHash(hash);
    return { workspace: at.workspace, table: at.table };
  }, [hash]);
  const listing = client.useQuery("get", "/db", { params: { query: { _limit: 100 } } }, { enabled: open });
  const catalog = client.useQuery("get", "/models/list", undefined, { enabled: open });
  const workspaces = useMemo(() => (listing.data?.workspaces ?? []).filter((w) => !w.managed), [listing.data]);

  // The tables' fields, read only when rows were dropped: what their columns are matched against.
  const wantFields = open && files.some(importable);
  const withTables = workspaces.filter((w) => w.tables.some((t) => !t.bucket && !t.kept)).slice(0, 12);
  const reads = useQueries({
    queries: withTables.map((w) => client.queryOptions("get", "/db/{workspace}", { params: { path: { workspace: w.name } } }, { enabled: wantFields })),
  });
  const readsKey = reads.map((r) => r.dataUpdatedAt).join();
  const fields = useMemo(() => {
    const m = new Map<string, string[]>();
    for (const r of reads) for (const t of r.data?.tables ?? []) if (!t.bucket) m.set(`${r.data!.name}/${t.name}`, t.fields.map((f) => f.name));
    return m;
  }, [readsKey]);

  const base: Known = useMemo(
    () => ({ here, workspaces, fields, files: new Map(), catalog: (catalog.data as Record<string, string[]> | undefined) ?? NO_CATALOG, newBuckets, fallback }),
    [here, workspaces, fields, catalog.data, newBuckets, fallback],
  );

  // Each file looked for, by its hash, in the bucket the rules pick and in the one the admin put it in: one read of
  // SQL per bucket for all its files, not a request per file.
  // Asked once the files are all read: each one read would otherwise ask the bucket again with one hash more.
  const fresh = useMemo(() => lookupsOf(files, base, chosen, sent), [files, chosen, base, sent]);
  const settled = useRef<Lookup[]>([]);
  if (files.every((d) => d.ready)) settled.current = fresh;
  const lookups = settled.current;
  const found = useQueries({
    queries: lookups.map((l) => ({
      queryKey: ["upload", "there", l.workspace, l.bucket, l.hashes],
      queryFn: () => lookUp(client, l),
      enabled: open,
      retry: false,
      staleTime: 60_000,
    })),
  });
  const foundKey = found.map((r) => r.dataUpdatedAt).join();
  const known = useMemo(() => {
    const there = new Map<string, Map<string, string>>();
    found.forEach((r, i) => {
      if (r.data?.size) there.set(`${lookups[i].workspace}/${lookups[i].bucket}`, r.data);
    });
    return { ...base, files: there };
  }, [base, foundKey]);

  return { known, reading: listing.isLoading, error: listing.error ? String(listing.error) : null };
}

/** A bucket to look in, and the hashes to look for. */
export interface Lookup {
  workspace: string;
  bucket: string;
  hashes: string[];
}

/** What to look for where: each file whose hash is read and that is not sent, in its rules' bucket and its chosen one. */
export function lookupsOf(files: Dropped[], known: Known, chosen: ReadonlyMap<string, string>, sent: ReadonlySet<string>): Lookup[] {
  const by = new Map<string, Set<string>>();
  for (const d of files) {
    if (!d.sha256 || sent.has(d.id)) continue;
    const picked = chosen.get(d.id);
    for (const id of [bucketOf(d, known)?.id, picked]) {
      if (!id?.startsWith("bucket:")) continue;
      const key = id.slice("bucket:".length);
      if (!by.has(key)) by.set(key, new Set());
      by.get(key)!.add(d.sha256);
    }
  }
  return [...by].map(([key, hashes]) => {
    const [workspace, bucket] = key.split("/");
    return { workspace, bucket, hashes: [...hashes].sort() };
  });
}

/** How many hashes go in one read. */
const AT_ONCE = 400;

/**
 * The files of a bucket with these hashes: hash to the name it has there, a smaller copy's original's too. A bucket
 * made before files kept their originals' hashes has no such column, and is asked for its own hashes only.
 */
async function lookUp(client: ApiClient, l: Lookup): Promise<Map<string, string>> {
  const table = `"${l.bucket.replace(/"/g, '""')}"`;
  const out = new Map<string, string>();
  const made = new Map<string, string>();
  for (let at = 0; at < l.hashes.length; at += AT_ONCE) {
    const hashes = l.hashes.slice(at, at + AT_ONCE);
    const ask = (query: string) => client.post("/db/{workspace}/_query", { params: { path: { workspace: l.workspace } }, body: { query, params: { hashes }, limit: 1000 } });
    let rows: Record<string, unknown>[];
    try {
      rows = (await ask(`SELECT name, sha256, original_sha256 FROM ${table} WHERE list_contains($hashes, sha256) OR list_contains($hashes, original_sha256)`)).rows;
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 400)) throw e;
      rows = (await ask(`SELECT name, sha256 FROM ${table} WHERE list_contains($hashes, sha256)`)).rows;
    }
    for (const r of rows) {
      const name = String(r.name ?? "a file");
      if (typeof r.sha256 === "string" && hashes.includes(r.sha256)) out.set(r.sha256, name);
      if (typeof r.original_sha256 === "string" && hashes.includes(r.original_sha256)) made.set(r.original_sha256, `${name} (made smaller from it)`);
    }
  }
  // The file itself, when it is there, rather than a copy made from it.
  for (const [hash, name] of made) if (!out.has(hash)) out.set(hash, name);
  return out;
}
