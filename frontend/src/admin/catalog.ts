// What the dashboard knows of the model catalog (GET /models/list), as the
// forms that take a model ID use it: the tasks, the IDs listed for each, each
// ID's tasks, and the id of the <datalist> of every ID (AdminApp.tsx draws it)
// the inputs not tied to one task complete from.

import type { Catalog } from "../shared/types";

/** /models/list, as the forms use it. */
export interface CatalogInfo {
  tasks: string[];
  /** The model IDs listed for each task, sorted. */
  idsOf: Record<string, string[]>;
  /** The tasks each listed model ID is registered for: a model can serve several. */
  tasksOf: Record<string, string[]>;
}

export const MODEL_IDS_LIST = "model-ids";

export const NO_CATALOG: CatalogInfo = { tasks: [], idsOf: {}, tasksOf: {} };

export function catalogInfo(catalog: Catalog): CatalogInfo {
  const idsOf: Record<string, string[]> = {};
  const tasksOf: Record<string, string[]> = {};
  for (const [task, ids] of Object.entries(catalog)) {
    idsOf[task] = [...ids].sort();
    for (const id of ids) (tasksOf[id] ??= []).push(task);
  }
  return { tasks: Object.keys(catalog).sort(), idsOf, tasksOf };
}

/** The task a form should show once its model ID is typed: the one chosen, while
 * the ID is listed for it or not listed at all, else the ID's first listed task. */
export function taskForId(catalog: CatalogInfo, id: string, current: string): string {
  const tasks = catalog.tasksOf[id.trim()];
  return !tasks || tasks.includes(current) ? current : tasks[0];
}
