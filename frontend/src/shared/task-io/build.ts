// What the task inputs send and what the outputs compute: plain functions,
// so they are tested without a browser. Each builder returns the task's
// input (as models/contracts.py defines it) or why the form cannot run yet.
import { fmtBytes } from "../format";
import { numberProblem, property, type JSONSchema, type TaskLimits } from "./schema";

export interface Built {
  input: unknown;
  /** "" when the input can run */
  problem: string;
}

const fail = (problem: string): Built => ({ input: null, problem });

function textProblem(label: string, text: string, limits: TaskLimits): string {
  if (!text.trim()) return `${label} is empty.`;
  if (text.length > limits.max_input_chars) return `${label} is longer than ${limits.max_input_chars} characters.`;
  return "";
}

// ------------------------------------------------------------ generation
export interface GenerationSettings {
  maxLength: string;
  temperature: string;
  topP: string;
  sample: boolean;
}

/** The settings' starting values, from the input schema's defaults. */
export function defaultGeneration(schema: JSONSchema | null): GenerationSettings {
  const d = (name: string, fallback: unknown) => String(property(schema, name)?.default ?? fallback);
  return { maxLength: "128", temperature: d("temperature", 0.7), topP: d("top_p", 0.9), sample: property(schema, "do_sample")?.default !== false };
}

/** The generation fields of an input, checked against the schema's bounds. */
function generationFields(settings: GenerationSettings, schema: JSONSchema | null): Built {
  const fields: Record<string, unknown> = { do_sample: settings.sample };
  const checks: [string, string, string][] = [
    ["max_length", "Max new tokens", settings.maxLength],
    ["temperature", "Temperature", settings.temperature],
    ["top_p", "Top p", settings.topP],
  ];
  for (const [name, label, raw] of checks) {
    // Sampling settings only count when sampling.
    if (!settings.sample && name !== "max_length") continue;
    if (!raw.trim()) {
      if (name === "max_length") continue; // unset: the model's default
      return fail(`${label} is empty.`);
    }
    const value = Number(raw);
    const problem = numberProblem(label, value, property(schema, name));
    if (problem) return fail(problem);
    fields[name] = value;
  }
  return { input: fields, problem: "" };
}

export function textGenerationInput(prompt: string, settings: GenerationSettings, schema: JSONSchema | null, limits: TaskLimits): Built {
  const problem = textProblem("The prompt", prompt, limits);
  if (problem) return fail(problem);
  const generation = generationFields(settings, schema);
  if (generation.problem) return generation;
  return { input: { text: prompt, ...(generation.input as object) }, problem: "" };
}

/** A prompt, about an image when there is one (sent as a chat with an image part, as /v1/chat/completions does). */
export function visionInput(
  prompt: string,
  imageUrl: string | null,
  settings: GenerationSettings,
  schema: JSONSchema | null,
  limits: TaskLimits,
): Built {
  const built = textGenerationInput(prompt, settings, schema, limits);
  if (built.problem || !imageUrl) return built;
  const messages = [{ role: "user", content: [{ type: "text", text: prompt }, { type: "image_url", image_url: { url: imageUrl } }] }];
  return { input: { ...(built.input as object), messages }, problem: "" };
}

// ------------------------------------------------------------ text inputs
export function classificationInput(text: string, limits: TaskLimits): Built {
  const problem = textProblem("The text", text, limits);
  return problem ? fail(problem) : { input: { text }, problem: "" };
}

/** Labels typed comma-separated: each trimmed, empty ones and repeats dropped. */
function labelsOf(text: string): string[] {
  return [...new Set(text.split(",").map((l) => l.trim()).filter(Boolean))];
}

