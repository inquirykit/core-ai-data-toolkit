// What a file is called in its bucket: the name it was dropped with, one the admin typed, or one a pattern made for
// many files at once ("{date} {n}", "{folder}/{name}"); the same words fill a file's fields ("label" = "{parent}"). Its extension is always its own, so a name never says another kind than its
// bytes. A name is one the service takes (buckets/files.py): 1 to 255 characters, not only spaces, no control characters.
import type { Dropped } from "../read/sniff";

export const MOST_NAME = 255;

/** Why the service would refuse ``name``; null when it takes it. */
export function nameProblem(name: string): string | null {
  if (!name.trim()) return "A name needs more than spaces";
  if (name.length > MOST_NAME) return `A name is at most ${MOST_NAME} characters, not ${name.length}`;
  if (/[\u0000-\u001f\u007f]/.test(name)) return "A name holds no control characters (a new line, a tab…)";
  return null;
}

/** A name's extension with its dot (".jpg"), or none; a leading dot (".env") starts a name, not an extension. */
export const extOf = (name: string) => {
  const i = name.lastIndexOf(".");
  return i > 0 ? name.slice(i) : "";
};

/** A name without its extension. */
export const stemOf = (name: string) => name.slice(0, name.length - extOf(name).length);

/** A file named ``stem``, its own extension kept. */
export const named = (d: Dropped, stem: string) => stem.trim() + extOf(d.file.name);

/** What a pattern may say, and what each becomes. */
export const TOKENS: [string, string][] = [
  ["{name}", "its own name"],
  ["{n}", "its number: 01, 02…"],
  ["{date}", "the day it was taken, else last changed"],
  ["{folder}", "the folders it was in: trip/day1"],
  ["{parent}", "the folder it was in: day1"],
];

/** A day as "2026-11-29", where the browser is. */
const day = (ms: number) => {
  const t = new Date(ms);
  return `${t.getFullYear()}-${String(t.getMonth() + 1).padStart(2, "0")}-${String(t.getDate()).padStart(2, "0")}`;
};

/** ``pattern`` filled in for the ``i``th of ``count`` files: its own name, its number, the day it was taken, its
 * folders and the one it was in (none for a file dropped alone, and no slash left over). */
export function filled(pattern: string, d: Dropped, i: number, count: number): string {
  const width = Math.max(2, String(count).length);
  const value: Record<string, () => string> = {
    name: () => stemOf(d.file.name),
    n: () => String(i + 1).padStart(width, "0"),
    date: () => d.taken?.slice(0, 10) ?? day(d.file.lastModified),
    folder: () => d.folder ?? "",
    parent: () => d.folder?.split("/").pop() ?? "",
  };
  return pattern.replace(/\{(name|n|date|folder|parent)\}/g, (_, k: string) => value[k]()).replace(/\/{2,}/g, "/").replace(/^\//, "");
}

/** The name ``pattern`` gives the ``i``th of ``count`` files, its extension its own. */
export const patterned = (pattern: string, d: Dropped, i: number, count: number) => named(d, filled(pattern, d, i, count));
