// The upload board, on React Flow: a box per place files could go, inside it its files in groups by kind ("Images · 2"),
// each a card, zoomed and panned. Anything can be dragged into another box: a card, a group (all its files), a whole
// box (all of its files), or several picked with Shift-drag or ⌘-click; a box let go on empty board stays there.
// After the boxes, New bucket opens the dialog that makes one (bucket.tsx): clicked, or with the files dropped on it.
// Light only on events: a dropped file's points land on its card, a moved file's stream from where it was to where
// it is, and the box it went into flashes.
//
// Kept cheap: a node is the same object until something about it changes, so a drag draws again only what moves;
// the layout's changes are eased by CSS, not by drawing every frame.
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type Dispatch, type RefObject, type SetStateAction } from "react";
import { Background, BackgroundVariant, Controls, MiniMap, ReactFlow, useReactFlow, useStore, useStoreApi, type Node, type NodeChange, type NodeProps } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import "./board.css";
import { FolderPlus, GripVertical, Pencil, X } from "lucide-react";
import { cn } from "@/lib/utils";
import { fmtBytes, plural } from "../../../shared/format";
import { rgb } from "../light/gl";
import type { BoardScene, Live, Rect } from "../light/scene";
import { GROUP, grouped, type Dropped, type GroupKey } from "../read/sniff";
import { choices, takenBy, type Place, type Plan, type Route } from "../route/rules";
import { squeezable } from "../shrink/targets";
import { BOX_COLOR, BoxHead, FileCard, Inspector, type Picked } from "./cards";
import { useUpload } from "./context";
import { inDialog } from "./bucket";
import { boxId, CARD_H, CARD_W, cardId, groupId, layout, type Box, type XY } from "./layout";
import { GroupIcon } from "./parts";
import { SqueezeChip } from "./sizes";

type Drag = "none" | "takes" | "refuses";
/** A new place's box says what holds its name already (``taken``). */
type BoxNode = Node<{ place: Place; items: Dropped[]; drag: Drag; over: boolean; flash?: number; taken: "bucket" | "table" | null }, "box">;
/** ``remove`` takes files off the board: a card's, or a group's. */
type GroupNode = Node<{ kind: GroupKey; items: Dropped[]; remove(ids: string[]): void }, "group">;
type CardNode = Node<{ d: Dropped; route?: Route; remove(ids: string[]): void }, "card">;
/** The New bucket button: lit while files are dragged, and while they are over it. */
type MakerNode = Node<{ drag: Drag; over: boolean }, "maker">;
type AnyNode = BoxNode | GroupNode | CardNode | MakerNode;

const NODE_TYPES = { box: BoxView, group: GroupView, card: CardView, maker: MakerView };
/** The New bucket button's node. */
const MAKER = "new";
const CLICKABLE = { pointerEvents: "all" } as const;

/** How much a card shows at the board's zoom: 0 far off, 1 at about its size, 2 close. */
const useDetail = () => useStore((s) => (s.transform[2] < 0.6 ? 0 : s.transform[2] < 1.5 ? 1 : 2));


const same = (a: Record<string, unknown>, b: Record<string, unknown>) => {
  const ka = Object.keys(a);
  return ka.length === Object.keys(b).length && ka.every((k) => a[k] === b[k]);
};

/**
 * The nodes, each the very object it was last time unless something about it changed: React Flow then draws again
 * only the nodes that did, so a drag redraws what moves and not the whole board.
 */
function useSteady(next: AnyNode[]): AnyNode[] {
  const cache = useRef(new Map<string, AnyNode>());
  const out = next.map((n) => {
    const was = cache.current.get(n.id);
    const kept =
      was &&
      was.type === n.type &&
      was.parentId === n.parentId &&
      was.position.x === n.position.x &&
      was.position.y === n.position.y &&
      was.width === n.width &&
      was.height === n.height &&
      was.selected === n.selected &&
      was.zIndex === n.zIndex &&
      same(was.data, n.data);
    return kept ? was : n;
  });
  cache.current = new Map(out.map((n) => [n.id, n]));
  return out;
}

