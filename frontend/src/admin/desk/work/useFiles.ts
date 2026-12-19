// A desk's files: those dropped on it are shown at once, then read a few at a time (read/) and kept in this browser
// (bytes.ts); those of a desk opened again are looked for there, else read back from the bucket they were sent to.
import { useCallback, useEffect, useMemo, useRef, type Dispatch, type RefObject } from "react";
import { toast } from "sonner";
import { useApi } from "../../../shared/api";
import { fmtInt, plural } from "../../../shared/format";
import { forget, keepFile, keepMade, keptFile, keptMade, unnamed } from "../bytes";
import { folderOf } from "../read/dropped";
import { detail } from "../read/facts";
import { sniff, type Dropped } from "../read/sniff";
import { MOST_CARDS, type Action, type At, type Session } from "../session";
import type { Kept } from "../shrink/queue";
import { settingKey, squeezable, type Defaults } from "../shrink/targets";
import { limited } from "./limited";

/** A file sent is read back from its bucket by itself up to this size; a larger one when asked. */
const FETCHED = 32 * 1024 * 1024;

/** Runs ``work`` when no other tab has the desk open: one may hold cards it has not saved, whose files seem
 * to be of no card here. The reply closes it here. Over plain HTTP a browser has no locks, and the work is done. */
function alone(desk: string, work: () => void): () => void {
  if (!navigator.locks) {
    work();
    return () => undefined;
  }
  let close = () => {};
  const closed = new Promise<void>((done) => (close = done));
  void navigator.locks.request(`desk:${desk}`, { ifAvailable: true }, (lock) => {
    if (!lock) return;
    work();
    return closed;
  });
  return close;
}

export interface Files {
  add(files: File[], place: (d: Dropped[]) => At[], how: { folders?: ReadonlyMap<File, string>; here?: Dropped["here"] }): Promise<string[]>;
  fetchSent(id: string): Promise<void>;
  /** An image made by a step, as its card's file. */
  put(id: string, file: File): Promise<void>;
  kept: Kept;
}

