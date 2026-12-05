// What the Evals section (and the request detail on Activity & logs) needs
// that is not drawing: where the hash points, the keys its loads are cached
// under, previews of inputs and outputs, how a score reads, and the JSON the
// forms take. Tested in evals.test.ts.

import { parseHash } from "../../shared/browser";
import { parseJsonObject } from "../../shared/json";
import { taskStatus } from "../../shared/tasks";
import type { Schemas } from "../../shared/api";
import type { operations } from "../../shared/api-schema";
import { key } from "../../shared/api";

// --------------------------------------------------------------- API types
// The section's names for the API's answers; shared/types.ts keeps those more than one section reads.
/** POST /admin/datasets/{id}/training-file?task=: what a model learns from a dataset's examples. */
export type TrainingTask = NonNullable<NonNullable<operations["write_training_file_admin_datasets__dataset_id__training_file_post"]["parameters"]["query"]>["task"]>;
export type Dataset = Schemas["Dataset"];
export type Example = Schemas["DatasetExample"];
export type Run = Schemas["Run"];
export type Threshold = Schemas["Threshold"];
export type RunItem = Schemas["RunItem"];
export type MetricSummary = Schemas["MetricSummary"];
export type RunSummary = Schemas["RunSummary"];
export type Comparison = Schemas["Comparison"];
export type MetricsInfo = Schemas["MetricsInfo"];

// ------------------------------------------------------------------ hashes
export interface EvalsLocation {
  dataset: string | null;
  run: string | null;
  /** Two runs shown side by side */
  compare: [string, string] | null;
}

/** #/evals, #/evals/<dataset>, #/evals/<dataset>/runs/<run> or #/evals/<dataset>/compare/<a>/<b>. */
export function evalsFromHash(hash: string): EvalsLocation {
  const { parts } = parseHash(hash);
  if (parts[0] !== "evals" || !parts[1]) return { dataset: null, run: null, compare: null };
  const dataset = parts[1];
  if (parts[2] === "runs" && parts[3]) return { dataset, run: parts[3], compare: null };
  if (parts[2] === "compare" && parts[3] && parts[4]) return { dataset, run: null, compare: [parts[3], parts[4]] };
  return { dataset, run: null, compare: null };
}

export function evalsHref(dataset?: string | null, run?: string | null): string {
  if (!dataset) return "#/evals";
  const base = `#/evals/${encodeURIComponent(dataset)}`;
  return run ? `${base}/runs/${encodeURIComponent(run)}` : base;
}

export const compareHref = (dataset: string, a: string, b: string): string =>
  `#/evals/${encodeURIComponent(dataset)}/compare/${encodeURIComponent(a)}/${encodeURIComponent(b)}`;

// ------------------------------------------------------------------- loads
// The keys the section's loads are cached under, each a prefix of every load of its kind: what a write invalidates.

/** The datasets, with their counts and label choices (GET /admin/datasets). */
/** A dataset's own load, with its runs; then the dataset's ID. */
export const DATASET = ["evals", "dataset"] as const;
/** A page of a dataset's examples. */
export const EXAMPLES = key("/admin/datasets/{dataset_id}/examples");
/** A dataset's queue of examples to label. */
export const TO_LABEL = key("/admin/datasets/{dataset_id}/to-label");
/** A run's loads: then the run's ID (its summary; "items" and a page's cursor for its items), or "siblings" and the
 * dataset's ID for the dataset's other runs. */
export const RUN = ["evals", "run"] as const;

// ---------------------------------------------------------------- previews
const VECTOR_KEYS = new Set(["embedding", "embeddings", "vector"]);

/** The strings in a value, joined: what a reader would search for. */
export function textOf(value: unknown, limit = 400): string {
  const parts: string[] = [];
  let size = 0;
  const walk = (v: unknown) => {
    if (size >= limit) return;
    if (typeof v === "string") {
      parts.push(v);
      size += v.length + 1;
    } else if (Array.isArray(v)) v.forEach(walk);
    else if (v && typeof v === "object") {
      if ("$media" in (v as object)) return;
      for (const [k, item] of Object.entries(v as Record<string, unknown>)) if (!VECTOR_KEYS.has(k)) walk(item);
    }
  };
  walk(value);
  return parts.join(" ").slice(0, limit);
}

