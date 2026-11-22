import { lazy, useEffect, useState, type ComponentType } from "react";

/** What the location hash points at, by ``parse``, following the hash as it changes. */
export function useHash<T>(parse: (hash: string) => T): T {
  const [value, setValue] = useState(() => parse(location.hash));
  useEffect(() => {
    const follow = () => setValue(parse(location.hash));
    addEventListener("hashchange", follow);
    return () => removeEventListener("hashchange", follow);
  }, [parse]);
  return value;
}

/**
 * A location hash as its path, decoded part by part, and its query: "#/data/app/_graph?t=people" gives
 * parts ["data", "app", "_graph"] and t=people. Each section's parser picks what it needs out of these.
 */
export function parseHash(hash: string): { parts: string[]; params: URLSearchParams } {
  const [path, query = ""] = hash.replace(/^#\/?/, "").split("?");
  return { parts: path.split("/").filter(Boolean).map(decodeSegment), params: new URLSearchParams(query) };
}

/** ``value`` as it was ``ms`` ago, once it has stopped changing: typing in a filter is not a load per keystroke. */
export function useDebounced<T>(value: T, ms: number): T {
  const [settled, setSettled] = useState(value);
  useEffect(() => {
    const timer = setTimeout(() => setSettled(value), ms);
    return () => clearTimeout(timer);
  }, [value, ms]);
  return settled;
}

/** A hash segment decoded; one with a bad escape ("50%") as it is, rather than a URIError for the whole page. */
function decodeSegment(part: string): string {
  try {
    return decodeURIComponent(part);
  } catch {
    return part;
  }
}

/** Save ``blob`` as a file named ``name``: a link clicked for the user. */
function save(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  URL.revokeObjectURL(url);
}

/** Save ``text`` as a file named ``name``. */
export function download(name: string, text: string, type = "application/json") {
  save(new Blob([text], { type }), name);
}

/** The browser's picker of a file to save to (Chrome, Edge), which TypeScript's DOM types do not name yet. */
type SavePicker = (options: { suggestedName: string }) => Promise<FileSystemFileHandle>;

/** Bytes past which a reply is not held in the page's memory to be saved, where the browser can help it. */
const HELD_BYTES = 64 * 1024 * 1024;

/**
 * Save a reply's body (``client.raw``) as a file named ``name``. One that says it is larger than HELD_BYTES (a
 * backup, a bucket's file) is written as it arrives to a file the admin picks, where the browser lets the page
 * (Chrome, Edge), so gigabytes never sit in the page's memory. Otherwise (a table's export, which streams without a
 * size, is saved without a dialog), or when the browser will not show the picker (the click too long ago), it is read
 * whole, then saved as plain bytes whatever type it came with: the link to it is an object URL of this origin, which
 * must never open as a page here (an uploaded web page would then run beside the key the admin keeps).
 */
export async function downloadResponse(response: Response, name: string) {
  const pick = (globalThis as { showSaveFilePicker?: SavePicker }).showSaveFilePicker;
  const size = Number(response.headers.get("Content-Length") ?? NaN);
  if (pick && response.body && size > HELD_BYTES) {
    let file: FileSystemFileHandle | null = null;
    try {
      file = await pick({ suggestedName: name });
    } catch (e) {
      if (e instanceof DOMException && e.name === "AbortError") {
        await response.body.cancel(); // the picker closed: nothing saved
        return;
      }
    }
    if (file) {
      await response.body.pipeTo(await file.createWritable());
      return;
    }
  }
  save(new Blob([await response.blob()], { type: "application/octet-stream" }), name);
}

/** When the page was last opened again for scripts that were gone, so a load that keeps failing is not a loop. */
const RELOADED_AT = "pages-reloaded-at";

/**
 * A part loaded when it is first drawn (React's lazy). A rebuild of the pages renames their scripts and removes the
 * old ones, which a page opened before it still names: such a load fails, and the page is opened again, at most once
 * a minute, to name the new ones. React keeps a failed load, so without this only a reload by hand would do.
 */
export function lazyPart<T extends ComponentType<any>>(load: () => Promise<{ default: T }>) {
  return lazy(() =>
    load().catch((error: unknown) => {
      reloadForNewScripts();
      throw error;
    }),
  );
}

/** Open the page again for the scripts a rebuild named anew, unless it was in the last minute. */
export function reloadForNewScripts() {
  let last = 0;
  try {
    last = Number(sessionStorage.getItem(RELOADED_AT)) || 0;
    sessionStorage.setItem(RELOADED_AT, String(Date.now()));
  } catch {
    /* no storage (a private window): reloaded all the same */
  }
  if (Date.now() - last > 60_000) location.reload();
}