/** A text and the labels to choose among (zero-shot), at most as many as the input schema allows. */
export function zeroShotInput(text: string, labels: string, multiLabel: boolean, schema: JSONSchema | null, limits: TaskLimits): Built {
  const problem = textProblem("The text", text, limits);
  if (problem) return fail(problem);
  const named = labelsOf(labels);
  const most = property(schema, "labels")?.maxItems;
  if (!named.length) return fail("Name at least one label.");
  if (most != null && named.length > most) return fail(`At most ${most} labels.`);
  return { input: { text, labels: named, multi_label: multiLabel }, problem: "" };
}

export function questionAnsweringInput(question: string, context: string, limits: TaskLimits): Built {
  const problem = textProblem("The question", question, limits) || textProblem("The context", context, limits);
  return problem ? fail(problem) : { input: { question, context }, problem: "" };
}

/** One text per non-empty line. */
export function embeddingInput(lines: string, limits: TaskLimits): Built {
  const texts = lines.split("\n").map((l) => l.trim()).filter(Boolean);
  if (!texts.length) return fail("Enter at least one text, one per line.");
  if (texts.length > limits.max_embedding_inputs) return fail(`At most ${limits.max_embedding_inputs} texts at once.`);
  const long = texts.findIndex((t) => t.length > limits.max_input_chars);
  if (long >= 0) return fail(`Line ${long + 1} is longer than ${limits.max_input_chars} characters.`);
  return { input: { texts }, problem: "" };
}

// ------------------------------------------------------------------ files
export interface LoadedFile {
  name: string;
  /** A data: URL of the file */
  url: string;
  bytes: number;
}

/** The base64 part of a data URL. */
const base64Of = (dataUrl: string): string => dataUrl.slice(dataUrl.indexOf(",") + 1);