/** The part of an input a reader calls "the prompt": the last message, or the text field, else all its words. */
export function inputPreview(input: unknown, limit = 400): string {
  if (input && typeof input === "object" && !Array.isArray(input)) {
    const o = input as Record<string, unknown>;
    const messages = o.messages;
    if (Array.isArray(messages) && messages.length) {
      const last = messages[messages.length - 1] as Record<string, unknown> | undefined;
      if (last && typeof last.content === "string") return last.content.slice(0, limit);
      if (last) return textOf(last.content, limit);
    }
    for (const key of ["text", "query", "question", "prompt"]) if (typeof o[key] === "string") return (o[key] as string).slice(0, limit);
  }
  return textOf(input, limit);
}

/** What a model answered, as text: its text field, else the result as JSON. */
export function outputPreview(output: unknown, limit = 400): string {
  if (output == null) return "";
  if (typeof output === "string") return output.slice(0, limit);
  if (typeof output === "object" && !Array.isArray(output)) {
    const o = output as Record<string, unknown>;
    for (const key of ["text", "answer", "transcript", "label"]) if (typeof o[key] === "string") return (o[key] as string).slice(0, limit);
  }
  return JSON.stringify(output).slice(0, limit);
}

/** A reference answer as text. */
export function referencePreview(reference: unknown, limit = 400): string {
  if (reference == null) return "";
  if (typeof reference === "string") return reference.slice(0, limit);
  return outputPreview(reference, limit);
}

// ------------------------------------------------------------------ scores
/** A score as text: a share for 0–1 metrics (the judge's too), the verdict for a pairwise one, "–" when there is none. */
export function fmtScore(value: number | null | undefined, metric: string, label?: string | null): string {
  if (value == null) return "–";
  if (metric.startsWith("judge_vs_") && label) return label;
  return fmtShare(value);
}

/** The mean of a metric over a run, as text: a share, or wins, ties and losses for a pairwise one. */
export function fmtMean(summary: MetricSummary | undefined, metric: string): string {
  if (!summary || summary.mean == null) return "–";
  if (metric.startsWith("judge_vs_") && summary.wins != null) return `${summary.wins}W ${summary.ties ?? 0}T ${summary.losses ?? 0}L`;
  return fmtShare(summary.mean);
}

/** good above 0.8, warning above 0.5, critical below (for a metric where less is better, good below 0.2, warning
 * below 0.5); nothing for a missing score. */
export function scoreTone(value: number | null | undefined, lowerIsBetter = false): "good" | "warning" | "critical" | null {
  if (value == null) return null;
  const v = lowerIsBetter ? 1 - value : value;
  return v >= 0.8 ? "good" : v >= 0.5 ? "warning" : "critical";
}

/** The text colour of a tone. */
export const TONE_CLASS = { good: "text-good-text", warning: "text-warning", critical: "text-critical-text" } as const;

/** A share as a whole percentage, "–" for none. */
export const fmtShare = (value: number | null | undefined): string => (value == null ? "–" : `${Math.round(value * 100)}%`);

/** "exact match", "vs <the other run's name>", "judge". */
export function metricLabel(metric: string, runs: Pick<Run, "id" | "name">[] = []): string {
  if (metric.startsWith("judge_vs_")) {
    const other = metric.slice("judge_vs_".length);
    return `vs ${runs.find((r) => r.id === other)?.name ?? other.slice(0, 8)}`;
  }
  return metric.replace(/_/g, " ");
}

// --------------------------------------------------------------- threshold
/** What a threshold can name, each as the run form lists it: the reports' figures, then the metrics. */
export const THRESHOLD_METRICS: Record<Threshold["metric"], string> = {
  accuracy: "accuracy (labels)",
  macro_f1: "macro F1 (labels)",
  entity_micro_f1: "micro F1 (entities)",
  exact_match: "exact match",
  contains: "contains",
  json_valid: "JSON valid",
  wer: "word error rate",
  mrr: "MRR",
  ndcg_at_10: "nDCG@10",
  entity_f1: "entity F1 (mean per example)",
};