export interface BoardProps {
  live: Live;
  scene: RefObject<BoardScene | null>;
  /** The scene's number for a file. */
  numOf(id: string): number;
}

/**
 * The boxes in the rules' order until the admin first moves a file (``hold``), then in that order, so a box keeps its
 * place while files move between them (the rules put boxes with files first, which would shuffle them on every move);
 * new ones go last.
 */
export function useSteadyOrder(places: Place[], hold: boolean): Place[] {
  const seen = useRef(new Map<string, number>());
  if (!hold) seen.current = new Map(places.map((p, i) => [p.id, i]));
  for (const p of places) if (!seen.current.has(p.id)) seen.current.set(p.id, seen.current.size);
  const rank = (p: Place) => seen.current.get(p.id)!;
  const sorted = [...places].sort((a, b) => rank(a) - rank(b));
  // The same array while the same boxes are shown in the same order, so what is worked out from it is not redone.
  const key = sorted.map((p) => p.id).join("\n");
  const last = useRef<{ key: string; places: Place[] }>({ key: "", places: [] });
  if (last.current.key !== key) last.current = { key, places: sorted };
  return last.current.places;
}

/** The files in each place. */
function useMembers(items: Dropped[], plan: Plan) {
  return useMemo(() => {
    const m = new Map<string, Dropped[]>();
    for (const d of items) {
      const p = plan.routes.get(d.id)?.place;
      if (p) m.set(p, [...(m.get(p) ?? []), d]);
    }
    return m;
  }, [items, plan]);
}

/**
 * The events the light is drawn for, once a change is on the page: a file that went into another box streams from
 * where its card was (``cards``, the scene's space, as the last drawing left it) to where it is now; each box a file
 * came into, dropped or moved, flashes (``setFlash``: the box's place to when).
 */
function useMoves(
  items: Dropped[],
  plan: Plan,
  cards: () => Map<string, Rect>,
  scene: RefObject<BoardScene | null>,
  numOf: (id: string) => number,
  setFlash: Dispatch<SetStateAction<ReadonlyMap<string, number>>>,
) {
  const was = useRef(new Map<string, string>());
  const last = useRef(new Map<string, Rect>());
  useLayoutEffect(() => {
    const arrived = new Set<string>();
    for (const d of items) {
      const p = plan.routes.get(d.id)?.place;
      if (!p) continue;
      const before = was.current.get(d.id);
      if (before !== p) {
        arrived.add(p);
        const from = before ? last.current.get(d.id) : undefined;
        if (from) scene.current?.move(numOf(d.id), rgb(GROUP[d.group].color), from);
      }
      was.current.set(d.id, p);
    }
    last.current = cards();
    if (!arrived.size) return;
    const t = Date.now();
    setFlash((prev) => new Map([...prev, ...[...arrived].map((p) => [p, t] as const)]));
    setTimeout(() => setFlash((prev) => new Map([...prev].filter(([, at]) => at !== t))), 1800);
  });
}

/** The files a drag carries: a card its file, a group its files, a box all of its files. */
function filesOf(ids: string[], members: Map<string, Dropped[]>): string[] {
  const out = new Set<string>();
  for (const id of ids) {
    if (id.startsWith("f:")) out.add(id.slice(2));
    else if (id.startsWith("g:")) {
      const [place, kind] = id.slice(2).split("|");
      for (const d of members.get(place) ?? []) if (d.group === kind) out.add(d.id);
    } else if (id.startsWith("p:")) for (const d of members.get(id.slice(2)) ?? []) out.add(d.id);
  }
  return [...out];
}

const pickedOf = (id: string): Picked => {
  if (id.startsWith("f:")) return { file: id.slice(2) };
  if (id.startsWith("g:")) {
    const [place, kind] = id.slice(2).split("|");
    return { group: { place, kind: kind as GroupKey } };
  }
  return { place: id.slice(2) };
};
const pickedId = (p: Picked) => ("file" in p ? cardId(p.file) : "group" in p ? groupId(p.group.place, p.group.kind) : boxId(p.place));

