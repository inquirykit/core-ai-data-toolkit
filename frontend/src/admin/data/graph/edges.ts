// An edge type's columns as its page (DataGraphRows.tsx) shows its edges, and the name of a pair of tables an edge
// type joins. The edges themselves are the API's list's (GET /db/{ws}/_edges/{edge_type}), as a table's rows are.

import { type QueryRow } from "../data";

/** An edge type's columns: from and to (its type is the page's), then its properties A to Z. */
export function edgeColumns(edges: QueryRow[]): string[] {
  const ends = ["from", "to"];
  const props = new Set<string>();
  for (const edge of edges) for (const key of Object.keys(edge)) if (key !== "type" && !ends.includes(key)) props.add(key);
  return [...ends, ...[...props].sort((a, b) => a.localeCompare(b))];
}

/** "people → companies": a pair of tables an edge type joins. */
export const joinLabel = (join: { from: string; to: string }): string => `${join.from} → ${join.to}`;
