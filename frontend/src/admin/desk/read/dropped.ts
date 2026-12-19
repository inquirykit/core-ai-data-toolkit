// The files of a drop, with its folders opened, each file with the folders it was in ("trip/day1"). A browser hands a
// dropped folder over as an entry to walk, not as a file (read as a file, it fails), so a drop's entries are taken
// while the event lasts and walked after it. A folder picked with the browser's own button names each file's path
// instead (``folderOf``).

/** A folder's walk stops after this many files: a whole disk dropped by mistake is not read. */
export const MOST = 2000;

/** What a drop's item gives (FileSystemEntry), as much of it as is used: a test stands in for it. */
export interface Entry {
  isFile: boolean;
  isDirectory: boolean;
  name: string;
  file?(ok: (file: File) => void, fail: (e: unknown) => void): void;
  createReader?(): { readEntries(ok: (entries: Entry[]) => void, fail: (e: unknown) => void): void };
}

/** A drop's entries, taken while its event lasts, when it holds a folder; null otherwise (its files are taken as they are). */
export function entriesOf(dt: DataTransfer): Entry[] | null {
  const entries = [...dt.items].filter((i) => i.kind === "file").map((i) => (i.webkitGetAsEntry?.() ?? null) as Entry | null);
  return entries.length && entries.every((e) => e) && entries.some((e) => e!.isDirectory) ? (entries as Entry[]) : null;
}

/** The folders a file picked with a folder was in, from its path ("trip/day1/a.jpg"); none for a file picked alone. */
export const folderOf = (file: File) => file.webkitRelativePath.split("/").slice(0, -1).join("/") || undefined;

/**
 * The files under ``entries``, folders walked, with the folders each was in; hidden files in a folder (.DS_Store) left
 * out, what could not be read named.
 */
export async function walk(entries: Entry[]): Promise<{ files: File[]; folders: Map<File, string>; skipped: string[] }> {
  const files: File[] = [];
  const folders = new Map<File, string>();
  const skipped: string[] = [];
  const visit = async (e: Entry, folder: string): Promise<void> => {
    if (files.length >= MOST || (folder && e.name.startsWith("."))) return;
    if (e.isFile && e.file) {
      try {
        const file = await new Promise<File>((ok, fail) => e.file!(ok, fail));
        files.push(file);
        if (folder) folders.set(file, folder);
      } catch {
        skipped.push(e.name);
      }
      return;
    }
    if (!e.isDirectory || !e.createReader) return;
    const reader = e.createReader();
    // A folder's entries come a batch at a time, until an empty one.
    for (;;) {
      let batch: Entry[];
      try {
        batch = await new Promise<Entry[]>((ok, fail) => reader.readEntries(ok, fail));
      } catch {
        skipped.push(`${e.name}/`);
        return;
      }
      if (!batch.length) return;
      for (const child of batch) await visit(child, folder ? `${folder}/${e.name}` : e.name);
    }
  };
  for (const e of entries) await visit(e, "");
  if (files.length >= MOST) skipped.push(`the files past the first ${MOST.toLocaleString("en-US")}`);
  return { files, folders, skipped };
}