export function Board({ live, scene, numOf }: BoardProps) {
  const { session, plan, known, places, dispatch, ask, sending } = useUpload();
  const items = session.files;
  const onChoose = (ids: string[], place: string | null) => dispatch({ type: "choose", ids, place });
  const flow = useReactFlow<AnyNode>();
  const store = useStoreApi();
  const aspect = useStore((s) => Math.round((s.width / Math.max(1, s.height - 210)) * 5) / 5 || 1.6);
  const members = useMembers(items, plan);
  const [flash, setFlash] = useState<ReadonlyMap<string, number>>(new Map());
  const groupsOf = useMemo(
    () => new Map(places.map((p) => [p.id, grouped(members.get(p.id) ?? []).map((g) => ({ kind: g.group.key, items: g.items }))])),
    [places, members],
  );
  // Boxes the admin let go on empty board stay where they were put.
  const [put, setPut] = useState<ReadonlyMap<string, XY>>(new Map());
  const at = useMemo(() => layout(places, groupsOf, put, aspect), [places, groupsOf, put, aspect]);
  // Where the nodes being dragged are now, and the nodes a drag carries.
  const [moving, setMoving] = useState<ReadonlyMap<string, XY>>(new Map());
  const [carrying, setCarrying] = useState<string[] | null>(null);
  const [over, setOver] = useState<string | null>(null);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const byId = useMemo(() => new Map(items.map((d) => [d.id, d])), [items]);

  // The scene follows the board's pan and zoom without the board drawing again.
  useEffect(() => {
    const follow = (t: [number, number, number]) => {
      live.view = [t[0], t[1], t[2]];
    };
    follow(store.getState().transform);
    return store.subscribe((s) => follow(s.transform));
  }, [store, live]);

  // Each drop is shown whole, clear of the bars, and again as the boxes grow in the seconds the files are read, unless
  // the board was zoomed or moved by hand. A file moved later does not move the view.
  const count = items.length;
  const moved = useRef(false);
  const shown = useRef(0);
  const fitUntil = useRef(0);
  const boxes = [...at.box.values(), at.maker];
  const bounds = boxes.length
    ? [Math.min(...boxes.map((b) => b.x)), Math.min(...boxes.map((b) => b.y)), Math.max(...boxes.map((b) => b.x + b.w)), Math.max(...boxes.map((b) => b.y + b.h))]
        .map((v) => Math.round(v / 40))
        .join()
    : "";
  useEffect(() => {
    if (!count || !bounds) return;
    if (count !== shown.current) {
      moved.current = false;
      fitUntil.current = performance.now() + 4000;
    }
    shown.current = count;
    if (moved.current || performance.now() > fitUntil.current) return;
    const [x0, y0, x1, y1] = bounds.split(",").map((v) => Number(v) * 40);
    const id = requestAnimationFrame(() => {
      const { width, height } = store.getState();
      const [top, bottom, side] = [110, 100, 40];
      const zoom = Math.min((width - 2 * side) / (x1 - x0), (height - top - bottom) / (y1 - y0), 1.1);
      void flow.setViewport({ x: side + (width - 2 * side - (x1 - x0) * zoom) / 2 - x0 * zoom, y: top + (height - top - bottom - (y1 - y0) * zoom) / 2 - y0 * zoom, zoom }, { duration: 700 });
    });
    return () => cancelAnimationFrame(id);
  }, [count, bounds, flow, store]);

  const takes = (d: Dropped | undefined, place: string) => Boolean(d && choices(d, known).some((p) => p.id === place));
  const carried = useMemo(() => (carrying ? filesOf(carrying, members).map((id) => byId.get(id)) : []), [carrying, members, byId]);
  const dragOf = (p: Place): Drag => (!carrying ? "none" : carried.some((d) => takes(d, p.id)) ? "takes" : "refuses");
  const pos = (id: string, fallback: XY): XY => moving.get(id) ?? fallback;

  // Files taken off the board, each breaking into its light where its card was.
  const cardsRef = useRef(new Map<string, Rect>());
  const byIdRef = useRef(byId);
  byIdRef.current = byId;
  const remove = useCallback(
    (ids: string[]) => {
      for (const id of ids) {
        const d = byIdRef.current.get(id);
        const at = cardsRef.current.get(id);
        if (d && at) scene.current?.scatter(numOf(id), rgb(GROUP[d.group].color), at);
        dispatch({ type: "remove", id });
      }
      setSelected((prev) => new Set([...prev].filter((s) => !ids.some((id) => s === cardId(id)))));
    },
    [dispatch, numOf, scene],
  );

  const fresh: AnyNode[] = [];
  if (items.length) {
    for (const p of places) {
      const b = at.box.get(p.id);
      if (!b) continue;
      const id = boxId(p.id);
      const { x, y } = pos(id, b);
      fresh.push({
        id,
        type: "box",
        position: { x, y },
        width: b.w,
        height: b.h,
        measured: { width: b.w, height: b.h },
        selected: selected.has(id),
        zIndex: carrying?.includes(id) ? 1000 : undefined,
        data: { place: p, items: members.get(p.id) ?? [], drag: dragOf(p), over: over === id, flash: flash.get(p.id), taken: takenBy(known, p) },
      });
    }
    const m = at.maker;
    fresh.push({
      id: MAKER,
      type: "maker",
      position: { x: m.x, y: m.y },
      width: m.w,
      height: m.h,
      measured: { width: m.w, height: m.h },
      selectable: false,
      draggable: false,
      focusable: false,
      // A node that can be neither picked nor dragged lets clicks through to the board: its button takes them.
      style: CLICKABLE,
      data: { drag: carrying ? "takes" : "none", over: over === MAKER },
    });
    for (const p of places) {
      for (const g of groupsOf.get(p.id) ?? []) {
        const id = groupId(p.id, g.kind);
        const b = at.group.get(id);
        if (!b) continue;
        const { x, y } = pos(id, b);
        fresh.push({
          id,
          type: "group",
          parentId: boxId(p.id),
          position: { x, y },
          width: b.w,
          height: b.h,
          measured: { width: b.w, height: b.h },
          selected: selected.has(id),
          zIndex: carrying?.includes(id) ? 1000 : undefined,
          data: { kind: g.kind, items: g.items, remove },
        });
      }
    }
    for (const p of places) {
      for (const g of groupsOf.get(p.id) ?? []) {
        for (const d of g.items) {
          const id = cardId(d.id);
          const c = at.card.get(id);
          if (!c) continue;
          const { x, y } = pos(id, c);
          fresh.push({
            id,
            type: "card",
            parentId: groupId(p.id, g.kind),
            position: { x, y },
            width: CARD_W,
            height: CARD_H,
            measured: { width: CARD_W, height: CARD_H },
            selected: selected.has(id),
            zIndex: carrying?.includes(id) ? 1000 : undefined,
            data: { d, route: plan.routes.get(d.id), remove },
          });
        }
      }
    }
  }
  const nodes = useSteady(fresh);

  // Where each card is on the board, wherever its box and group are (while dragged too): where a file's light lands.
  const cards = new Map<string, Rect>();
  for (const p of places) {
    const b = at.box.get(p.id);
    if (!b) continue;
    const B = pos(boxId(p.id), b);
    for (const g of groupsOf.get(p.id) ?? []) {
      const gb = at.group.get(groupId(p.id, g.kind));
      if (!gb) continue;
      const G = pos(groupId(p.id, g.kind), gb);
      for (const d of g.items) {
        const c = at.card.get(cardId(d.id));
        if (!c) continue;
        const C = pos(cardId(d.id), c);
        cards.set(d.id, { x: B.x + G.x + C.x, y: B.y + G.y + C.y, w: CARD_W, h: CARD_H });
      }
    }
  }
  live.targets = new Map([...cards].map(([id, r]) => [numOf(id), r]));
  useMoves(items, plan, () => cards, scene, numOf, setFlash);
  cardsRef.current = cards;

  /** Where the pointer is on the board. */
  const pointer = (e: MouseEvent | TouchEvent) => {
    const point = "clientX" in e ? e : e.changedTouches[0];
    return flow.screenToFlowPosition({ x: point.clientX, y: point.clientY });
  };
  const inside = (f: XY, b: Box) => f.x >= b.x && f.x <= b.x + b.w && f.y >= b.y && f.y <= b.y + b.h;
  /** The box under the pointer, but not one being dragged. */
  const boxUnder = (e: MouseEvent | TouchEvent, dragged: string[]) => {
    const f = pointer(e);
    return places.find((p) => {
      const b = at.box.get(p.id);
      return b && !dragged.includes(boxId(p.id)) && inside(f, b);
    });
  };
  const onMaker = (e: MouseEvent | TouchEvent) => inside(pointer(e), at.maker);

  const onNodesChange = (changes: NodeChange<AnyNode>[]) => {
    let picks: Set<string> | null = null;
    let moves: Map<string, XY> | null = null;
    for (const c of changes) {
      if (c.type === "select") {
        picks ??= new Set(selected);
        if (c.selected) picks.add(c.id);
        else picks.delete(c.id);
      } else if (c.type === "position" && c.position && c.dragging) {
        moves ??= new Map(moving);
        moves.set(c.id, c.position);
      }
    }
    if (picks) setSelected(picks);
    if (moves) setMoving(moves);
  };

  // Escape lets go of what is picked first (the panel closes); only then does it close the board (Stage.tsx).
  useEffect(() => {
    if (!selected.size) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || document.activeElement instanceof HTMLSelectElement || inDialog(e)) return;
      e.stopImmediatePropagation();
      setSelected(new Set());
    };
    addEventListener("keydown", onKey, true);
    return () => removeEventListener("keydown", onKey, true);
  }, [selected]);

  const one = selected.size === 1 ? [...selected][0] : null;
  return (
    <>
      <ReactFlow<AnyNode>
        className={cn("upload-board", carrying && "is-dragging")}
        nodes={nodes}
        nodeTypes={NODE_TYPES}
        colorMode="dark"
        minZoom={0.1}
        maxZoom={3}
        nodesConnectable={false}
        nodesDraggable={!sending}
        selectNodesOnDrag={false}
        deleteKeyCode={null}
        zoomOnDoubleClick={false}
        onlyRenderVisibleElements
        fitViewOptions={{ padding: { top: "110px", bottom: "100px", left: "40px", right: "40px" }, duration: 500 }}
        onNodesChange={onNodesChange}
        onMoveStart={(e) => {
          if (e) moved.current = true;
        }}
        onNodeDragStart={(_, __, dragged) => setCarrying(dragged.map((n) => n.id))}
        onNodeDrag={(e, _, dragged) => {
          const p = boxUnder(e, dragged.map((n) => n.id));
          const id = onMaker(e) ? MAKER : p && carried.some((d) => takes(d, p.id)) ? boxId(p.id) : null;
          if (id !== over) setOver(id);
        }}
        onNodeDragStop={(e, _, dragged) => {
          const ids = dragged.map((n) => n.id);
          const target = boxUnder(e, ids);
          // Let go on New bucket: the dialog names one for them, and they go in it once it is made.
          if (onMaker(e)) {
            const files = filesOf(ids, members);
            if (files.length) ask({ ids: files });
          } else if (target) {
            const files = filesOf(ids, members).filter((f) => plan.routes.get(f)?.place !== target.id && takes(byId.get(f), target.id));
            if (files.length) onChoose(files, target.id);
          } else {
            // A box let go on empty board stays there; a card or a group goes back into its box.
            const boxes = dragged.filter((n) => n.type === "box");
            if (boxes.length) setPut((prev) => new Map([...prev, ...boxes.map((n) => [n.id.slice(2), { x: n.position.x, y: n.position.y }] as const)]));
          }
          setMoving(new Map());
          setCarrying(null);
          setOver(null);
        }}
      >
        <Background variant={BackgroundVariant.Dots} gap={26} size={1.4} color="rgba(130, 150, 215, 0.22)" />
        {items.length > 0 && (
          <>
            <Controls showInteractive={false} position="bottom-left" style={{ left: 64 }} />
            <MiniMap
              position="bottom-right"
              pannable
              zoomable
              nodeBorderRadius={10}
              nodeColor={(n) =>
                n.type === "box" ? `${BOX_COLOR[(n as BoxNode).data.place.kind]}44` : n.type === "maker" ? `${BOX_COLOR["new-bucket"]}44` : n.type === "group" ? "#ffffff10" : "#cbd5e1"
              }
            />
          </>
        )}
      </ReactFlow>
      {one && !carrying && (
        <Inspector picked={pickedOf(one)} onPick={(p) => setSelected(new Set(p ? [pickedId(p)] : []))} />
      )}
    </>
  );
}