/** Why ``file`` cannot be sent: too large, or not one of ``types`` (MIME subtypes after "image/"). */
export function imageProblem(file: { type: string; size: number }, types: string[], maxBytes: number): string {
  const subtype = file.type.replace(/^image\//, "");
  if (!file.type.startsWith("image/") || !types.includes(subtype)) return `Use a ${types.join(", ").toUpperCase()} image.`;
  if (file.size > maxBytes) return `The image is larger than ${fmtBytes(maxBytes)}.`;
  return "";
}

export function speechInput(
  audio: LoadedFile | null,
  language: string,
  prompt: string,
  limits: TaskLimits,
  timestamps = false,
): Built {
  if (!audio) return fail("Choose an audio file.");
  if (audio.bytes > limits.max_audio_bytes) return fail(`The audio is larger than ${fmtBytes(limits.max_audio_bytes)}.`);
  const input: Record<string, unknown> = { audio: base64Of(audio.url), filename: audio.name };
  if (language.trim()) input.language = language.trim();
  if (prompt.trim()) input.prompt = prompt.trim();
  if (timestamps) input.timestamps = true;
  return { input, problem: "" };
}

/** Seconds as m:ss.s (h:mm:ss.s past an hour), as a transcript's segments show their times. */
export function clockTime(seconds: number): string {
  const tenths = Math.round(seconds * 10);
  const h = Math.floor(tenths / 36000);
  const m = Math.floor((tenths % 36000) / 600);
  const s = ((tenths % 600) / 10).toFixed(1).padStart(4, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
}

// --------------------------------------------------------------- decision
export type QuestionType = "noul" | "choice" | "score";

export interface DraftQuestion {
  name: string;
  type: QuestionType;
  instructions: string;
  /** Choice: the options, one per line. Score: the levels, lowest first, one per line. */
  options: string;
}

/** The questions, in Perplexity's format, from the drafts, or why they are not ready. */
function decisionQuestions(drafts: DraftQuestion[]): { questions: Record<string, unknown>; problem: string } {
  const questions: Record<string, unknown> = {};
  if (!drafts.length) return { questions, problem: "Add a question." };
  for (const [i, q] of drafts.entries()) {
    const name = q.name.trim();
    const where = name ? `Question "${name}"` : `Question ${i + 1}`;
    if (!name) return { questions, problem: `${where} needs a name.` };
    if (name in questions) return { questions, problem: `Two questions are named "${name}".` };
    const lines = q.options.split("\n").map((l) => l.trim()).filter(Boolean);
    let criteria: unknown = null;
    if (q.type === "noul") {
      if (!q.instructions.trim()) return { questions, problem: `${where} needs instructions: what is true or false?` };
    } else if (q.type === "choice") {
      if (!lines.length) return { questions, problem: `${where} needs options, one per line.` };
      criteria = Object.fromEntries(lines.map((o) => [o, null]));
    } else {
      if (!lines.length || lines.length > 10) return { questions, problem: `${where} needs 1 to 10 levels, lowest first.` };
      criteria = lines;
    }
    questions[name] = { type: q.type, instructions: q.instructions.trim(), criteria };
  }
  return { questions, problem: "" };
}

/** A decision about a text state or an image. */
export function decisionInput(state: string, image: LoadedFile | null, drafts: DraftQuestion[], limits: TaskLimits): Built {
  const { questions, problem } = decisionQuestions(drafts);
  if (problem) return fail(problem);
  if (image) return { input: { image: base64Of(image.url), questions }, problem: "" };
  const stateProblem = textProblem("The state", state, limits);
  return stateProblem ? fail(stateProblem) : { input: { state, questions }, problem: "" };
}

// ---------------------------------------------------------------- outputs
/** Labels by score, highest first. */
export function rankedScores(scores: Record<string, number>): [string, number][] {
  return Object.entries(scores).sort(([, a], [, b]) => b - a);
}

/** The context split around the first occurrence of the answer (ignoring case), or null if it is not found. */
export function answerSpan(context: string, answer: string): [string, string, string] | null {
  const at = answer ? context.toLowerCase().indexOf(answer.toLowerCase()) : -1;
  if (at < 0) return null;
  return [context.slice(0, at), context.slice(at, at + answer.length), context.slice(at + answer.length)];
}

export function norm(v: number[]): number {
  return Math.sqrt(v.reduce((sum, x) => sum + x * x, 0));
}

export function cosine(a: number[], b: number[]): number {
  const n = norm(a) * norm(b);
  return n ? a.reduce((sum, x, i) => sum + x * b[i], 0) / n : 0;
}

/** Cosine similarity of every pair. */
export function similarityMatrix(vectors: number[][]): number[][] {
  return vectors.map((a) => vectors.map((b) => cosine(a, b)));
}

/**
 * One answer, read for display: the headline, the probabilities (a score's by its levels' names), and the flags a
 * model adds of its own (vegaml's).
 */
export function decisionSummary(answer: Record<string, unknown>): { headline: string; probs: [string, number][]; flags: string[] } {
  const legend = (answer.legend ?? {}) as Record<string, string>;
  const given = (answer.probabilities ?? {}) as Record<string, number>;
  let probs = rankedScores(Object.fromEntries(Object.entries(given).map(([k, p]) => [legend[k] ?? k, p])));
  let headline = "";
  if (typeof answer.choice === "string") headline = answer.choice;
  else if (typeof answer.score === "number") headline = `score ${answer.score.toFixed(2)}`;
  else if (typeof answer.noul === "number") {
    headline = answer.noul >= 0.5 ? "yes" : "no";
    probs = rankedScores({ yes: answer.noul, no: 1 - answer.noul });
  }
  const flags: string[] = [];
  if (answer.abstain === true) flags.push("abstains: not confident enough to answer");
  if (answer.unbound === true) flags.push("input looks unlike what it was trained on");
  if (Array.isArray(answer.prediction_set) && answer.prediction_set.length > 1) flags.push(`could be any of: ${answer.prediction_set.join(", ")}`);
  return { headline, probs, flags };
}

// ------------------------------------------------------- tabular prediction
/** How a tabular predictor's column is entered: a number, true or false, or text. */
export type TabularKind = "number" | "bool" | "text";

/**
 * A tabular predictor's input fields: each column it was trained on, by its type there (AutoGluon's: int, float,
 * bool, object, category, datetime). A true/false column is sent as a boolean: AutoGluon reads the text "true" as
 * neither, and predicts as if the value were something else.
 */
export function tabularFields(columns: Record<string, string>): { name: string; kind: TabularKind }[] {
  return Object.entries(columns).map(([name, type]) => ({ name, kind: type === "int" || type === "float" ? "number" : type === "bool" ? "bool" : "text" }));
}

/** One row from the fields as typed, an empty field as missing; with each class's probability if asked. */
export function tabularInput(fields: { name: string; kind: TabularKind }[], values: Record<string, string>, probabilities: boolean): Built {
  const row: Record<string, unknown> = {};
  for (const f of fields) {
    const raw = (values[f.name] ?? "").trim();
    if (!raw) row[f.name] = null;
    else if (f.kind === "text") row[f.name] = raw;
    else if (f.kind === "bool") {
      if (!/^(true|false)$/i.test(raw)) return fail(`${f.name} is true or false.`);
      row[f.name] = raw.toLowerCase() === "true";
    } else if (Number.isFinite(Number(raw))) row[f.name] = Number(raw);
    else return fail(`${f.name} is a number.`);
  }
  return { input: { rows: [row], probabilities }, problem: "" };
}

/** A training row's values as the fields hold them, as text. */
export const tabularValues = (sample: Record<string, unknown> | null | undefined): Record<string, string> =>
  Object.fromEntries(Object.entries(sample ?? {}).map(([k, v]) => [k, v == null ? "" : String(v)]));

// ------------------------------------------------------ time-series forecast
interface SeriesReport {
  target?: string;
  series?: { id?: string | null; history?: { t: string; y: number | null }[] }[];
}

/**
 * A forecast's input to start from: the first series' recent history in its predictor's report.json, as rows of the
 * ID, timestamp and target columns its job was trained with (``params``); no rows without them.
 */
export function forecastStart(params: Record<string, unknown> | undefined, report: unknown): { rows: Record<string, unknown>[] } {
  const r = (report ?? {}) as SeriesReport;
  const series = r.series?.[0];
  if (!params || !r.target || !series?.history?.length) return { rows: [] };
  const timestamp = typeof params.timestamp_column === "string" ? params.timestamp_column : "timestamp";
  const id = typeof params.id_column === "string" ? params.id_column : null;
  return { rows: series.history.map((h) => ({ ...(id ? { [id]: series.id } : {}), [timestamp]: h.t, [r.target!]: h.y })) };
}

/** A forecast's input typed as JSON: an object with its history's ``rows``. */
export function forecastInput(text: string): Built {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    return fail("The input is not valid JSON.");
  }
  const rows = (value as { rows?: unknown } | null)?.rows;
  if (!Array.isArray(rows) || !rows.length) return fail("Give the series' history as rows: one object per time step.");
  return { input: value, problem: "" };
}

// ------------------------------------------------------- token classification
export interface FoundEntity {
  label: string;
  text: string;
  start: number;
  end: number;
  score: number;
}

/** ``text`` cut at its entities, each piece with the entity it is, if any: what an output or the labeler highlights.
 * Offsets count code points, as the server does (a string here counts UTF-16 units). Entities that overlap one before
 * them, or fall outside the text, are left out. */
export function entitySegments<E extends { start: number; end: number }>(text: string, entities: E[]): { text: string; entity?: E }[] {
  const chars = Array.from(text);
  const slice = (from: number, to?: number) => chars.slice(from, to).join("");
  const out: { text: string; entity?: E }[] = [];
  let at = 0;
  for (const e of [...entities].sort((a, b) => a.start - b.start)) {
    if (e.start < at || e.end > chars.length || e.end <= e.start) continue;
    if (e.start > at) out.push({ text: slice(at, e.start) });
    out.push({ text: slice(e.start, e.end), entity: e });
    at = e.end;
  }
  if (at < chars.length) out.push({ text: slice(at) });
  return out;
}
