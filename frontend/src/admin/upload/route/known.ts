// What the rules read of the service, while the board is open: the workspaces with their buckets and tables, the
// fields of the tables (once rows were dropped), the models it lists (what could run on a file), the page's place,
// and, for each file whose hash is read, whether the bucket it goes to has it already (its bytes, or a smaller copy
// made from them: original_sha256).
import { useMemo } from "react";
import { useQueries } from "@tanstack/react-query";
import { useApi } from "../../../shared/api";
import { useHash } from "../../../shared/browser";
import { locationFromHash } from "../../data/data";
import type { Dropped } from "../read/sniff";
import { bucketOf, importable, type Known } from "./rules";

const NO_CATALOG: Record<string, string[]> = {};

/** ``sent``: the files already sent, which are not looked for (they would be found where they were just sent). */
export function useKnown(
  open: boolean,
  files: Dropped[],
  newBucket: string,
  chosen: ReadonlyMap<string, string>,
  sent: ReadonlySet<string>,
): { known: Known; reading: boolean; error: string | null } {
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
    () => ({ here, workspaces, fields, files: new Map(), catalog: (catalog.data as Record<string, string[]> | undefined) ?? NO_CATALOG, newBucket }),
    [here, workspaces, fields, catalog.data, newBucket],
  );

  // Each file looked for, by its hash, in the bucket the rules pick and in the one the admin put it in.
  const lookups = useMemo(() => {
    const out = new Map<string, { workspace: string; bucket: string; sha256: string; field: "sha256" | "original_sha256" }>();
    for (const d of files) {
      if (!d.sha256 || sent.has(d.id)) continue;
      const picked = chosen.get(d.id);
      const places = [bucketOf(d, base)?.id, picked?.startsWith("bucket:") ? picked : undefined];
      for (const id of places) {
        if (!id?.startsWith("bucket:")) continue;
        const [workspace, bucket] = id.slice("bucket:".length).split("/");
        for (const field of ["sha256", "original_sha256"] as const) out.set(`${workspace}/${bucket}/${field}/${d.sha256}`, { workspace, bucket, sha256: d.sha256, field });
      }
    }
    return [...out.values()];
  }, [files, chosen, base, sent]);
  const found = useQueries({
    queries: lookups.map((l) =>
      client.queryOptions("get", "/db/{workspace}/{table}", { params: { path: { workspace: l.workspace, table: l.bucket }, query: { [l.field]: l.sha256, _limit: 1 } } }, { enabled: open, retry: false, staleTime: 60_000 }),
    ),
  });
  const foundKey = found.map((r) => r.dataUpdatedAt).join();
  const known = useMemo(() => {
    const there = new Map<string, Map<string, string>>();
    found.forEach((r, i) => {
      const row = (r.data as { rows?: { name?: string }[] } | undefined)?.rows?.[0];
      if (!row) return;
      const l = lookups[i];
      const key = `${l.workspace}/${l.bucket}`;
      if (!there.has(key)) there.set(key, new Map());
      there.get(key)!.set(l.sha256, l.field === "sha256" ? (row.name ?? "a file") : `${row.name ?? "a file"} (made smaller from it)`);
    });
    return { ...base, files: there };
  }, [base, foundKey]);

  return { known, reading: listing.isLoading, error: listing.error ? String(listing.error) : null };
}