// --- The nodes --------------------------------------------------------------------------------------------------------

function BoxView({ data, selected }: NodeProps<BoxNode>) {
  const { place, items, drag, over, flash, taken } = data;
  const { ask, sending } = useUpload();
  const detail = useDetail();
  const color = BOX_COLOR[place.kind];
  const fresh = place.kind === "new-bucket";
  const ring = over ? `0 0 0 3px ${color}, 0 0 60px -8px ${color}` : selected ? "0 0 0 2px rgba(255,255,255,0.7)" : drag === "takes" ? `inset 0 0 0 2px ${color}aa` : `inset 0 0 0 1px ${color}44`;
  return (
    <div
      className={cn(
        "relative size-full cursor-grab rounded-[26px] p-4 text-white transition-[box-shadow,opacity] duration-200 active:cursor-grabbing",
        fresh && "border-2 border-dashed",
        drag === "refuses" && "opacity-35",
      )}
      style={{
        background: `linear-gradient(180deg, ${color}24, ${color}0a 110px, rgba(8,12,26,0.6))`,
        borderColor: fresh ? `${color}66` : undefined,
        boxShadow: ring,
      }}
    >
      <BoxHead
        place={place}
        items={items}
        big={detail === 0}
        says={
          taken === "bucket" ? (
            <span className="text-amber-300">There is a bucket called this now: the files go in it</span>
          ) : taken === "table" ? (
            <span className="text-red-300">A table is called this: rename it</span>
          ) : undefined
        }
        action={
          fresh && detail > 0 && !sending ? (
            <button
              type="button"
              aria-label={`Name ${place.workspace} / ${place.name}`}
              title="Give it a name and a workspace, and make it now"
              className="nodrag nopan shrink-0 rounded-md p-1 text-purple-200/80 hover:bg-white/10 hover:text-white"
              onPointerDown={(e) => e.stopPropagation()}
              onClick={(e) => {
                e.stopPropagation();
                ask({ ids: items.map((d) => d.id), from: place });
              }}
            >
              <Pencil className="size-3" aria-hidden="true" />
            </button>
          ) : undefined
        }
      />
      {flash && <span key={flash} className="upload-flash pointer-events-none absolute inset-0 rounded-[26px]" style={{ ["--flash" as string]: color }} />}
      {!items.length && (
        <div className="absolute inset-x-4 top-[84px] bottom-4 grid place-content-center rounded-2xl border border-dashed border-white/12 text-center text-sm text-white/40">
          {drag === "takes" ? "Drop it here" : "Drag files here"}
        </div>
      )}
    </div>
  );
}

