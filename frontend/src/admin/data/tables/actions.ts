// A table's actions (DataActions.tsx): the editor's JSON as PUT _actions takes it.

import type { Schemas } from "../../../shared/api";

export type TableActions = Schemas["TableActions"]["actions"];
/** The parameters a run of each action takes, those its $params imply among them. */
export type ActionParams = Schemas["TableActions"]["params"];

/** What the empty editor shows, greyed: one action of each kind. */
export const EXAMPLE = `{
  "view": {"inc": {"views": 1}},
  "publish": {"if": {"status": "draft"}, "set": {"status": "published", "published_at": {"$now": true}}},
  "rename": {"set": {"title": {"$param": "title"}}},
  "submit": {"create": true, "set": {"text": {"$param": "text"}, "status": "new", "created_at": {"$now": true}}}
}`;

/** The actions that change a row (not those that make one), by name. */
export const rowActions = (actions: TableActions): string[] => Object.keys(actions).filter((name) => !actions[name]?.create);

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
  if (bad) return { error: `${bad[0]} is an object: its set, inc, if, params or create` };
  return { actions: parsed as TableActions };
}
