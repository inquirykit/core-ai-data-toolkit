// The panel's left edge, dragged (or moved with the arrow keys) to make the panel wider or narrower, as far as leaves
// some of the board beside it; a double click puts it back. The width is remembered in this browser.
import { useRef, useState } from "react";
import { readLocal, writeLocal } from "../../../shared/storage";

const STORED = "upload.panel";
/** The panel's width at first. */
export const PANEL_WIDTH = 400;
/** The narrowest it goes: its tabs and a file's three size cards need that much. */
const NARROWEST = 340;
/** The board left showing beside the widest panel, to click and drop on. */
export const BOARD_LEFT = 80;
/** How far an arrow key moves the edge. */
const STEP = 40;

/** The panel's width, as it was last left. */
export function usePanelWidth() {
  const [width, setWidth] = useState(() => Math.max(NARROWEST, Number(readLocal<{ width: number }>(STORED).width) || PANEL_WIDTH));
  /** Set while it is dragged; kept once let go. */
  const set = (w: number, keep: boolean) => {
    setWidth(w);
    if (keep) writeLocal(STORED, { width: w });
  };
  return { width, set };
}

export function PanelEdge({ width, set }: ReturnType<typeof usePanelWidth>) {
  const drag = useRef<{ x: number; from: number; widest: number; to: number } | null>(null);
  // The board is the panel's parent: as wide as it, less what is left of it.
  const widestOf = (edge: Element) => Math.max(NARROWEST, (edge.parentElement?.parentElement?.clientWidth ?? Infinity) - BOARD_LEFT);
  const within = (w: number, widest: number) => Math.round(Math.min(widest, Math.max(NARROWEST, w)));
  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label="The panel's width"
      aria-valuenow={width}
      tabIndex={0}
      title="Drag to make it wider or narrower · double click: as it was"
      className="group absolute inset-y-0 left-0 z-10 w-2 cursor-ew-resize touch-none outline-none"
      onPointerDown={(e) => {
        // Not a text selection across the panel.
        e.preventDefault();
        e.currentTarget.setPointerCapture(e.pointerId);
        drag.current = { x: e.clientX, from: width, widest: widestOf(e.currentTarget), to: width };
      }}
      onPointerMove={(e) => {
        const d = drag.current;
        if (!d) return;
        // The edge is on the left: moved left, the panel is wider.
        d.to = within(d.from + d.x - e.clientX, d.widest);
        set(d.to, false);
      }}
      onPointerUp={() => {
        if (drag.current) set(drag.current.to, true);
        drag.current = null;
      }}
      onDoubleClick={() => set(PANEL_WIDTH, true)}
      onKeyDown={(e) => {
        const by = e.key === "ArrowLeft" ? STEP : e.key === "ArrowRight" ? -STEP : 0;
        if (!by) return;
        e.preventDefault();
        set(within(width + by, widestOf(e.currentTarget)), true);
      }}
    >
      <span className="absolute top-1/2 left-[3px] h-10 w-1 -translate-y-1/2 rounded-full bg-white/15 transition-colors group-hover:bg-sky-300/70 group-focus-visible:bg-sky-300 group-active:bg-sky-300" />
    </div>
  );
}
