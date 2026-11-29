// The upload board over the page, once files were dragged in (Upload.tsx loads it then): it reads each file (read/),
// picks its place with the rules against what the service holds (route/), makes the chosen ones smaller (shrink/),
// draws the boxes and the light (board/, light/), and sends what the admin settled (send/). One session reducer holds
// the upload; the board's parts read it through UploadContext.
import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import { toast } from "sonner";
import { ReactFlowProvider } from "@xyflow/react";
import { Loader2, Square, Upload as UploadIcon, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { fmtBytes, plural } from "../../shared/format";
import { Board, useSteadyOrder } from "./board/Board";
import { inDialog, NewBucketDialog, type Ask } from "./board/bucket";
import { concerns } from "./board/cards";
import { UploadContext, useUpload, type Upload } from "./board/context";
import { PickButtons } from "./board/parts";
import { rgb, useScene } from "./light/gl";
import { makeLive, makeScene, type BoardScene } from "./light/scene";
import { detail, limited } from "./read/facts";
import { GROUP, grouped, sniff, type Dropped } from "./read/sniff";
import { useKnown } from "./route/known";
import { plan as makePlan, shownPlaces } from "./route/rules";
import { sendAll, type Part } from "./send/send";
import { EMPTY, session as reduce, type Sent } from "./session";
import { useShrink } from "./shrink/queue";
import { readDefaults, sentSize, writeDefaults, type Defaults } from "./shrink/targets";

/** What a send changes, loaded again after it: the rows of buckets and tables, the workspaces, the queue (imports),
 * and where the board looks for files already sent. */
const SENT_CHANGES = [["db"], ["get", "/db"], ["get", "/db/{workspace}"], ["get", "/db/{workspace}/{table}"], ["get", "/queue"], ["upload", "there"]] as const;

/** Files dropped, waiting for the board to take them: where they were let go, numbered. */
export interface Drop {
  n: number;
  files: File[];
  x: number;
  y: number;
}

/** The pointer while files are dragged over the window, kept by Upload.tsx; ``moved`` tells the light. */
export interface Pointer {
  dragging: boolean;
  x: number;
  y: number;
  moved(): void;
}

interface StageProps {
  dragging: boolean;
  drops: Drop[];
  onTaken(n: number): void;
  pointer: React.RefObject<Pointer>;
  /** Whether the board holds files: a drag that leaves the window closes an empty one. */
  holding: React.RefObject<boolean>;
  onClose(): void;
}

export function Stage({ dragging, drops, onTaken, pointer, holding, onClose }: StageProps) {
  const client = useApi();
  const [session, dispatch] = useReducer(reduce, EMPTY);
  const [defaults, setDefaultsState] = useState<Defaults>(readDefaults);
  const setDefaults = useCallback((d: Defaults) => {
    setDefaultsState(d);
    writeDefaults(d);
  }, []);
  const live = useMemo(makeLive, []);
  const scene = useRef<BoardScene | null>(null);
  const nums = useRef(new Map<string, number>());
  const counter = useRef(0);
  const numOf = useCallback((id: string) => nums.current.get(id) ?? 0, []);
  holding.current = session.files.length > 0;

  // The pointer, while files are dragged over the window, draws the light's portal.
  useEffect(() => {
    pointer.current.moved = () => {
      live.dragging = pointer.current.dragging;
      live.hover.x = pointer.current.x;
      live.hover.y = pointer.current.y;
      live.wake();
    };
    return () => {
      pointer.current.moved = () => {};
    };
  }, [pointer, live]);

  // Files land on the board where they were let go: each bursts into its points there, then is read, a few at a
  // time. One that cannot be read at all (a file gone since) is named and left out; the others go on.
  const read = useMemo(() => limited(4), []);
  const onBoard = useRef(new Set<string>());
  onBoard.current = new Set(session.files.map((d) => d.id));
  const take = useCallback(
    async (files: File[], x: number, y: number) => {
      const tried = await Promise.allSettled(files.map(sniff));
      const sniffed = tried.flatMap((t) => (t.status === "fulfilled" ? [t.value] : []));
      const lost = files.filter((_, i) => tried[i].status === "rejected").map((f) => f.name);
      if (lost.length) toast.warning(lost.length === 1 ? `${lost[0]} could not be read` : `${lost.length} files could not be read`, { description: lost.join(", ") });
      if (!sniffed.length) return;
      dispatch({ type: "add", files: sniffed });
      for (const d of sniffed) onBoard.current.add(d.id);
      const [ox, oy, zoom] = live.view;
      live.shock = { x, y, t: performance.now() / 1000 };
      for (const d of sniffed) {
        const n = ++counter.current;
        nums.current.set(d.id, n);
        scene.current?.burst(n, rgb(GROUP[d.group].color), d.size, (x - ox) / zoom, (y - oy) / zoom);
        void read(() => detail(d)).then((extra) => {
          // Taken off the board before it was read: its picture goes with it.
          if (!onBoard.current.has(d.id)) {
            if (extra.preview) URL.revokeObjectURL(extra.preview);
            return;
          }
          dispatch({ type: "read", id: d.id, extra });
        });
      }
    },
    [live, read],
  );
  // Each drop taken once, though an effect may run twice (React's development mode does).
  const taken = useRef(new Set<number>());
  useEffect(() => {
    for (const d of drops) {
      if (taken.current.has(d.n)) continue;
      taken.current.add(d.n);
      onTaken(d.n);
      void take(d.files, d.x, d.y);
    }
  }, [drops, onTaken, take]);

  // An image's preview goes with its file.
  const previews = useRef(new Map<string, string>());
  useEffect(() => {
    const present = new Set(session.files.map((d) => d.id));
    for (const [id, url] of previews.current) {
      if (present.has(id)) continue;
      URL.revokeObjectURL(url);
      previews.current.delete(id);
    }
    for (const d of session.files) if (d.preview) previews.current.set(d.id, d.preview);
  }, [session.files]);
  useEffect(() => () => previews.current.forEach((url) => URL.revokeObjectURL(url)), []);

  const sentIds = useMemo(() => new Set([...session.sent].filter(([, s]) => s.state === "done").map(([id]) => id)), [session.sent]);
  const { known, reading, error } = useKnown(true, session, sentIds);
  const plan = useMemo(() => makePlan(session.files, known, session.chosen), [session.files, known, session.chosen]);
  const listed = useMemo(() => shownPlaces(session.files, plan, known), [session.files, plan, known]);
  const places = useSteadyOrder(listed, [...plan.routes.values()].some((r) => r.chosen));
  const keep = useCallback((d: Dropped) => session.keep.get(d.id) ?? Boolean(defaults.keep), [session.keep, defaults.keep]);

  // A file made smaller draws its light in, where its card is.
  const squeezed = useCallback(
    (id: string) => {
      const at = live.targets.get(numOf(id));
      if (at) scene.current?.squeeze(numOf(id), rgb("#6ee7b7"), at);
    },
    [live, numOf],
  );
  const shrunk = useShrink(session.files, defaults, session.sizes, squeezed);

  // What the New bucket dialog was opened for, while it is open.
  const [asking, setAsking] = useState<Ask | null>(null);

  // Sending: each file's progress a few times a second, and its light rising once it is in; then what it changed is
  // loaded again wherever the page shows it. The parts of each file that are in are kept for a try again.
  const stop = useRef<AbortController | null>(null);
  const parts = useRef(new Map<string, Set<Part>>());
  const send = useAction(async () => {
    const done = new Set([...session.sent].filter(([, s]) => s.state === "done").map(([id]) => id));
    const byId = new Map(session.files.map((d) => [d.id, d]));
    const told = new Map<string, number>();
    const report = (id: string, sent: Sent) => {
      if (sent.state === "sending") {
        const share = Math.floor((sent.sent / Math.max(1, sent.total)) * 50);
        if (told.get(id) === share) return;
        told.set(id, share);
      }
      dispatch({ type: "sent", id, sent });
      const d = byId.get(id);
      const at = live.targets.get(numOf(id));
      if (sent.state === "done" && d && at) scene.current?.lift(numOf(id), rgb(GROUP[d.group].color), at);
    };
    const ctrl = new AbortController();
    stop.current = ctrl;
    try {
      await sendAll(session.files, { client, plan, shrunk, keep, report, parts: parts.current, signal: ctrl.signal }, done);
    } finally {
      stop.current = null;
    }
  }, { invalidates: SENT_CHANGES, failed: "The upload stopped" });
  const sending = send.busy;

  // Closing a board that holds files not sent asks first: Cancel or Escape would otherwise drop them all.
  const [confirming, setConfirming] = useState(false);
  const unsent = session.files.filter((d) => session.sent.get(d.id)?.state !== "done").length;
  const close = useCallback(
    (sure = false) => {
      if (sending) return;
      if (unsent && !sure) return setConfirming(true);
      setConfirming(false);
      setAsking(null);
      dispatch({ type: "clear" });
      nums.current.clear();
      parts.current.clear();
      onClose();
    },
    [sending, unsent, onClose],
  );

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented || inDialog(e) || document.activeElement instanceof HTMLSelectElement || document.activeElement instanceof HTMLInputElement) return;
      if (confirming) setConfirming(false);
      else close();
    };
    addEventListener("keydown", onKey);
    return () => removeEventListener("keydown", onKey);
  }, [close, confirming]);

  const context: Upload = { session, dispatch, ask: setAsking, plan, known, places, defaults, setDefaults, shrunk, keep, sending };
  return (
    <UploadContext.Provider value={context}>
      <Overlay
        dragging={dragging}
        live={live}
        scene={scene}
        reading={reading}
        readError={error}
        onAdd={(files) => void take(files, innerWidth / 2, innerHeight / 2)}
        onClose={() => close()}
        confirming={confirming ? unsent : 0}
        onKeep={() => setConfirming(false)}
        onDiscard={() => close(true)}
        onUpload={() => void send.run()}
        onStop={() => stop.current?.abort()}
      >
        <ReactFlowProvider>
          <div className="absolute inset-0">
            <Board live={live} scene={scene} numOf={numOf} />
          </div>
        </ReactFlowProvider>
      </Overlay>
      <NewBucketDialog ask={sending ? null : asking} onClose={() => setAsking(null)} />
    </UploadContext.Provider>
  );
}

