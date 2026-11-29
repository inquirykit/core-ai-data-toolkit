// The drop-anywhere uploader of /admin: files dragged over any page, or pasted on it, open a board over the whole window
// that sorts them into the places they should go, says why, makes them smaller if asked, and sends them. Unseen until
// then.
// This part listens to the window and is all every page loads; the board (Stage.tsx: React Flow, the
// reading, Mediabunny's worker) loads with the first drag. A drag the page itself started (a row, a card) is not
// files, and is left to the page.
import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import { Boundary } from "../../shared/boundary";
import { entriesOf, walk } from "./read/dropped";
import type { Drop } from "./Stage";

const Stage = lazy(() => import("./Stage").then((m) => ({ default: m.Stage })));

const hasFiles = (e: DragEvent) => Boolean(e.dataTransfer && [...e.dataTransfer.types].includes("Files"));

/** Pasting into a field is the field's. */
const inField = (t: EventTarget | null) => t instanceof HTMLElement && (t.isContentEditable || Boolean(t.closest("input, textarea, [contenteditable]")));

/** A screenshot pasted is called image.png by the browser: it is named for when it was pasted instead. */
function pastedName(f: File, i: number): File {
  const m = /^image\.(\w+)$/i.exec(f.name);
  if (!m) return f;
  const t = new Date();
  const two = (n: number) => String(n).padStart(2, "0");
  const stamp = `${t.getFullYear()}-${two(t.getMonth() + 1)}-${two(t.getDate())} ${two(t.getHours())}.${two(t.getMinutes())}.${two(t.getSeconds())}`;
  return new File([f], `Pasted ${stamp}${i ? ` ${i + 1}` : ""}.${m[1]}`, { type: f.type, lastModified: f.lastModified });
}

/** What openUpload sends the uploader: files picked by a page rather than dropped. */
const OPEN = "admin:upload";

/** Open the uploader with ``files``, as if dropped in the middle of the window: a page's own Upload button does. */
export function openUpload(files: File[]): void {
  dispatchEvent(new CustomEvent<File[]>(OPEN, { detail: files }));
}

/** ``onOpenChange`` is told when the board opens and closes: the page under it is paused meanwhile. */
export function Upload({ onOpenChange }: { onOpenChange?(open: boolean): void }) {
  const [open, setOpen] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [drops, setDrops] = useState<Drop[]>([]);
  const holding = useRef(false);
  const count = useRef(0);
  useEffect(() => onOpenChange?.(open), [open, onOpenChange]);

  // Caught before the page's own drop targets, which the board covers.
  useEffect(() => {
    let leaving = 0;
    const stay = () => clearTimeout(leaving);
    const enter = (e: DragEvent) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      stay();
      setOpen(true);
      setDragging(true);
    };
    const over = (e: DragEvent) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      e.dataTransfer!.dropEffect = "copy";
      stay();
    };
    // A drag that leaves the window closes an empty board.
    const leave = (e: DragEvent) => {
      if (e.relatedTarget || !hasFiles(e)) return;
      stay();
      leaving = window.setTimeout(() => {
        setDragging(false);
        if (!holding.current) setOpen(false);
      }, 120);
    };
    const drop = (e: DragEvent) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      e.stopPropagation();
      stay();
      setDragging(false);
      const take = (files: File[], folders?: ReadonlyMap<File, string>) => {
        if (files.length) setDrops((prev) => [...prev, { n: ++count.current, files, folders }]);
        else if (!holding.current) setOpen(false);
      };
      // A folder is walked for its files; its entries are only there while the event lasts.
      const entries = entriesOf(e.dataTransfer!);
      if (!entries) return take([...e.dataTransfer!.files]);
      void walk(entries).then(({ files, folders, skipped }) => {
        if (skipped.length) toast.warning("Some of what was dropped could not be read", { description: skipped.join(", ") });
        take(files, folders);
      });
    };
    const paste = (e: ClipboardEvent) => {
      const files = [...(e.clipboardData?.files ?? [])];
      if (!files.length || inField(e.target)) return;
      e.preventDefault();
      setOpen(true);
      setDrops((prev) => [...prev, { n: ++count.current, files: files.map(pastedName) }]);
    };
    const picked = (e: Event) => {
      const files = (e as CustomEvent<File[]>).detail;
      if (!files.length) return;
      setOpen(true);
      setDrops((prev) => [...prev, { n: ++count.current, files }]);
    };
    addEventListener(OPEN, picked);
    addEventListener("paste", paste);
    addEventListener("dragenter", enter, true);
    addEventListener("dragover", over, true);
    addEventListener("dragleave", leave, true);
    addEventListener("drop", drop, true);
    return () => {
      stay();
      removeEventListener(OPEN, picked);
      removeEventListener("paste", paste);
      removeEventListener("dragenter", enter, true);
      removeEventListener("dragover", over, true);
      removeEventListener("dragleave", leave, true);
      removeEventListener("drop", drop, true);
    };
  }, []);

  const onTaken = useCallback((n: number) => setDrops((prev) => prev.filter((d) => d.n !== n)), []);
  const onClose = useCallback(() => {
    setDrops([]);
    setOpen(false);
  }, []);

  if (!open) return null;
  return (
    <Boundary what="Upload">
      <Suspense fallback={<div className="fixed inset-0 z-[70] bg-[#04060d]/90" />}>
        <Stage dragging={dragging} drops={drops} onTaken={onTaken} holding={holding} onClose={onClose} />
      </Suspense>
    </Boundary>
  );
}
