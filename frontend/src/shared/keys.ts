import { key } from "./api";

// Loads that more than one section reads or changes, declared once so none invalidates a copy of its own.
export const QUEUE = key("/queue");
export const DATASETS = key("/admin/datasets");
export const MODEL_SERVERS = key("/admin/model-servers");
export const WORKSPACES = key("/db");
export const REMOTES = key("/remotes");
export const CATALOG = key("/models/catalog");
export const MODELS_LIST = key("/models/list");
// What an edit to a model server entry changes: the entries, and the models listed.
export const ENTRY_CHANGES = [MODEL_SERVERS, CATALOG, MODELS_LIST] as const;
