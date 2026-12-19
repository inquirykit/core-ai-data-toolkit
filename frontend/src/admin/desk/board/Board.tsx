// The board: the desk's cards placed freely on React Flow, the lines from a card to what was made from it, the tools
// under it and the zoom. A line drawn from a card to the empty board offers what can be made from it there; drawn to a
// step's card, the card becomes one more of its inputs. Where each card stands is the desk's once the card is let go.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Background,
  BackgroundVariant,
  ReactFlow,
  SelectionMode,
  useReactFlow,
  useViewport,
  type Connection,
  type Edge,
  type NodeChangeset,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import "../../../shared/flow.css";
import { Hand, Image, Minus, MousePointer2, Music, Paperclip, Plus, StickyNote, Type, Video, type LucideIcon } from "lucide-react";
import { DropdownMenu, DropdownMenuContent, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { cn } from "@/lib/utils";
import { useDesk } from "../context";
import { madeFrom, MOST_SOURCES, type At } from "../session";
import { inputOf } from "../steps/inputs";
import { stepOf } from "../steps/steps";
import { CARD_TYPES, type CardNode } from "./CardNodes";
import { useCards } from "./card-data";
import { CARD, TEXT_HEIGHT } from "./layout";
import { StepItems } from "./menus";

/** What the desk asks of the board drawn. */
export interface BoardView {
  /** A point of the window on the board; the middle of what is shown without one. */
  at(client?: At): At;
  /** Brings a card placed at ``at`` into view, when it is not. */
  reveal(at: At): void;
}

/** What the panel covers at the right, with the space beside it. */
const PANEL = 340;
/** What the tools cover at the bottom. */
const BARS = 56;
/** Left free around a card brought into view. */
const MARGIN = 24;

export function Board({ onReady }: { onReady(view: BoardView): void }) {
  const desk = useDesk();
  const { session, selected, sending, select, dispatch, remove } = desk;
  const flow = useReactFlow<CardNode, Edge>();
  const box = useRef<HTMLDivElement>(null);
  const [hand, setHand] = useState(false);
  const cards = useCards(desk);

  useEffect(() => {
    const bounds = () => box.current!.getBoundingClientRect();
    onReady({
      at: (client) => {
        const r = bounds();
        return flow.screenToFlowPosition(client ?? { x: r.left + r.width / 2, y: r.top + r.height / 2 });
      },
      reveal: (at) => {
        const r = bounds();
        const { x, y, zoom } = flow.getViewport();
        // As far as it takes and no further, so what it was made from stays in sight where there is room for both.
        const into = (start: number, size: number, end: number) => Math.max(MARGIN - start, Math.min(0, end - MARGIN - start - size));
        const dx = into(at.x * zoom + x, CARD * zoom, r.width - PANEL);
        const dy = into(at.y * zoom + y, TEXT_HEIGHT * zoom, r.height - BARS);
        if (dx || dy) void flow.setViewport({ x: x + dx, y: y + dy, zoom }, { duration: 250 });
      },
    });
  }, [flow, onReady]);

  // React Flow's own copy of the cards, which moves with the pointer; the desk's changes are laid over it, and what it
  // selects (a click, a box drawn) is the desk's selection.
  const shown = useRef<CardNode[]>([]);
  const [nodes, setNodes] = useState<CardNode[]>([]);
  const show = useCallback((next: CardNode[]) => {
    shown.current = next;
    setNodes(next);
  }, []);
  useEffect(() => {
    const old = new Map(shown.current.map((n) => [n.id, n]));
    show(
      [...cards].map(([id, card]) => {
        const n = old.get(id);
        const position = n?.dragging ? n.position : session.at.get(id)!;
        const chosen = selected.has(id);
        if (n && n.data === card.data && Boolean(n.selected) === chosen && n.position.x === position.x && n.position.y === position.y) return n;
        return { ...n, id, type: card.type, data: card.data, position, selected: chosen } as CardNode;
      }),
    );
  }, [cards, session.at, selected, show]);
  const onNodesChange = useCallback(
    (changes: NodeChangeset<CardNode>) => {
      const next = changes.applyTo(shown.current);
      show(next);
      select(next.filter((n) => n.selected).map((n) => n.id));
    },
    [select, show],
  );
  const moved = useCallback((_: unknown, __: unknown, ns: CardNode[]) => dispatch({ type: "move", at: ns.map((n) => [n.id, n.position]) }), [dispatch]);

  const edges = useMemo<Edge[]>(
    () =>
      [...session.making].flatMap(([id, m]) =>
        m.sources.map((source) => ({
          id: `${source}>${id}`,
          source,
          target: id,
          animated: session.runs.get(id)?.state === "running",
          style: m.stale ? { strokeDasharray: "5 4" } : undefined,
        })),
      ),
    [session.making, session.runs],
  );
  const [edge, setEdge] = useState<string | null>(null);
  const shownEdges = useMemo(() => (edge ? edges.map((e) => (e.id === edge ? { ...e, selected: true } : e)) : edges), [edges, edge]);

  /** A card can be an input of a step's when the step takes its kind, and it is not made from that card itself. */
  const fits = useCallback(
    (c: Connection | Edge) => {
      const m = session.making.get(c.target);
      const step = m && stepOf(m.step.action);
      const input = inputOf(session, c.source);
      if (!m || !step || !input || c.source === c.target || m.sources.length >= MOST_SOURCES || m.sources.includes(c.source)) return false;
      return step.takes.includes(input) && Boolean(step.joins || !m.sources.length) && !madeFrom(session.making, c.target).has(c.source);
    },
    [session],
  );

  // A line let go over the empty board: what can be made there.
  const [offer, setOffer] = useState<{ from: string; client: At; at: At } | null>(null);

  return (
    <div ref={box} className="flow-canvas absolute inset-0">
      <ReactFlow<CardNode, Edge>
        nodes={nodes}
        edges={shownEdges}
        nodeTypes={CARD_TYPES}
        onNodesChange={onNodesChange}
        onNodeDragStop={moved}
        onSelectionDragStop={(_, ns) => moved(null, null, ns)}
        onEdgeClick={(_, e) => setEdge(e.id)}
        onPaneClick={() => setEdge(null)}
        onConnect={(c) => dispatch({ type: "link", from: c.source, to: c.target })}
        onConnectEnd={(e, c) => {
          if (c.toNode || !c.fromNode || c.fromHandle?.type !== "source") return;
          const { clientX: x, clientY: y } = "changedTouches" in e ? e.changedTouches[0] : e;
          setOffer({ from: c.fromNode.id, client: { x, y }, at: flow.screenToFlowPosition({ x, y }) });
        }}
        isValidConnection={fits}
        onBeforeDelete={async () => {
          if (edge) {
            const [from, to] = edge.split(">");
            dispatch({ type: "link", from, to, off: true });
            setEdge(null);
          } else if (selected.size && !sending) remove([...selected]);
          return false;
        }}
        deleteKeyCode={["Backspace", "Delete"]}
        panOnDrag={hand ? true : [1, 2]}
        selectionOnDrag={!hand}
        selectionMode={SelectionMode.Partial}
        panOnScroll
        nodesDraggable={!hand}
        onlyRenderVisibleElements={session.files.length > 80}
        minZoom={0.1}
        maxZoom={2}
        zoomOnDoubleClick={false}
        fitView
        fitViewOptions={{ maxZoom: 1, padding: 0.15 }}
      >
        <Background variant={BackgroundVariant.Dots} gap={18} />
      </ReactFlow>
      <Toolbar hand={hand} onHand={setHand} />
      <Zoom />
      {offer && (
        <DropdownMenu open onOpenChange={(open) => !open && setOffer(null)}>
          <DropdownMenuTrigger asChild>
            <span className="fixed size-0" style={{ left: offer.client.x, top: offer.client.y }} />
          </DropdownMenuTrigger>
          <DropdownMenuContent align="start" aria-label="Make something from it" className="max-w-80">
            <StepItems ids={[offer.from]} at={offer.at} />
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </div>
  );
}

const BAR = "absolute bottom-3 z-10 flex items-center gap-0.5 rounded-lg border bg-card p-1 shadow-sm";

function Tool({ icon: Icon, label, pressed, onClick }: { icon: LucideIcon; label: string; pressed?: boolean; onClick(): void }) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      aria-pressed={pressed}
      className={cn("grid size-8 place-content-center rounded-md text-muted-foreground outline-none hover:bg-muted hover:text-foreground focus-visible:ring-[3px] focus-visible:ring-ring/50", pressed && "bg-muted text-foreground")}
      onClick={onClick}
    >
      <Icon className="size-4" aria-hidden="true" />
    </button>
  );
}

/** Pick or move about; then what can be put on the desk: files of a kind, any files, a text, a note. */
function Toolbar({ hand, onHand }: { hand: boolean; onHand(hand: boolean): void }) {
  const { add, write } = useDesk();
  const picker = useRef<HTMLInputElement>(null);
  const pick = (accept: string) => {
    picker.current!.accept = accept;
    picker.current!.click();
  };
  return (
    <div role="toolbar" aria-label="Tools" className={cn(BAR, "left-1/2 -translate-x-1/2")}>
      <input
        ref={picker}
        type="file"
        multiple
        className="hidden"
        aria-label="Files to put on the desk"
        onChange={(e) => {
          const files = [...(e.target.files ?? [])];
          e.target.value = "";
          if (files.length) void add(files);
        }}
      />
      <Tool icon={MousePointer2} label="Select" pressed={!hand} onClick={() => onHand(false)} />
      <Tool icon={Hand} label="Move about" pressed={hand} onClick={() => onHand(true)} />
      <span className="mx-1 h-5 border-l" />
      <Tool icon={Image} label="Add images" onClick={() => pick("image/*")} />
      <Tool icon={Video} label="Add videos" onClick={() => pick("video/*")} />
      <Tool icon={Music} label="Add recordings" onClick={() => pick("audio/*")} />
      <Tool icon={Paperclip} label="Add any files" onClick={() => pick("")} />
      <span className="mx-1 h-5 border-l" />
      <Tool icon={Type} label="Write a text" onClick={() => write("text")} />
      <Tool icon={StickyNote} label="Write a note" onClick={() => write("note")} />
    </div>
  );
}

function Zoom() {
  const flow = useReactFlow();
  const panel = useDesk().selected.size > 0;
  const { zoom } = useViewport();
  return (
    <div role="group" aria-label="Zoom" className={cn(BAR, "right-3")}>
      <Tool icon={Minus} label="Zoom out" onClick={() => void flow.zoomOut({ duration: 150 })} />
      <button type="button" title="See all of it" className="h-8 w-12 rounded-md text-xs tabular-nums hover:bg-muted" onClick={() => void flow.fitView({ duration: 200, maxZoom: 1, padding: { x: "40px", y: "64px", right: panel ? `${PANEL + 40}px` : "40px" } })}>
        {Math.round(zoom * 100)}%
      </button>
      <Tool icon={Plus} label="Zoom in" onClick={() => void flow.zoomIn({ duration: 150 })} />
    </div>
  );
}
