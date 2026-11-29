// The gallery: a few files, each a large tile showing the file itself, laid out to fill the window (layout.ts). A
// tile's label says where it goes ("crm / photos") and is the list to send it elsewhere; under the file, in numbers,
// what is sent and how far it got (tile.ts). A click opens the same panel as the board's, and the tiles make room for
// it. Board.tsx is the view of many files.
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, Check, ChevronDown, X } from "lucide-react";
import { cn } from "@/lib/utils";
import { BOX_COLOR, BOX_ICON, concerns, Inspector, NEW_CHOICE, PlaceOptions } from "../board/cards";
import { inDialog } from "../board/bucket";
import { useUpload } from "../board/context";
import type { Dropped } from "../read/sniff";
import { choices } from "../route/rules";
import { tiles, type Rect } from "./layout";
import { Media } from "./media";
import { aspectOf, measures, progressOf } from "./tile";

/** The room between tiles, and what the frame leaves for the bars above and below, and for the panel. */
const GAP = 18;
const PANEL = 390;

export function Gallery() {
  const { session } = useUpload();
  const items = session.files;
  const [picked, setPicked] = useState<string | null>(null);
  const one = picked && items.some((d) => d.id === picked) ? picked : null;

  // The frame's size, followed as the window or the panel changes it.
  const frame = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState({ w: 0, h: 0 });
  useLayoutEffect(() => {
    const el = frame.current;
    if (!el) return;
    const seen = new ResizeObserver(() => setSize({ w: el.clientWidth, h: el.clientHeight }));
    seen.observe(el);
    return () => seen.disconnect();
  }, []);
  // Laid out again only when a shape or the frame changes, not on every progress tick.
  const shapes = items.map((d) => aspectOf(d).toFixed(3)).join();
  const { rects, height } = useMemo(() => tiles(shapes ? shapes.split(",").map(Number) : [], size.w, size.h, GAP), [shapes, size.w, size.h]);

  // Escape closes the panel first; only then does it close the gallery (Stage.tsx).
  useEffect(() => {
    if (!one) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || document.activeElement instanceof HTMLSelectElement || inDialog(e)) return;
      e.stopImmediatePropagation();
      setPicked(null);
    };
    addEventListener("keydown", onKey, true);
    return () => removeEventListener("keydown", onKey, true);
  }, [one]);

  return (
    <>
      <div
        ref={frame}
        className="absolute top-[118px] bottom-[96px] left-10 overflow-x-hidden overflow-y-auto transition-[right] duration-300"
        style={{ right: one ? PANEL : 40 }}
      >
        <div className="relative" style={{ height }}>
          {items.map((d, i) => rects[i] && <Tile key={d.id} d={d} rect={rects[i]} picked={one === d.id} onPick={setPicked} />)}
        </div>
      </div>
      {one && <Inspector picked={{ file: one }} onPick={(p) => setPicked(p && "file" in p ? p.file : null)} />}
    </>
  );
}

