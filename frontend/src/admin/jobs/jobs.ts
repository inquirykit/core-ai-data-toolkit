// What the Jobs section (JobsSection.tsx, Jobs*.tsx) needs that is not drawing: where
// the model a job trained opens and the entry that serves it under a name, its result's facts, the environments to set up,
// how long a job took, the retry and schedule forms to and from a schedule, the
// outcome of a webhook test and a delivery's tries in words, and an endpoint's events. What every section that
// lists tasks shares (statuses, polling, progress, cadence, priorities) is in
// shared/tasks.ts. A job's params are edited by a form made from its params schema
// (JobFields, shared/schema-form.tsx).

import { AUTOGLUON_PREFIX, modelHref, TRAINED_PREFIX } from "../../shared/model-browser/catalog";
import { cadenceBody, cadenceForm, type CadenceForm } from "../../shared/tasks";
import type { Job, JobType, ModelEntry, ModelServerInfo, Priority, Schedule } from "../../shared/types";
import type { Schemas } from "../../shared/api";
import { key } from "../../shared/api";

// --------------------------------------------------------------- API types
// The section's names for the API's answers; shared/types.ts keeps those more than one section reads.
/** The body of POST /jobs */
export type SubmitJobBody = Schemas["SubmitJob"];
/** The body of POST /jobs/schedules and PUT /jobs/schedules/{id}: one of ``cron`` and ``interval_s`` */
export type ScheduleBody = Schemas["ScheduleSpec"];
export type Webhooks = Schemas["Webhooks"];
/** One event's delivery to one URL, retried with backoff */
export type WebhookDelivery = Schemas["WebhookDelivery"];
export type WebhookTest = Schemas["WebhookTestResult"];
/** A URL saved in /admin, told of the events it names; the body of PUT /queue/webhooks/endpoints/{name} is ``EndpointBody`` */
export type WebhookEndpoint = Schemas["WebhookEndpoint"];
export type EndpointBody = Schemas["Endpoint"];

// ------------------------------------------------------------------- jobs
/** The latest jobs the Jobs section lists. */
export const JOBS_LIMIT = 50;

/** Every load of the jobs (GET /jobs, each page and filter): what a job submitted, cancelled or deleted changes. */
export const JOBS = key("/jobs");
/** Every load of the queue (GET /queue), where the menu counts the jobs queued or running: what a job started changes too. */
/** The schedules (GET /jobs/schedules), with each one's next and last run. */
export const SCHEDULES = key("/jobs/schedules");

/**
 * Where the model a job trained opens: an AutoGluon predictor on its page, any other (a fine-tuned classifier) in the
 * Models section, where it can be tried. Null for a job that trained none, or has not succeeded.
 */
export function trainedModelHref(job: Pick<Job, "id" | "status" | "result">): string | null {
  const r = job.result as { model_id?: unknown; task?: unknown } | null;
  if (job.status !== "succeeded" || !r || typeof r.model_id !== "string" || typeof r.task !== "string") return null;
  return r.model_id.startsWith(AUTOGLUON_PREFIX) ? `#/autogluon/${job.id}` : modelHref(r.model_id, r.task);
}

/**
 * The model a job fine-tuned (trained:<job id>) and its task, which a model server entry can serve under a name of the
 * operator's. Null for a job that trained none, or has not succeeded.
 */
export function servable(job: Pick<Job, "status" | "result">): { model_id: string; task: string } | null {
  const r = job.result as { model_id?: unknown; task?: unknown } | null;
  if (job.status !== "succeeded" || !r || typeof r.model_id !== "string" || typeof r.task !== "string") return null;
  return r.model_id.startsWith(TRAINED_PREFIX) ? { model_id: r.model_id, task: r.task } : null;
}

/**
 * The entry that serves ``trained`` under a name: the entry of that name pointed at it (its description, tags and defaults kept),
 * or a new one. So the next model trained can take over the name clients, workflows and grants already hold. Throws
 * when the name's entry is for another task.
 */
export function servingEntry(trained: { model_id: string; task: string }, existing?: ModelServerInfo, name?: string): ModelEntry {
  // An entry named as a trained model (its own ID, or another's) would hide that model, and serve nothing.
  if (name !== undefined && name.startsWith(TRAINED_PREFIX)) throw new Error(`${name} is a trained model's ID: pick a name of your own`);
  if (existing && existing.task !== trained.task) throw new Error(`${existing.model_id} is for ${existing.task}, not ${trained.task}: pick another name`);
  return {
    task: trained.task,
    // Another name for the trained model, so the name and the model's own ID share one load.
    same: trained.model_id,
    ...(existing?.description ? { description: existing.description } : {}),
    ...(existing?.tags?.length ? { tags: existing.tags } : {}),
    ...(existing?.defaults && Object.keys(existing.defaults).length ? { defaults: existing.defaults } : {}),
  };
}

