// The bytes of a desk's files, kept in this browser (IndexedDB) so a desk closed and opened again has them: the files
// dropped on it, and the versions made of them, which take long to make again. Nothing here is sent anywhere, and the
// browser may throw it away when the disk is short: a file sent is then read back from its bucket, another is gone. A
// key is the desk's id and the card's ("desk/card"), with a version's setting after it ("desk/card@...").
import type { Squeezed } from "./shrink/targets";

const DB = "ai-toolkit-desks";
const STORE = "bytes";

let opening: Promise<IDBDatabase> | null = null;

function open(): Promise<IDBDatabase> {
  opening ??= new Promise((resolve, reject) => {
    const request = indexedDB.open(DB, 1);
    request.onupgradeneeded = () => request.result.createObjectStore(STORE);
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error("This browser keeps no files"));
  });
  // Asked again next time, rather than failing for as long as the page is open.
  opening.catch(() => (opening = null));
  return opening;
}

async function run<T>(mode: IDBTransactionMode, work: (store: IDBObjectStore) => IDBRequest<T>): Promise<T> {
  const tx = (await open()).transaction(STORE, mode);
  const request = work(tx.objectStore(STORE));
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve(request.result);
    tx.onabort = tx.onerror = () => reject(tx.error ?? new Error("The browser's store failed"));
  });
}

const fileKey = (desk: string, card: string) => `${desk}/${card}`;
const madeKey = (desk: string, card: string, setting: string) => `${desk}/${card}@${setting}`;
/** Every key that starts with ``prefix``. */
const under = (prefix: string) => IDBKeyRange.bound(prefix, `${prefix}\uffff`);

export const keepFile = (desk: string, card: string, file: File) => run("readwrite", (s) => s.put(file, fileKey(desk, card)));
export const keptFile = (desk: string, card: string) => run<File | undefined>("readonly", (s) => s.get(fileKey(desk, card)));
export const keepMade = (desk: string, card: string, setting: string, made: Squeezed) => run("readwrite", (s) => s.put({ ...made, preview: undefined }, madeKey(desk, card, setting)));
export const keptMade = (desk: string, card: string, setting: string) => run<Squeezed | undefined>("readonly", (s) => s.get(madeKey(desk, card, setting)));

const kept = async (range?: IDBKeyRange) => (await run("readonly", (s) => s.getAllKeys(range))) as string[];

/** The keys kept of a desk that it does not name any more. ``cards``: each card with the settings of its versions. */
export async function unnamed(desk: string, cards: ReadonlyMap<string, string[]>): Promise<string[]> {
  const named = new Set([...cards].flatMap(([card, settings]) => [fileKey(desk, card), ...settings.map((s) => madeKey(desk, card, s))]));
  return (await kept(under(`${desk}/`))).filter((key) => !named.has(key));
}

export async function forget(keys: string[]): Promise<void> {
  for (const key of keys) await run("readwrite", (s) => s.delete(key));
}

/** The desks whose files are kept here. */
export const keptDesks = async (): Promise<string[]> => [...new Set((await kept()).map((key) => key.split("/")[0]))];

/** Forget every file of a desk. */
export const dropDesk = (desk: string) => run("readwrite", (s) => s.delete(under(`${desk}/`)));