/** The metrics where less is better, whose threshold is the most they may be (evals/scoring.py's LOWER_IS_BETTER). */
export const LOWER_IS_BETTER = ["wer"];

/** The threshold the run form's fields give: none without a metric, else its value, or what is wrong with it. */
export function thresholdBody(metric: string, value: string): Threshold | null | string {
  if (!metric) return null;
  const v = Number(value);
  if (!value.trim() || !Number.isFinite(v)) return "Give the value the metric must reach, such as 0.9";
  return { metric: metric as Threshold["metric"], value: v };
}

/** "accuracy 93% ≥ 90%": what a run with a threshold measured against it; "accuracy ≥ 90%" before it has. */
export function thresholdText(run: Pick<Run, "threshold" | "measured" | "failed" | "passed">): string {
  const t = run.threshold;
  if (!t) return "";
  const goal = `${LOWER_IS_BETTER.includes(t.metric) ? "≤" : "≥"} ${fmtShare(t.value)}`;
  const failed = run.passed === false && run.failed ? `, ${run.failed} failed` : "";
  return `${metricLabel(t.metric)} ${run.measured != null ? `${fmtShare(run.measured)} ` : ""}${goal}${failed}`;
}

/** What a run is doing now, for its row: "Running 3/10", "Judging 2/10", "Queued", why its last judging failed or how
 * far a cancelled one got, or its status. */
export function runProgress(run: Run): string {
  const a = run.activity;
  if (!a && run.judge_error) return `Judging failed: ${run.judge_error}`;
  if (!a && run.judge_stopped) return `Judging cancelled: ${run.judge_stopped}`;
  if (a?.kind === "judging") return `Judging ${a.done ?? 0}/${a.total ?? 0}`;
  if (a?.kind === "running") return `Running ${a.done ?? 0}/${a.total ?? 0}`;
  if (a?.kind === "queued") return "Queued";
  return taskStatus(run.status).label;
}

// ------------------------------------------------------------------- forms
/** The JSON object a form field holds, or what is wrong with it. */
export const parseObject = (text: string, what = "The input") => parseJsonObject(text, { what });