export function useFiles(desk: string, latest: RefObject<Session>, dispatch: Dispatch<Action>, defaults: RefObject<Defaults>): Files {
  const client = useApi();
  const read = useMemo(() => limited(4), []);
  const previews = useRef<string[]>([]);
  useEffect(() => () => previews.current.forEach((url) => URL.revokeObjectURL(url)), []);

  /** The rest of what is read of a file, told to its card. */
  const look = useCallback(
    (d: Dropped) =>
      read(async () => {
        const extra = await detail(d);
        if (extra.preview) previews.current.push(extra.preview);
        dispatch({ type: "read", id: d.id, extra });
      }),
    [read, dispatch],
  );

  // The store may be full or off (a private window): said once, since the desk works without it until it is closed.
  const told = useRef(false);
  const keep = useCallback((work: Promise<unknown>) => {
    work.catch((e: unknown) => {
      if (told.current) return;
      told.current = true;
      toast.warning("This browser could not keep the files of this desk", { description: `Send them before you leave it, or they are gone. ${e instanceof Error ? e.message : ""}` });
    });
  }, []);

  const arrived = useCallback(
    async (id: string, file: File, { same, ...how }: { made?: boolean; whole?: boolean; same?: boolean } = {}) => {
      // The very bytes the desk was saved with are not hashed again: on a desk of photos that is most of its opening.
      const sha256 = same && latest.current.files.find((f) => f.id === id)?.sha256;
      const d = { ...(await sniff(file)), id, ...(sha256 && { sha256 }) };
      dispatch({ type: "arrived", id, file: d, ...how });
      if (latest.current.files.some((f) => f.id === id)) void look(d);
    },
    [dispatch, latest, look],
  );

  const fetchSent = useCallback(
    async (id: string) => {
      const d = latest.current.files.find((f) => f.id === id);
      const sent = latest.current.sent.get(id);
      if (!d || sent?.state !== "done" || !sent.at.file_id) return;
      const { workspace, name: bucket, file_id } = sent.at;
      try {
        const reply = await client.raw("get", "/db/{workspace}/{bucket}/_files/{file_id}", { params: { path: { workspace, bucket, file_id } } });
        const type = reply.headers.get("Content-Type") ?? "";
        // What was sent is the version that was open: it is all there is of the file here, so it becomes the file.
        await arrived(id, new File([await reply.blob()], d.file.name || d.name, { type }), { whole: Boolean(latest.current.versions.get(id)?.open) });
      } catch {
        dispatch({ type: "gone", id });
      }
    },
    [client, latest, dispatch, arrived],
  );

  // Once, when the desk opens: its files' bytes.
  useEffect(() => {
    const { files, versions } = latest.current;
    const away = files.filter((d) => d.away === "reading");
    const named = new Map(files.map((d) => [d.id, (versions.get(d.id)?.list ?? []).map((v) => settingKey(v.setting))]));
    // What no card names is forgotten when the desk opens, so a card removed can be put back until then. It is looked
    // for at once, before the lock is had: files dropped to open the desk are kept meanwhile, and are not among them.
    const old = unnamed(desk, named).catch(() => []);
    const close = alone(desk, () => void old.then(forget).catch(() => undefined));
    for (const d of away) {
      void read(async () => {
        const file = await keptFile(desk, d.id).catch(() => undefined);
        if (file) return arrived(d.id, file, { same: true });
        const sent = latest.current.sent.get(d.id);
        const original = !latest.current.versions.get(d.id)?.open;
        if (sent?.state === "done" && sent.at.file_id && original && d.size <= FETCHED) return fetchSent(d.id);
        dispatch({ type: "gone", id: d.id });
      });
    }
    return close;
  }, [desk, latest, dispatch, read, arrived, fetchSent]);

  const add = useCallback<Files["add"]>(
    async (files, place, { folders, here }) => {
      // A card whose bytes are not in this browser takes them from the same file dropped again.
      const gone = latest.current.files.filter((d) => d.away === "gone" && !latest.current.making.has(d.id));
      const back = new Map<File, string>();
      for (const f of files) {
        const i = gone.findIndex((d) => d.size === f.size && (d.file.name || d.name) === f.name);
        if (i >= 0) back.set(f, gone.splice(i, 1)[0].id);
      }
      for (const [f, id] of back) {
        void arrived(id, f);
        keep(keepFile(desk, id, f));
      }
      files = files.filter((f) => !back.has(f));
      const tried = await Promise.allSettled(files.map(sniff));
      const sniffed = tried.flatMap((t, i) => {
        if (t.status !== "fulfilled") return [];
        const folder = folders?.get(files[i]) ?? folderOf(files[i]);
        return [{ ...t.value, ...(folder && { folder }), ...(here && { here }) }];
      });
      const lost = files.filter((_, i) => tried[i].status === "rejected").map((f) => f.name);
      if (lost.length) toast.warning(lost.length === 1 ? `${lost[0]} could not be read` : `${lost.length} files could not be read`, { description: lost.join(", ") });
      const left = sniffed.splice(Math.max(0, MOST_CARDS - latest.current.at.size));
      if (left.length) toast.warning(`A desk holds ${fmtInt(MOST_CARDS)} cards`, { description: `${plural(left.length, "file")} of these did not fit: put them on another desk` });
      if (!sniffed.length) return [];
      const version = (d: Dropped) => {
        const kind = squeezable(d);
        return kind ? defaults.current[kind] : undefined;
      };
      dispatch({ type: "add", files: sniffed, at: place(sniffed), version });
      for (const d of sniffed) {
        void look(d);
        keep(keepFile(desk, d.id, d.file));
      }
      return sniffed.map((d) => d.id);
    },
    [desk, latest, dispatch, defaults, look, arrived, keep],
  );

  const put = useCallback(
    async (id: string, file: File) => {
      await arrived(id, file, { made: true });
      keep(keepFile(desk, id, file));
    },
    [desk, arrived, keep],
  );

  const kept = useMemo<Kept>(
    () => ({ get: (id, setting) => keptMade(desk, id, setting), put: (id, setting, made) => keep(keepMade(desk, id, setting, made)) }),
    [desk, keep],
  );
  return useMemo(() => ({ add, fetchSent, put, kept }), [add, fetchSent, put, kept]);
}
