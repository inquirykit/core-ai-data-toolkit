// The API's answers that more than one page or section reads, named for the
// pages; a section's own are in its <name>.ts. Each is the generated type of
// its response model (api/responses/, through openapi.json; `npm run gen:api`
// after changing one), so the pages and the API cannot drift apart. Only
// what has no model of its own is typed by hand here.
import type { Schemas } from "./api";

/** GET /models/list: task -> model IDs. */
export type Catalog = Record<string, string[]>;

export type Limits = Schemas["Limits"];
export type SetupResult = Schemas["SetupResult"];

// ------------------------------------------------------------------ /admin
export type TimelinePoint = Schemas["TimelinePoint"];
export type ModelStats = Schemas["ModelStats"];
export type LoadedModel = Schemas["LoadedModel"];
/** GET /admin/stats */
export type Stats = Schemas["Stats"];
export type StatsWindow = Stats["window"];
export type AdminConfig = Schemas["AdminConfig"];

// ------------------------------------------------------------ model servers
export type ModelServerInfo = Schemas["ModelServerInfo"];
/** PUT /admin/model-servers/models/{id} body. */
export type ModelEntry = Schemas["ModelEntry"];

// ---------------------------------------------------------------- enrichers
/** What POST /enrich answers, and what a capture's record keeps of each lookup (admin/evidence) */
export type EnrichResponse = Schemas["EnrichResponse"];

// ------------------------------------------------------------ tasks, jobs
/** A task of any kind on the one queue (GET /queue): a job, an eval run, a download, a copy... */
export type Task = Schemas["Task"];
export type TaskStatus = Task["status"];
/** A task of the kind job, as the Jobs section shows it */
export type Job = Task;
/** How urgent a job, a schedule's jobs or an eval run is: queued work starts the most urgent first */
export type Priority = Task["priority"];
export type JobType = Schemas["JobType"];
export type Schedule = Schemas["Schedule"];

/** A status in words with the colour of its dot: what the tables of statuses (jobs, runs, tasks…) hold. */
export interface Status {
  label: string;
  color: string;
}