/** A result's plain fields (text, numbers, yes or no) as label and value; lists and objects are in its JSON. */
export function resultFacts(result: unknown): [string, string][] {
  if (!result || typeof result !== "object" || Array.isArray(result)) return [];
  return Object.entries(result)
    .filter(([, v]) => v === null || ["string", "number", "boolean"].includes(typeof v))
    .map(([k, v]) => [k, v === null ? "–" : typeof v === "number" && !Number.isInteger(v) ? String(Number(v.toPrecision(4))) : String(v)]);
}

/** The environments jobs need that are not set up, or were set up from an older requirements file: each once. */
export function envsToSetUp(types: Pick<JobType, "env" | "env_ready" | "env_current">[]): { env: string; update: boolean }[] {
  const seen = new Map<string, boolean>();
  for (const t of types) {
    if (t.env !== "default" && (!t.env_ready || !t.env_current) && !seen.has(t.env)) seen.set(t.env, t.env_ready);
  }
  return [...seen].map(([env, update]) => ({ env, update }));
}

/** Newest first, by when they were submitted; equal times by id, so the order is stable. */
export function sortJobs(jobs: Job[]): Job[] {
  return [...jobs].sort((a, b) => b.created - a.created || a.id.localeCompare(b.id));
}

/** How long a job took, or has taken so far when it runs; null before it starts. */
export function jobDuration(job: Pick<Job, "status" | "started" | "finished">, now = Date.now() / 1000): number | null {
  if (job.started == null) return null;
  if (job.finished != null) return Math.max(0, job.finished - job.started);
  if (job.status === "running") return Math.max(0, now - job.started);
  return null;
}

/** The name of the schedule that started a job, when one did and it still exists; its id otherwise. */
export function scheduleName(job: Pick<Job, "schedule_id">, schedules: Pick<Schedule, "id" | "name">[]): string | null {
  if (!job.schedule_id) return null;
  return schedules.find((s) => s.id === job.schedule_id)?.name ?? job.schedule_id;
}

/** Schedules by name, so the table does not reorder as they run. */
export function sortSchedules(schedules: Schedule[]): Schedule[] {
  return [...schedules].sort((a, b) => a.name.localeCompare(b.name) || a.id.localeCompare(b.id));
}


// ---------------------------------------------------------------- retries

/** A job's retries and timeout as the dialogs edit them: text, so each is a plain input. */
export interface RetryForm {
  retries: string;
  retry_delay_s: string;
  /** Minutes; empty for no limit */
  timeout_min: string;
}

export const EMPTY_RETRY_FORM: RetryForm = { retries: "0", retry_delay_s: "30", timeout_min: "" };

/** The form prefilled from a schedule's (or a job's) settings. */
export function retryFormOf(s: Pick<Schedule, "retries" | "retry_delay_s" | "timeout_s">): RetryForm {
  return {
    retries: String(s.retries),
    retry_delay_s: String(s.retry_delay_s),
    timeout_min: s.timeout_s == null ? "" : String(Math.round((s.timeout_s / 60) * 100) / 100),
  };
}

/** What keeps the retry fields from being sent: numbers that are not; the server says what is out of range. */
export function validateRetryForm(form: RetryForm): string[] {
  const errors: string[] = [];
  const retries = Number(form.retries.trim());
  if (!form.retries.trim() || !Number.isInteger(retries) || retries < 0) errors.push("Retries takes a whole number");
  const delay = Number(form.retry_delay_s.trim());
  if (!form.retry_delay_s.trim() || !Number.isFinite(delay)) errors.push("The first retry waits a number of seconds");
  const timeout = Number(form.timeout_min.trim());
  if (form.timeout_min.trim() && !(timeout * 60 >= 1 && Number.isFinite(timeout))) errors.push("The timeout is a number of minutes, or empty for none");
  return errors;
}

/** The retry fields of POST /jobs and of a schedule's body: check them with ``validateRetryForm`` first. */
export function retryBody(form: RetryForm): Pick<ScheduleBody, "retries" | "retry_delay_s" | "timeout_s"> {
  return {
    retries: Number(form.retries.trim()),
    retry_delay_s: Number(form.retry_delay_s.trim()),
    timeout_s: form.timeout_min.trim() ? Math.round(Number(form.timeout_min.trim()) * 60) : null,
  };
}

/** A job's retries in a few words, for its row: "retry 1 of 3", or "3 retries" before any; null without any. */
export function fmtRetries(job: Pick<Job, "retries" | "retried">): string | null {
  if (!job.retries) return null;
  return job.retried ? `retry ${job.retried} of ${job.retries}` : `${job.retries} ${job.retries === 1 ? "retry" : "retries"}`;
}

/** The schedule dialog's state: every field but the params as text, so each control is a plain input. */
export interface ScheduleForm extends RetryForm {
  name: string;
  job: string;
  /** The job's params, as its form (made from the job's params schema) edits them */
  params: Record<string, unknown>;
  cadence: CadenceForm;
  webhook_url: string;
  priority: Priority;
  enabled: boolean;
  /** How many of its finished jobs it keeps; empty keeps every one */
  keep_last: string;
}