const BAR = "absolute bottom-5 left-1/2 z-20 flex -translate-x-1/2 items-center gap-2 rounded-2xl bg-[#0a0f1f]/90 p-2 pl-3 text-sm shadow-[0_20px_60px_rgba(0,0,0,0.6)] ring-1 ring-white/12";

interface OverlayProps {
  dragging: boolean;
  live: ReturnType<typeof makeLive>;
  scene: React.RefObject<BoardScene | null>;
  reading: boolean;
  readError: string | null;
  onAdd(files: File[]): void;
  onClose(): void;
  /** How many files not sent closing would drop, while it asks; 0 otherwise. */
  confirming: number;
  onKeep(): void;
  onDiscard(): void;
  onUpload(): void;
  onStop(): void;
  children: React.ReactNode;
}

/** The window-filling stage: the board, the light over it, and the bars. */
function Overlay({ dragging, live, scene, reading, readError, onAdd, onClose, confirming, onKeep, onDiscard, onUpload, onStop, children }: OverlayProps) {
  const { session, plan, shrunk, sending } = useUpload();
  const canvas = useRef<HTMLCanvasElement>(null);
  // At one pixel per CSS pixel: the light is soft, and a full window at 2× costs four times the fill.
  const { failed, wake } = useScene(canvas, (gl) => (scene.current = makeScene(gl, live)), 1);
  live.wake = wake;
  const items = session.files;
  const empty = items.length === 0;
  const sendable = items;
  const done = sendable.filter((d) => session.sent.get(d.id)?.state === "done");
  const failedSends = sendable.filter((d) => session.sent.get(d.id)?.state === "failed");
  const left = sendable.length - done.length;
  const used = plan.places.filter((p) => sendable.some((d) => plan.routes.get(d.id)?.place === p.id)).length;
  const toLook = items.filter((d) => session.sent.get(d.id)?.state !== "done" && concerns(d, plan.routes.get(d.id)).length).length;
  const [before, after] = [sendable.reduce((s, d) => s + d.size, 0), sendable.reduce((s, d) => s + sentSize(d, shrunk.get(d.id)), 0)];
  const shrinking = [...shrunk.values()].filter((s) => s.state === "working").length;
  const reads = items.filter((d) => !d.ready).length;
  const progress = sendable.reduce(
    (acc, d) => {
      const s = session.sent.get(d.id);
      const total = sentSize(d, shrunk.get(d.id));
      return [acc[0] + (s?.state === "done" ? total : s?.state === "sending" ? (s.sent / Math.max(1, s.total)) * total : 0), acc[1] + total];
    },
    [0, 0],
  );
  const boxes = used === 1 ? "1 box" : `${used} boxes`;

  return (
    <div
      className="fixed inset-0 z-[70] overflow-hidden text-white animate-in fade-in duration-300"
      style={{ background: "radial-gradient(1400px 900px at 50% -10%, #0c1433 0%, #060a1a 45%, #04060d 100%)" }}
    >
      {children}
      {/* Over the board, so a file's light is seen landing on its card; it lets every click through. */}
      <canvas ref={canvas} className="pointer-events-none absolute inset-0 z-10 size-full" />
      {failed.current && <p className="absolute inset-x-0 top-3 text-center text-xs text-white/60">This browser has no WebGL2: the board works, without its light.</p>}

      {empty && (
        <div className="pointer-events-none absolute inset-0 z-20 grid place-content-center justify-items-center gap-3 text-center">
          <p className="text-4xl font-semibold tracking-tight">{dragging ? "Let go anywhere" : "Drop files to sort them"}</p>
          <p className="max-w-md text-white/60">Each file is read here first, nothing is sent yet: what it is, what is in it, and where it should go in the service.</p>
          {!dragging && (
            <PickButtons className="pointer-events-auto mt-2 justify-center" onFiles={onAdd}>
              <Button type="button" size="sm" variant="ghost" className="text-white/60 hover:bg-white/10 hover:text-white" onClick={onClose}>
                Close
              </Button>
            </PickButtons>
          )}
        </div>
      )}

      {!empty && (
        <header className="pointer-events-none absolute top-4 left-4 z-20 grid gap-1">
          <h2 className="text-lg font-semibold tracking-tight">Upload</h2>
          <p className="text-sm text-white/70 tabular-nums">
            {plural(items.length, "file")} · {fmtBytes(items.reduce((s, d) => s + d.size, 0))} · {plural(grouped(items).length, "kind")} → {boxes}
          </p>
          <p className="text-xs text-white/45">
            {reading
              ? "Reading the service's buckets and tables…"
              : readError
                ? `Could not read the service: ${readError}`
                : "Each box is where its files go. Drag a file, a group or a whole box into another box to move them; Shift-drag to pick several. Click a file, a group or a box to see all of it, and to choose how small it is sent."}
          </p>
        </header>
      )}

      {dragging && !empty && (
        <div className="pointer-events-none absolute inset-x-0 top-4 z-20 flex justify-center">
          <span className="rounded-full bg-sky-400/15 px-4 py-1.5 text-sm text-sky-100 ring-1 ring-sky-300/40">Let go to add them to the board</span>
        </div>
      )}

      {!empty && confirming > 0 && (
        <div className={BAR} role="alertdialog" aria-label="Discard the files not sent?">
          <span className="whitespace-nowrap text-white/85">
            Discard {confirming === 1 ? "the file" : `the ${confirming} files`} not sent?
          </span>
          <Button type="button" size="sm" variant="ghost" className="text-white/70 hover:bg-white/10 hover:text-white" onClick={onKeep} autoFocus>
            Keep {confirming === 1 ? "it" : "them"}
          </Button>
          <Button type="button" size="sm" className="bg-red-500 text-white hover:bg-red-400" onClick={onDiscard}>
            <X aria-hidden="true" /> Discard
          </Button>
        </div>
      )}

      {!empty && !confirming && (
        <div className={BAR}>
          <span className="whitespace-nowrap text-white/70 tabular-nums">
            {sending ? (
              <>
                Sending {plural(left, "file")} · {Math.round((progress[0] / Math.max(1, progress[1])) * 100)}%
              </>
            ) : done.length && !left ? (
              <span className="text-emerald-300">All {plural(done.length, "file")} sent</span>
            ) : (
              <>
                {plural(left, "file")} to send · {after < before ? <>{fmtBytes(before)} → <span className="text-emerald-300">{fmtBytes(after)}</span></> : fmtBytes(before)}
                {done.length > 0 && <span className="text-emerald-300"> · {done.length} sent</span>}
                {failedSends.length > 0 && <span className="text-red-300"> · {failedSends.length} failed</span>}
                {toLook > 0 && <span className="text-amber-300"> · {toLook} to look at</span>}
              </>
            )}
          </span>
          {!sending && <PickButtons className="flex-nowrap" onFiles={onAdd} />}
          {sending ? (
            <Button type="button" size="sm" variant="ghost" className="text-white/70 hover:bg-white/10 hover:text-white" onClick={onStop}>
              <Square aria-hidden="true" /> Stop
            </Button>
          ) : (
            <Button type="button" size="sm" variant="ghost" className="text-white/70 hover:bg-white/10 hover:text-white" onClick={onClose}>
              <X aria-hidden="true" /> {done.length && !left ? "Close" : "Cancel"} <kbd className="ml-1 rounded bg-white/10 px-1 font-mono text-[10px]">Esc</kbd>
            </Button>
          )}
          {!(done.length && !left) && (
            <Button type="button" size="sm" className="bg-sky-400 text-slate-950 hover:bg-sky-300" disabled={sending || left === 0 || shrinking > 0 || reads > 0 || reading} onClick={onUpload}>
              {shrinking > 0 || reads > 0 || reading ? <Loader2 className="animate-spin" aria-hidden="true" /> : <UploadIcon aria-hidden="true" />}
              {shrinking > 0
                ? `Making ${plural(shrinking, "file")} smaller…`
                : reads > 0
                  ? `Reading ${plural(reads, "file")}…`
                  : reading
                    ? "Reading the service's buckets…"
                  : failedSends.length && !sending
                    ? `Try ${plural(left, "file")} again`
                    : `Upload ${plural(left, "file")} into ${boxes}`}
            </Button>
          )}
        </div>
      )}
    </div>
  );
}