/** New bucket, after the boxes: a click opens the dialog that makes one; files let go on it go in the one it makes. */
function MakerView({ data }: NodeProps<MakerNode>) {
  const { ask, sending } = useUpload();
  const detail = useDetail();
  const color = BOX_COLOR["new-bucket"];
  return (
    <button
      type="button"
      disabled={sending}
      className="nodrag nopan flex size-full items-center gap-2.5 rounded-2xl border-2 border-dashed px-3 text-left text-white transition-[box-shadow,background-color] duration-200 hover:bg-white/5 disabled:opacity-40"
      style={{
        borderColor: `${color}66`,
        backgroundColor: data.over ? `${color}30` : `${color}10`,
        boxShadow: data.over ? `0 0 0 3px ${color}, 0 0 60px -8px ${color}` : data.drag === "takes" ? `inset 0 0 0 2px ${color}aa` : undefined,
      }}
      onClick={() => ask({ ids: [] })}
    >
      <FolderPlus className={detail === 0 ? "size-7 shrink-0" : "size-5 shrink-0"} style={{ color }} aria-hidden="true" />
      <span className="grid min-w-0 leading-tight">
        <span className={cn("font-medium", detail === 0 ? "text-xl" : "text-sm")}>New bucket…</span>
        {detail > 0 && <span className="truncate text-[11px] text-white/50">{data.drag === "takes" ? "Let go to name one for them" : "Name one, in a workspace"}</span>}
      </span>
    </button>
  );
}