function Tile({ d, rect, picked, onPick }: { d: Dropped; rect: Rect; picked: boolean; onPick(id: string | null): void }) {
  const { plan, known, places, session, shrunk, dispatch, ask, sending } = useUpload();
  const [hover, setHover] = useState(false);
  const route = plan.routes.get(d.id);
  const place = places.find((p) => p.id === route?.place) ?? plan.places.find((p) => p.id === route?.place);
  const sq = shrunk.get(d.id);
  const sent = session.sent.get(d.id);
  const progress = progressOf(d, sq, sent);
  const warn = sent?.state === "done" ? [] : concerns(d, route);
  const roomy = rect.w > 340 && rect.h > 300;
  const Icon = place ? BOX_ICON[place.kind] : null;
  const fresh = place?.kind === "new-bucket" || place?.kind === "new-table";
  return (
    <div
      role="button"
      tabIndex={0}
      aria-label={d.name}
      className={cn(
        "group absolute cursor-pointer overflow-hidden rounded-[22px] bg-[#0b1122] text-white outline-none transition-[left,top,width,height,box-shadow] duration-300 ease-out animate-in fade-in zoom-in-95",
        picked ? "ring-2 ring-white/80" : sent?.state === "failed" ? "ring-2 ring-red-400/70" : "ring-1 ring-white/10 hover:ring-white/25 focus-visible:ring-2 focus-visible:ring-sky-300",
      )}
      style={{ left: rect.x, top: rect.y, width: rect.w, height: rect.h }}
      onMouseEnter={() => setHover(true)}
      onMouseLeave={() => setHover(false)}
      onClick={() => onPick(picked ? null : d.id)}
      onKeyDown={(e) => {
        if (e.key === "Enter" && e.target === e.currentTarget) onPick(d.id);
      }}
    >
      <Media d={d} sq={sq} hover={hover} roomy={roomy} />
      <div className="pointer-events-none absolute inset-x-0 top-0 h-24 bg-gradient-to-b from-black/50 to-transparent" />
      <div className="pointer-events-none absolute inset-x-0 bottom-0 h-32 bg-gradient-to-t from-black/80 via-black/40 to-transparent" />

      {/* Where it goes: the label is the list of places it could go instead. */}
      {place && route && (
        <label
          className={cn(
            "absolute top-3.5 left-3.5 flex max-w-[calc(100%-4.5rem)] items-center gap-1.5 rounded-xl bg-black/65 px-3 py-1.5 text-[14px] font-medium ring-1 ring-white/10 backdrop-blur-md",
            !sending && "cursor-pointer hover:bg-black/80",
          )}
          title={route.why}
          onClick={(e) => e.stopPropagation()}
        >
          {Icon && <Icon className="size-4 shrink-0" style={{ color: BOX_COLOR[place.kind] }} aria-hidden="true" />}
          <span className="shrink-0 text-white/55">{place.workspace} /</span>
          <span className="truncate">{place.name}</span>
          {fresh && <span className="shrink-0 rounded bg-purple-400/25 px-1 text-[11px] text-purple-100">new</span>}
          {!sending && <ChevronDown className="size-3.5 shrink-0 text-white/50" aria-hidden="true" />}
          <select
            aria-label={`Where ${d.name} goes`}
            className="absolute inset-0 cursor-pointer opacity-0 disabled:cursor-default"
            value={route.place}
            disabled={sending}
            onChange={(e) => (e.target.value === NEW_CHOICE ? ask({ ids: [d.id] }) : dispatch({ type: "choose", ids: [d.id], place: e.target.value }))}
          >
            <PlaceOptions places={choices(d, known)} />
          </select>
        </label>
      )}

      {/* How it went, what to look at, or (on hover) take it off the upload. */}
      <div className="absolute top-3.5 right-3.5 flex items-center gap-1.5">
        {sent?.state === "done" ? (
          <span className="grid size-7 place-content-center rounded-full bg-emerald-500 shadow-lg" title={sent.note}>
            <Check className="size-4" aria-label="Sent" />
          </span>
        ) : sent?.state === "failed" ? (
          <span className="grid size-7 place-content-center rounded-full bg-red-500 shadow-lg" title={sent.why}>
            <X className="size-4" aria-label="Not sent" />
          </span>
        ) : (
          <>
            {warn.length > 0 && (
              <span className={cn("grid size-7 place-content-center rounded-full bg-amber-400 text-slate-950 shadow-lg", !sending && "group-hover:hidden")} title={warn.join("\n")}>
                <AlertTriangle className="size-3.5" aria-label={warn[0]} />
              </span>
            )}
            {!sending && (
              <button
                type="button"
                aria-label={`Remove ${d.name}`}
                title="Take it off the upload"
                className="hidden size-7 place-content-center rounded-full bg-black/65 text-white/80 ring-1 ring-white/15 backdrop-blur-md group-hover:grid hover:bg-red-500 hover:text-white focus-visible:grid"
                onClick={(e) => {
                  e.stopPropagation();
                  dispatch({ type: "remove", id: d.id });
                }}
              >
                <X className="size-3.5" aria-hidden="true" />
              </button>
            )}
          </>
        )}
      </div>

      {/* Its name, then in numbers what is sent and how far it got. */}
      <div className="pointer-events-none absolute inset-x-5 bottom-4 grid gap-1.5">
        <span className="truncate text-[15px] font-medium drop-shadow">{d.name}</span>
        {warn.length > 0 && rect.w > 300 && <span className="truncate text-xs text-amber-200">{warn[0]}</span>}
        <div className="flex items-baseline justify-between gap-4 font-mono text-[12.5px] text-white/75 tabular-nums">
          <span className="truncate">{d.ready ? measures(d, sq) : "Reading it…"}</span>
          {progress.words && (
            <span className={cn("shrink-0", progress.tone === "sent" ? "text-emerald-300" : progress.tone === "failed" ? "text-red-300" : progress.tone === "sending" ? "text-sky-200" : "text-white/90")}>
              {progress.words}
            </span>
          )}
        </div>
        <span className="relative h-[3px] overflow-hidden rounded-full bg-white/15">
          {progress.share !== undefined && (
            <span
              className={cn(
                "absolute inset-y-0 left-0 rounded-full transition-[width] duration-300",
                progress.tone === "sent" ? "bg-emerald-400" : progress.tone === "sending" ? "bg-sky-300" : progress.tone === "working" ? "bg-emerald-300" : "bg-white/85",
              )}
              style={{ width: `${Math.max(1.5, progress.share * 100)}%` }}
            />
          )}
        </span>
      </div>
    </div>
  );
}