/** A reference typed into a form: JSON when it parses as an object or array, else the text itself; empty is none. */
export function parseReference(text: string): unknown {
  const t = text.trim();
  if (!t) return null;
  if (/^[[{]/.test(t)) {
    try {
      return JSON.parse(t);
    } catch {
      /* plain text then */
    }
  }
  return t;
}

// ---------------------------------------------------------------- labeling
/** Label choices typed as a list: split at commas and new lines, trimmed, each once. */
export function parseLabels(text: string): string[] {
  return [...new Set(text.split(/[,\n]/).map((l) => l.trim()).filter(Boolean))];
}

export interface Suggestion {
  /** The label a classifier gave, if it gave one */
  label: string | null;
  confidence: number | null;
  /** The answer as text: what a reference typed from it starts as */
  text: string;
}

/** What a suggestion (a model's output for the example) proposes; null for none. */
export function suggestionOf(output: unknown): Suggestion | null {
  if (output == null) return null;
  const o = typeof output === "object" && !Array.isArray(output) ? (output as Record<string, unknown>) : {};
  const label = typeof o.label === "string" ? o.label : null;
  const confidence = typeof o.confidence === "number" ? o.confidence : null;
  return { label, confidence, text: label ?? outputPreview(output, 100_000) };
}

/** The label a key picks: 1 to 9 for the first nine choices; null for any other key. */
export function labelForKey(key: string, labels: string[]): string | null {
  const n = /^[1-9]$/.test(key) ? Number(key) : 0;
  return n && n <= labels.length ? labels[n - 1] : null;
}

/** The choice a suggestion's label is, matched ignoring case; null when it is none of them. */
export function matchingLabel(suggestion: Suggestion | null, labels: string[]): string | null {
  const label = suggestion?.label?.trim().toLowerCase();
  return label ? (labels.find((l) => l.toLowerCase() === label) ?? null) : null;
}

// ---------------------------------------------------------------- entities
/** An entity of a text, as token classification answers it and a reference keeps it: its label and where it is, in
 * code points (as the API counts; the page's selections count UTF-16 units: toCodePoints). */
export interface Span {
  label: string;
  start: number;
  end: number;
}

/** The entities of a token-classification output or reference ({entities: [...]}), in the text's order; null for a
 * value of another shape. */
export function entitiesOf(value: unknown): Span[] | null {
  const entities = value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>).entities : null;
  if (!Array.isArray(entities)) return null;
  return entities
    .filter((e): e is Span => !!e && typeof e.label === "string" && Number.isInteger(e.start) && Number.isInteger(e.end) && e.start < e.end)
    .map(({ label, start, end }) => ({ label, start, end }))
    .sort((a, b) => a.start - b.start || a.end - b.end);
}

/** A place in ``text`` counted in UTF-16 units, as code points. */
export const toCodePoints = (text: string, units: number): number => Array.from(text.slice(0, units)).length;

/** The span a selection of ``text`` (from ``start`` to ``end``, in UTF-16 units) marks, without the spaces at its
 * ends, in code points; null for one of nothing but spaces. */
export function selectedSpan(text: string, start: number, end: number): Omit<Span, "label"> | null {
  const [from, to] = start <= end ? [start, end] : [end, start];
  const picked = text.slice(from, to);
  const lead = picked.length - picked.trimStart().length;
  const kept = picked.trim();
  if (!kept) return null;
  const at = toCodePoints(text, from + lead);
  return { start: at, end: at + Array.from(kept).length };
}

/** ``spans`` with ``span`` added in place of those it overlaps, in the text's order. */
export function withSpan(spans: Span[], span: Span): Span[] {
  return [...spans.filter((s) => s.end <= span.start || s.start >= span.end), span].sort((a, b) => a.start - b.start);
}

/** The reference a text's entities are saved as: token classification's own shape, each with its text. */
export function entityReference(text: string, spans: Span[]): { entities: (Span & { text: string })[] } {
  const points = Array.from(text);
  return { entities: spans.map((s) => ({ ...s, text: points.slice(s.start, s.end).join("") })) };
}

// ------------------------------------------------------------------- split
/** What a run answers of a dataset that holds examples out for testing, as the run form offers it. */
export const RUN_SPLITS: Record<NonNullable<Run["split"]>, string> = { test: "The test side", train: "The train side", all: "Every example" };

/** A dataset's split in words, "25% held out for testing (15 examples)"; empty for a dataset without one. */
export function splitText(d: Pick<Dataset, "test_share" | "test_examples">): string {
  return d.test_share > 0 ? `${fmtShare(d.test_share)} held out for testing (${d.test_examples} ${d.test_examples === 1 ? "example" : "examples"})` : "";
}

/** A test share typed as a percentage, from 0 to 50 (empty: 0), as the API takes it (0 to 0.5, in steps of 0.01%);
 * a message for one it would refuse. */
export function parseTestShare(text: string): number | string {
  const v = Number(text.trim() || "0");
  return Number.isFinite(v) && v >= 0 && v <= 50 ? Math.round(v * 100) / 10_000 : "Give a percentage from 0 to 50";
}

/** The least confidence a bulk accept takes, typed from 0 to 1: null for none (every suggestion), a message for a
 * number outside. */
export function parseConfidence(text: string): number | null | string {
  if (!text.trim()) return null;
  const v = Number(text);
  return Number.isFinite(v) && v >= 0 && v <= 1 ? v : "Give a confidence from 0 to 1, such as 0.9";
}

// ---------------------------------------------------------------- training
/** The job's params the dataset gives itself: its training file, and the fields of each row in it (a label, or a
 * text's entities). */
export const TRAINING_FILE_FIELDS = ["train_file", "text_column", "label_column", "entities_column"];

/** A job's params schema without the fields the dataset's training file fills in. */
export function trainingSchema<S extends { properties?: Record<string, unknown>; required?: string[] }>(schema: S): S {
  const properties = Object.fromEntries(Object.entries(schema.properties ?? {}).filter(([k]) => !TRAINING_FILE_FIELDS.includes(k)));
  return { ...schema, properties, required: (schema.required ?? []).filter((k) => !TRAINING_FILE_FIELDS.includes(k)) };
}
