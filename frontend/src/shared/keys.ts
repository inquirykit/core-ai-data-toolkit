import { key } from "./api";

// Loads that more than one section reads or changes, declared once so none invalidates a copy of its own.
export const QUEUE = key("/queue");
export const DATASETS = key("/admin/datasets");
export const MODEL_SERVERS = key("/admin/model-servers");
export const WORKSPACES = key("/db");
export const REMOTES = key("/remotes");
export const CATALOG = key("/models/catalog");
