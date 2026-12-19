// Files dropped or pasted anywhere in /admin go on a desk: the one that is open, else a new one, which then opens. This
// part listens to the window and is all every page loads; the desk itself loads with its section. A drag the page itself
// started (a row, a card) is not files, and is left to the page.
import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { locationFromHash } from "../data/data";
import { datedTitle, deskFromHash, deskHash } from "./address";
import { hand, type Incoming } from "./incoming";
import { entriesOf, walk } from "./read/dropped";
import { DESKS } from "./work/useSaved";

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

/** What ``openOnDesk`` tells the listener: files picked by a page rather than dropped. */
const OPEN = "admin:upload";

/** Put ``files`` on a desk, as if dropped on the page: a page's own Upload button does. */
export function openOnDesk(files: File[]): void {
  dispatchEvent(new CustomEvent<File[]>(OPEN, { detail: files }));
}

export function Drop() {
  const client = useApi();
  const [over, setOver] = useState(false);
  const make = useAction((title: string) => client.post("/desks", { body: { title, nodes: [], chat: { conversation: null, model: "" } } }), {
    invalidates: [DESKS],
    failed: "A desk for the files could not be made",
  });
  const making = useRef(false);

  // The listeners are set once; what they call is the newest.
  const bring = useRef<(drop: Incoming) => Promise<void>>(null!);
  bring.current = async (drop) => {
    if (deskFromHash(location.hash)) return hand(drop);
    const { workspace, table } = locationFromHash(location.hash);
    hand({ ...drop, client: undefined, here: workspace ? { workspace, table } : undefined });
    // A second drop while the desk is being made waits for the same one.
    if (making.current) return;
    making.current = true;
    const desk = await make.run(datedTitle());
    making.current = false;
    if (desk) location.hash = deskHash(desk.id);
  };

  // Caught before the page's own drop targets.
  useEffect(() => {
    let leaving = 0;
    const stay = () => clearTimeout(leaving);
    const enter = (e: DragEvent) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      stay();
      setOver(true);
    };
    const moved = (e: DragEvent) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      e.dataTransfer!.dropEffect = "copy";
      stay();
    };
    const leave = (e: DragEvent) => {
      if (e.relatedTarget || !hasFiles(e)) return;
      stay();
      leaving = window.setTimeout(() => setOver(false), 120);
    };
    const drop = (e: DragEvent) => {
      if (!hasFiles(e)) return;
      e.preventDefault();
      e.stopPropagation();
      stay();
      setOver(false);
      const client = { x: e.clientX, y: e.clientY };
      // A folder is walked for its files; its entries are only there while the event lasts.
      const entries = entriesOf(e.dataTransfer!);
      if (!entries) return void bring.current({ files: [...e.dataTransfer!.files], client });
      void walk(entries).then(({ files, folders, skipped }) => {
        if (skipped.length) toast.warning("Some of what was dropped could not be read", { description: skipped.join(", ") });
        if (files.length) void bring.current({ files, folders, client });
      });
    };
    const paste = (e: ClipboardEvent) => {
      const files = [...(e.clipboardData?.files ?? [])];
      if (!files.length || inField(e.target)) return;
      e.preventDefault();
      void bring.current({ files: files.map(pastedName) });
    };
    const picked = (e: Event) => {
      const files = (e as CustomEvent<File[]>).detail;
      if (files.length) void bring.current({ files });
    };
    addEventListener(OPEN, picked);
    addEventListener("paste", paste);
    addEventListener("dragenter", enter, true);
    addEventListener("dragover", moved, true);
    addEventListener("dragleave", leave, true);
    addEventListener("drop", drop, true);
    return () => {
      stay();
      removeEventListener(OPEN, picked);
      removeEventListener("paste", paste);
      removeEventListener("dragenter", enter, true);
      removeEventListener("dragover", moved, true);
      removeEventListener("dragleave", leave, true);
      removeEventListener("drop", drop, true);
    };
  }, []);

  if (!over) return null;
  return (
    <div className="pointer-events-none fixed inset-2 z-[70] grid place-content-center rounded-xl border-2 border-dashed border-primary bg-background/60 animate-in fade-in">
      <span className="rounded-lg border bg-card px-4 py-2 text-sm font-medium shadow-sm">{deskFromHash(location.hash) ? "Let go to put them on this desk" : "Let go to put them on a new desk"}</span>
    </div>
  );
}
