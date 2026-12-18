// The graph view's drawing (GraphView.tsx): the sigma.js instance over the
// store's graphology graph, its reducers (what each node and edge is shown
// as, from the latest ``Drawing``) and its events, and the ForceAtlas2 layout
// that places the nodes. Sigma is pinned (package.json): each major version
// has changed its API.
import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import forceAtlas2 from "graphology-layout-forceatlas2";
import FA2Layout from "graphology-layout-forceatlas2/worker";
import Sigma, { DEFAULT_STYLES } from "sigma";
import { extremityArrow } from "sigma/rendering";
import type { EdgeDisplayData, NodeDisplayData } from "sigma/types";
import { CANVAS, labelOf, nodeSize, type GraphNode, type SizeBy, type View } from "./graph";
import type { DrawnGraph, EdgeAttrs, NodeAttrs } from "./graph-store";

/** What the reducers read on each refresh. */
export interface Drawing {
  nodes: Map<string, GraphNode>;
  view: View;
  colorOf(table: string): string;
  labelField: string;
  sizeBy: SizeBy;
  selected: string | null;
  edgeLabels: boolean;
  dark: boolean;
}

/** What the pointer does on the canvas. */
export interface SigmaActions {
  select(key: string | null): void;
  expand(key: string): void;
}

export type GraphSigma = Sigma<NodeAttrs, EdgeAttrs>;

/**
 * Draws ``graph`` in ``container`` for the component's life, as ``drawing`` says: the reducers read the latest
 * one, and the canvas is refreshed when it changes. Clicks select, double-clicks expand, dragging a node moves it.
 */
export function useSigma(container: RefObject<HTMLDivElement | null>, graph: DrawnGraph, drawing: Drawing, actions: SigmaActions): RefObject<GraphSigma | null> {
  const sigmaRef = useRef<GraphSigma | null>(null);
  // Set during React's render, so the next refresh (sigma's own or the effect's below) sees the newest.
  const latest = useRef({ drawing, actions });
  latest.current = { drawing, actions };

  useEffect(() => {
    const el = container.current;
    if (!el) return;
    const sigma = new Sigma<NodeAttrs, EdgeAttrs>(graph, el, {
      primitives: {
        // Dimmed nodes are drawn under the others: a layer of their own, as a zIndex changing on hover made the
        // node under the pointer flicker.
        depthLayers: ["edges", "topEdges", "dimNodes", "nodes", "topNodes"],
        nodes: { label: { font: { family: "'Inter Variable', system-ui, sans-serif", weight: "500", size: 12 } } },
        // Every relationship has a direction: an arrow at its head.
        edges: { extremities: [extremityArrow()], defaultHead: "arrow" },
      },
      settings: {
        allowInvalidContainer: true,
        renderEdgeLabels: false,
        // Sizes in pixels whatever the graph's extent, as nodeSize gives them.
        itemSizesReference: "screen",
        // The frame fits the labels too, so none at the edges is cut off.
        autoRescaleContent: "labels",
        // Below the smallest node (a row with no relationships, nodeSize), so every row can be labelled.
        labelRenderedSizeThreshold: 3,
        enableNodeDrag: true,
        // A right click is the browser's.
        enableCameraMouseRotation: false,
        minCameraRatio: 0.02,
        maxCameraRatio: 10,
      },
      // A hovered node's neighbors and relationships are highlighted (sigma's state, set below). Sigma reruns every
      // item's reducer when the graph's state changes only if a style reads that state: these do, so hovering a
      // node dims the rest.
      styles: {
        nodes: [DEFAULT_STYLES.nodes, { when: (_attrs, state, graphState) => away(state, graphState), then: { labelVisibility: "hidden" } }],
        edges: [DEFAULT_STYLES.edges, { when: (_attrs, state, graphState) => away(state, graphState), then: { labelVisibility: "hidden" } }],
      },
      // A reducer's depth is its label's too (a style's is so by itself), or a label is drawn under the box behind it.
      nodeReducer: (node, _data, attrs, hover, graphState): Partial<NodeDisplayData> => {
        const d = latest.current.drawing;
        const canvas = d.dark ? CANVAS.dark : CANVAS.light;
        const state = d.view.nodes.get(node) ?? "hidden";
        if (state === "hidden") return { visibility: "hidden" };
        const row = d.nodes.get(node);
        const label = row ? labelOf(row, d.labelField) : node;
        const res: Partial<NodeDisplayData> = {
          color: d.colorOf(attrs.table),
          label,
          labelColor: canvas.label,
          backdropColor: canvas.backdrop,
          size: nodeSize(d.view.degree.get(node) ?? 0, d.sizeBy),
          depth: "nodes",
          labelDepth: "nodes",
          cursor: "pointer",
        };
        if (state === "dimmed" || away(hover, graphState)) {
          res.color = canvas.dimNode;
          res.label = null;
          res.depth = res.labelDepth = "dimNodes";
        }
        if (node === d.selected || hover.isHovered) {
          res.highlighted = true;
          res.labelVisibility = "visible";
          res.backdropVisibility = "visible";
          res.depth = res.labelDepth = "topNodes";
          res.color = d.colorOf(attrs.table);
          res.label = label;
        } else if (hover.isHighlighted) {
          res.labelVisibility = "visible";
        }
        return res;
      },
      edgeReducer: (edge, _data, attrs, hover, graphState): Partial<EdgeDisplayData> => {
        const d = latest.current.drawing;
        const canvas = d.dark ? CANVAS.dark : CANVAS.light;
        const state = d.view.edges.get(edge) ?? "hidden";
        if (state === "hidden") return { visibility: "hidden" };
        const [from, to] = graph.extremities(edge);
        // Those of the hovered node, or else of the selected one.
        const touches = graphState.hasHovered ? hover.isHighlighted : d.selected !== null && (from === d.selected || to === d.selected);
        const res: Partial<EdgeDisplayData> = { label: attrs.kind, labelColor: canvas.edgeLabel, color: canvas.edge, labelSize: 10, size: 1, depth: "edges", labelDepth: "edges" };
        if (state === "dimmed" || away(hover, graphState)) {
          res.color = canvas.dimEdge;
          res.label = null;
        }
        if (touches) {
          res.color = d.colorOf(graph.getNodeAttribute(from, "table"));
          res.size = 2;
          res.depth = res.labelDepth = "topEdges";
          if (d.edgeLabels) res.labelVisibility = "visible";
        }
        return res;
      },
    });
    sigmaRef.current = sigma;

    const highlight = (node: string, isHighlighted: boolean) => {
      sigma.setNodesState(graph.neighbors(node), { isHighlighted });
      sigma.setEdgesState(graph.edges(node), { isHighlighted });
    };
    sigma.on("clickNode", ({ node }) => latest.current.actions.select(node));
    sigma.on("doubleClickNode", ({ node, event }) => {
      event.preventSigmaDefault();
      latest.current.actions.expand(node);
    });
    sigma.on("clickStage", () => latest.current.actions.select(null));
    sigma.on("enterNode", ({ node }) => highlight(node, true));
    sigma.on("leaveNode", ({ node }) => highlight(node, false));
    // Dragging a node (sigma's own) moves it; the frame stays put meanwhile, and after, until a new graph or a fit.
    sigma.on("nodeDragStart", () => {
      if (!sigma.getCustomBBox()) sigma.setCustomBBox(sigma.getBBox());
    });

    // A render fits the canvas to the container first; nothing needs indexing again.
    const observer = new ResizeObserver(() => sigma.scheduleRender());
    observer.observe(el);
    return () => {
      observer.disconnect();
      sigma.kill();
      sigmaRef.current = null;
    };
  }, [container, graph]);

  // Whether edge labels are drawn is a setting; everything else is in the reducers.
  const { edgeLabels } = drawing;
  useEffect(() => {
    sigmaRef.current?.setSetting("renderEdgeLabels", edgeLabels);
  }, [edgeLabels]);
  // Whenever what the reducers read has changed.
  const { view, colorOf, labelField, sizeBy, selected, dark } = drawing;
  useEffect(() => {
    sigmaRef.current?.refresh();
  }, [view, colorOf, labelField, sizeBy, selected, edgeLabels, dark]);

  return sigmaRef;
}

