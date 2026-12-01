// A table's actions (DataActions.tsx): the editor's JSON as PUT _actions takes it, and a run's params.

import type { Schemas } from "../../../shared/api";

export type TableActions = Schemas["TableActions"]["actions"];

/** What the empty editor shows, greyed: one action of each kind. */
export const EXAMPLE = `{
  "view": {"inc": {"views": 1}},
  "publish": {"if": {"status": "draft"}, "set": {"status": "published", "published_at": {"$now": true}}},
  "rename": {
    "params": {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]},
    "set": {"title": {"$param": "title"}}
  }
}`;

const isObject = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

/** The body of PUT _actions for the editor's text (empty: none), or what is wrong with it. */
export function actionsBody(text: string): { actions: TableActions } | { error: string } {
  if (!text.trim()) return { actions: {} };
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return { error: "The actions are JSON: an object of each action by name" };
  }
  if (!isObject(parsed)) return { error: "The actions are an object: each action by name" };
  const bad = Object.entries(parsed).find(([, a]) => !isObject(a));
  if (bad) return { error: `${bad[0]} is an object: its if, params, set and inc` };
  return { actions: parsed as TableActions };
}

/** A run's params for the text (empty: none), or what is wrong with it. */
export function paramsBody(text: string): { params: Record<string, unknown> } | { error: string } {
  if (!text.trim()) return { params: {} };
  try {
    const parsed: unknown = JSON.parse(text);
    if (isObject(parsed)) return { params: parsed };
  } catch {
    // told below
  }
  return { error: 'The params are a JSON object: {"name": value}' };
}