function GroupView({ data, selected }: NodeProps<GroupNode>) {
  const g = GROUP[data.kind];
  const detail = useDetail();
  const bytes = data.items.reduce((s, d) => s + d.size, 0);
  const { sending } = useUpload();
  // Images, videos and recordings say how much smaller they are made, in place of their bytes.
  const squeezes = data.items.some((d) => squeezable(d));
  return (
    <div className="group size-full cursor-grab rounded-2xl active:cursor-grabbing" style={{ background: `${g.color}0f`, boxShadow: selected ? "0 0 0 2px rgba(255,255,255,0.7)" : `inset 0 0 0 1px ${g.color}33` }}>
      <div className={cn("flex h-[28px] items-center gap-1.5 px-2.5 text-white", detail === 0 ? "text-lg" : "text-xs")}>
        <GripVertical className="size-3.5 shrink-0 text-white/35" aria-hidden="true" />
        <GroupIcon group={data.kind} color={g.color} className={detail === 0 ? "size-5" : "size-3.5"} />
        <span className="truncate font-medium">{g.label}</span>
        <span className="shrink-0 whitespace-nowrap text-white/50 tabular-nums">
          · {detail === 0 ? data.items.length : plural(data.items.length, "file")}
          {detail > 0 && !squeezes && <> · {fmtBytes(bytes)}</>}
        </span>
        <span className="ml-auto flex shrink-0 items-center gap-1">
          {squeezes && <SqueezeChip items={data.items} big={detail === 0} />}
          {!sending && <RemoveButton label={data.items.length === 1 ? "Remove this file" : `Remove these ${data.items.length} files`} onRemove={() => data.remove(data.items.map((d) => d.id))} />}
        </span>
      </div>
    </div>
  );
}

function CardView({ data, selected }: NodeProps<CardNode>) {
  const detail = useDetail();
  const { sending } = useUpload();
  return (
    <FileCard
      d={data.d}
      route={data.route}
      detail={detail}
      selected={selected}
      className="cursor-grab active:cursor-grabbing"
      remove={sending ? undefined : <RemoveButton label={`Remove ${data.d.name}`} onRemove={() => data.remove([data.d.id])} className="absolute top-1 right-1 z-10" />}
    />
  );
}

/** An × shown while the pointer is over its node, that takes files off the board; it neither drags nor picks. */
function RemoveButton({ label, onRemove, className }: { label: string; onRemove(): void; className?: string }) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      className={cn("nodrag nopan hidden size-5 shrink-0 place-content-center rounded-full bg-black/60 text-white/70 ring-1 ring-white/15 group-hover:grid hover:bg-red-500/85 hover:text-white focus-visible:grid", className)}
      onPointerDown={(e) => e.stopPropagation()}
      onClick={(e) => {
        e.stopPropagation();
        onRemove();
      }}
    >
      <X className="size-3" aria-hidden="true" />
    </button>
  );
}
