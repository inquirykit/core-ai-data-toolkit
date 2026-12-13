// A table's actions (DataActions.tsx): the editor's JSON as PUT _actions takes it.

import type { Schemas } from "../../../shared/api";
import { parseJsonObject } from "../../../shared/json";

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

/** The body of PUT _actions for the editor's text (empty: none), or what is wrong with it. */
export function actionsBody(text: string): { actions: TableActions } | { error: string } {
  const parsed = parseJsonObject(text, { what: "The actions", plural: true, hint: "each action by name", emptyMeans: {} });
  if (!parsed.ok) return { error: parsed.error };
  const bad = Object.entries(parsed.value).find(([, a]) => !a || typeof a !== "object" || Array.isArray(a));
  if (bad) return { error: `${bad[0]} is an object: its set, inc, if, params or create` };
  return { actions: parsed.value as TableActions };
}