export const EMPTY_SCHEDULE_FORM: ScheduleForm = {
  name: "",
  job: "",
  params: {},
  cadence: { ...cadenceForm(null), kind: "cron" },
  webhook_url: "",
  priority: "normal",
  enabled: true,
  keep_last: "100",
  ...EMPTY_RETRY_FORM,
};

/** The form prefilled from a schedule, to edit it. */
export function formFromSchedule(s: Schedule): ScheduleForm {
  return {
    name: s.name,
    job: s.job,
    params: s.params ?? {},
    cadence: cadenceForm(s),
    webhook_url: s.webhook_url ?? "",
    priority: s.priority,
    enabled: s.enabled,
    keep_last: s.keep_last == null ? "" : String(s.keep_last),
    ...retryFormOf(s),
  };
}

/** Everything wrong with the form but the params (their own form checks them), in the order of its fields; empty when it can be submitted. */
export function validateScheduleForm(form: ScheduleForm): string[] {
  const errors: string[] = [];
  if (!form.name.trim()) errors.push("The schedule needs a name");
  if (!form.job) errors.push("Pick a job");
  // A cron expression the server takes or refuses, saying why.
  const cadence = cadenceBody(form.cadence);
  if (typeof cadence === "string") errors.push(cadence);
  if (form.webhook_url.trim() && !/^https?:\/\//.test(form.webhook_url.trim())) errors.push("The webhook URL starts with https:// or http://");
  if (form.keep_last.trim() && !/^[1-9]\d*$/.test(form.keep_last.trim())) errors.push("Keep takes a whole number of jobs, at least 1, or nothing");
  errors.push(...validateRetryForm(form));
  return errors;
}

/** The body of POST or PUT /jobs/schedules: check it with ``validateScheduleForm`` first. */
export function scheduleBody(form: ScheduleForm): ScheduleBody {
  const cadence = cadenceBody(form.cadence) as { cron?: string; interval_s?: number };
  return {
    name: form.name.trim(),
    job: form.job,
    params: form.params,
    cron: cadence.cron ?? null,
    interval_s: cadence.interval_s ?? null,
    enabled: form.enabled,
    webhook_url: form.webhook_url.trim() || null,
    priority: form.priority,
    keep_last: form.keep_last.trim() ? Number(form.keep_last.trim()) : null,
    ...retryBody(form),
  };
}

/** The body that keeps a schedule as it is but for ``enabled``: what the Switch sends. */
export function toggledBody(s: Schedule, enabled: boolean): ScheduleBody {
  const { name, job, params, cron, interval_s, webhook_url, priority, keep_last, retries, retry_delay_s, timeout_s } = s;
  return { name, job, params, cron, interval_s, enabled, webhook_url, priority, keep_last, retries, retry_delay_s, timeout_s };
}

// --------------------------------------------------------------- webhooks
/** The outcome of POST /queue/webhooks/test as a notice. */
export function fmtWebhookTest(result: WebhookTest): { text: string; kind: "ok" | "error" } {
  if (result.ok) return { text: result.status ? `Delivered: the URL answered HTTP ${result.status}.` : "Delivered.", kind: "ok" };
  const status = result.status ? `HTTP ${result.status}` : "";
  const error = result.error ?? "";
  const why = [status, error].filter(Boolean).join(": ");
  return { text: why ? `Not delivered (${why}).` : "Not delivered.", kind: "error" };
}

/**
 * A delivery's tries so far, and when the next goes while one waits: "2 tries · next in 4 min". ``retried``
 * counts the retries queued, so a queued delivery has had that many tries and a finished one one more.
 */
export function fmtDeliveryTries(d: Pick<WebhookDelivery, "status" | "retried" | "not_before">, now = Date.now() / 1000): string {
  if (d.status === "running") return "sending";
  const tries = d.retried + (d.status === "succeeded" || d.status === "failed" ? 1 : 0);
  const counted = `${tries} ${tries === 1 ? "try" : "tries"}`;
  if (d.status !== "queued") return counted;
  if (!tries) return "waiting";
  return d.not_before && d.not_before > now ? `${counted} · next ${fmtUntil(d.not_before, now)}` : `${counted} · next now`;
}

/** A future Unix time as "in 5 min" or "in 2.0 h"; "now" once it has passed. */
export function fmtUntil(ts: number, now = Date.now() / 1000): string {
  const s = ts - now;
  if (s < 30) return "now";
  if (s < 3600) return `in ${Math.round(s / 60)} min`;
  if (s < 86400) return `in ${(s / 3600).toFixed(1)} h`;
  return `in ${(s / 86400).toFixed(1)} d`;
}

// ------------------------------------------------------------ endpoints
/** Where events go (GET /queue/webhooks), with its endpoints and deliveries: what saving or deleting one changes. */
export const WEBHOOKS = key("/queue/webhooks");

/** The events an endpoint hears, in words: "every event" when it names none. */
export function fmtEndpointEvents(events: string[]): string {
  return events.length ? events.join(", ") : "every event";
}