/** Whether an item is away from the hovered node: something is hovered, and it is neither that nor highlighted. */
function away(state: { isHovered: boolean; isHighlighted: boolean }, graphState: { hasHovered: boolean }): boolean {
  return graphState.hasHovered && !state.isHovered && !state.isHighlighted;
}

/** How long the layout runs on its own after a load, by the graph's size. */
export const layoutMs = (order: number) => Math.min(6000, 1200 + order * 2);

export interface ForceLayout {
  /** Whether it is running */
  on: boolean;
  /** Run it, for ``forMs`` or until stopped. */
  start(forMs?: number): void;
  stop(): void;
  /** Forget it: the supervisor is tied to one graph, so a graph rebuilt gets a new one. */
  drop(): void;
}

/** ForceAtlas2 over ``graph``, in a worker; killed when the component goes. The functions are the same on every render. */
export function useForceLayout(graph: DrawnGraph): ForceLayout {
  const fa2 = useRef<FA2Layout | null>(null);
  const timer = useRef<number | undefined>(undefined);
  const [on, setOn] = useState(false);

  const stop = useCallback(() => {
    clearTimeout(timer.current);
    fa2.current?.stop();
    setOn(false);
  }, []);
  const start = useCallback(
    (forMs?: number) => {
      if (!graph.order) return;
      clearTimeout(timer.current);
      if (!fa2.current) {
        const settings = forceAtlas2.inferSettings(graph);
        fa2.current = new FA2Layout(graph, { settings: { ...settings, gravity: 1, scalingRatio: 10 } });
      }
      fa2.current.start();
      setOn(true);
      if (forMs) timer.current = window.setTimeout(stop, forMs);
    },
    [graph, stop],
  );
  const drop = useCallback(() => {
    clearTimeout(timer.current);
    fa2.current?.kill();
    fa2.current = null;
    setOn(false);
  }, []);
  useEffect(() => drop, [drop]);

  return { on, start, stop, drop };
}
