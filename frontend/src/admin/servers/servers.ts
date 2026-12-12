// What the Model servers section (ServersSection.tsx) needs that is not
// drawing: where the hash points, the editor's forms to and from the API's
// entries, checking them, and the words and colors of what a probe found.

import { parseHash } from "../../shared/browser";
import type { KV } from "../../shared/components";
import type { ModelEntry, ModelServerInfo, Status } from "../../shared/types";
import { parseJsonObject } from "../../shared/json";
import type { Schemas } from "../../shared/api";

// --------------------------------------------------------------- API types
// The section's names for the API's answers; shared/types.ts keeps those more than one section reads.
/** GET /admin/model-servers, and the reply of every change to it. */
export type ModelServers = Schemas["ModelServers"];
export type ProviderInfo = Schemas["ProviderInfo"];
/** An engine the file sets up: its command, and the fields an entry fills in (args), as JSON Schema. */
export type EngineInfo = Schemas["EngineInfo"];
export type ModelTask = ModelEntry["task"];
/** PUT /admin/model-servers/providers/{name} body. */
export type Provider = Schemas["Provider"];
/** POST /admin/model-servers/probe */
export type ModelServerProbe = Schemas["ModelServerProbe"];

/** What the section shows, the entries and the providers (GET /admin/model-servers): what every change here changes. */

// ------------------------------------------------------------------ hash
export type ServersLocation =
  | { view: "overview" }
  /** The new-entry form, prefilled from ``dup`` when given */
  | { view: "new"; dup?: string }
  | { view: "model"; id: string };

/** What "#/servers", "#/servers/new?dup=x" and "#/servers/model/<id>" point at. */
export function locationFromHash(hash: string): ServersLocation {
  const { parts, params } = parseHash(hash);
  const [section, view, id] = parts;
  if (section !== "servers") return { view: "overview" };
  if (view === "new") {
    const dup = params.get("dup");
    return dup ? { view: "new", dup } : { view: "new" };
  }
  if (view === "model" && id) return { view: "model", id };
  return { view: "overview" };
}

export function serversHash(loc: ServersLocation): string {
  switch (loc.view) {
    case "overview":
      return "#/servers";
    case "new":
      return loc.dup ? `#/servers/new?dup=${encodeURIComponent(loc.dup)}` : "#/servers/new";
    case "model":
      return `#/servers/model/${encodeURIComponent(loc.id)}`;
  }
}

// ----------------------------------------------------------- shell words
/** A command line as its words, the way the server's shlex.split reads it: quotes and backslashes. */
export function shellSplit(line: string): string[] {
  const words: string[] = [];
  let word = "";
  let inWord = false;
  let quote: "'" | '"' | null = null;
  for (let i = 0; i < line.length; i++) {
    const c = line[i];
    if (quote === "'") {
      if (c === "'") quote = null;
      else word += c;
    } else if (quote === '"') {
      if (c === '"') quote = null;
      else if (c === "\\" && i + 1 < line.length && '"\\$`'.includes(line[i + 1])) word += line[++i];
      else word += c;
    } else if (c === "'" || c === '"') {
      quote = c;
      inWord = true;
    } else if (c === "\\" && i + 1 < line.length) {
      word += line[++i];
      inWord = true;
    } else if (/\s/.test(c)) {
      if (inWord) words.push(word);
      word = "";
      inWord = false;
    } else {
      word += c;
      inWord = true;
    }
  }
  if (quote) throw new Error(`The command has an unclosed ${quote}`);
  if (inWord) words.push(word);
  return words;
}

/** Words as one command line that ``shellSplit`` reads back the same; only words that need it are quoted. */
export const shellJoin = (words: string[]): string =>
  words.map((w) => (w && /^[\w@%+=:,./{}-]+$/.test(w) ? w : `'${w.replaceAll("'", `'"'"'`)}'`)).join(" ");

// ------------------------------------------------------------------ form
export type BackendKind = "provider" | "url" | "engine" | "cmd" | "hub" | "same";
export const BACKEND_KINDS: [BackendKind, string, string][] = [
  ["provider", "Provider", "A server named once under providers, such as Ollama or LM Studio"],
  ["url", "URL", "A server that already runs elsewhere"],
  ["engine", "Engine", "A server this service starts from an engine the file sets up (llama.cpp, MLX, vLLM): pick it, fill in its fields"],
  ["cmd", "Command", "A server this service starts when the model loads, and stops when it is evicted"],
  ["hub", "In-process", "A Hugging Face model run in this process"],
  ["same", "Same as", "Another name for a model, loaded once for every name: an entry here, or any model this service runs"],
];

/** The backend's part of the editor: every field as text, empty meaning not given (the provider's value, or the default). */
export interface BackendForm {
  kind: BackendKind;
  provider: string;
  url: string;
  /** The command as one line of shell words */
  cmd: string;
  hub: string;
  /** An engine's name, and its fields' values (what the engine's form holds) */
  engine: string;
  args: Record<string, unknown>;
  /** The model this is another name for */
  same: string;
  /** The hub model's branch, tag or commit */
  revision: string;
  max_length: string;
  upstream_model: string;
  memory_gb: string;
  max_concurrency: string;
  startup_timeout: string;
  request_timeout: string;
  health_path: string;
  on_evict: "" | NonNullable<ModelEntry["on_evict"]>;
  env: KV[];
  /** A JSON object as text, parsed on submit */
  extra: string;
}

/** One entry's editor: what it is, and its backend's fields beside. */
export interface EntryForm extends BackendForm {
  model_id: string;
  task: ModelTask;
  description: string;
  /** Comma-separated */
  tags: string;
  /** The input fields filled in when a request leaves them out: a JSON object as text, parsed on submit */
  defaults: string;
}

/** A new entry, on ``provider`` when one is given, else at a URL. */
export const emptyEntry = (provider = ""): EntryForm => ({
  model_id: "",
  task: "vision-language",
  description: "",
  tags: "",
  defaults: "",
  kind: provider ? "provider" : "url",
  provider,
  url: "",
  cmd: "",
  hub: "",
  engine: "",
  args: {},
  same: "",
  revision: "",
  max_length: "",
  upstream_model: "",
  memory_gb: "",
  max_concurrency: "",
  startup_timeout: "",
  request_timeout: "",
  health_path: "",
  on_evict: "",
  env: [],
  extra: "",
});

const text = (value: string | number | null | undefined) => (value == null ? "" : String(value));

function kindOf(backend: ModelEntry): BackendKind {
  if (backend.same) return "same";
  if (backend.provider) return "provider";
  if (backend.engine) return "engine";
  if (backend.cmd?.length) return "cmd";
  if (backend.hub) return "hub";
  return "url";
}

export function entryForm(entry: ModelEntry, modelId: string): EntryForm {
  return {
    model_id: modelId,
    task: entry.task,
    description: entry.description ?? "",
    tags: (entry.tags ?? []).join(", "),
    defaults: asJson(entry.defaults),
    kind: kindOf(entry),
    provider: text(entry.provider),
    url: text(entry.url),
    cmd: entry.cmd?.length ? shellJoin(entry.cmd) : "",
    hub: text(entry.hub),
    engine: text(entry.engine),
    args: { ...(entry.args ?? {}) },
    same: text(entry.same),
    revision: text(entry.revision),
    max_length: text(entry.max_length),
    upstream_model: text(entry.upstream_model),
    memory_gb: text(entry.memory_gb),
    max_concurrency: text(entry.max_concurrency),
    startup_timeout: text(entry.startup_timeout),
    request_timeout: text(entry.request_timeout),
    health_path: text(entry.health_path),
    on_evict: entry.on_evict ?? "",
    env: Object.entries(entry.env ?? {}).map(([key, value]) => ({ key, value })),
    extra: asJson(entry.extra),
  };
}

const asJson = (value: Record<string, unknown> | null | undefined) =>
  value && Object.keys(value).length ? JSON.stringify(value, null, 2) : "";

/** The extra fields as an object, or what is wrong with the text. Empty text is none. */
function parseExtra(value: string): { extra: Record<string, unknown> } | { error: string } {
  const parsed = parseJsonObject(value, { what: "Extra fields", plural: true, emptyMeans: {} });
  return parsed.ok ? { extra: parsed.value } : { error: parsed.error };
}

/** The defaults as an object, or what is wrong with the text. Empty text is none. */
function parseDefaults(value: string): { defaults: Record<string, unknown> } | { error: string } {
  const parsed = parseJsonObject(value, { what: "Defaults", plural: true, emptyMeans: {} });
  return parsed.ok ? { defaults: parsed.value } : { error: parsed.error };
}

/** The entry the form describes, with only the fields it gives. Throws on bad JSON or quotes: validate first. */
export function entryFromForm(form: EntryForm): ModelEntry {
  const tags = form.tags.split(",").map((t) => t.trim()).filter(Boolean);
  const out: ModelEntry = { task: form.task };
  if (form.description.trim()) out.description = form.description.trim();
  if (tags.length) out.tags = tags;
  const defaults = parseDefaults(form.defaults);
  if ("error" in defaults) throw new Error(defaults.error);
  if (Object.keys(defaults.defaults).length) out.defaults = defaults.defaults;
  // A name for another model runs as that one does: it sets nothing else.
  if (form.kind === "same") return { ...out, same: form.same.trim() };
  if (form.kind === "provider") out.provider = form.provider.trim();
  if (form.kind === "url") out.url = form.url.trim();
  if (form.kind === "cmd") out.cmd = shellSplit(form.cmd);
  if (form.kind === "engine") {
    out.engine = form.engine;
    const args = Object.entries(form.args).filter(([, v]) => (typeof v === "string" ? v.trim() !== "" : typeof v === "number"));
    if (args.length) out.args = Object.fromEntries(args.map(([k, v]) => [k, typeof v === "string" ? v.trim() : v])) as Record<string, string | number>;
  }
  if (form.kind === "hub") {
    out.hub = form.hub.trim();
    if (form.revision.trim()) out.revision = form.revision.trim();
    if (form.max_length.trim()) out.max_length = Number(form.max_length);
  }
  if (form.upstream_model.trim()) out.upstream_model = form.upstream_model.trim();
  for (const name of ["memory_gb", "max_concurrency", "startup_timeout", "request_timeout"] as const) {
    if (form[name].trim()) out[name] = Number(form[name]);
  }
  if (form.health_path.trim()) out.health_path = form.health_path.trim();
  if (form.on_evict) out.on_evict = form.on_evict;
  if (form.kind === "cmd" && form.env.length) out.env = Object.fromEntries(form.env.map((r) => [r.key.trim(), r.value]));
  const extra = parseExtra(form.extra);
  if ("error" in extra) throw new Error(extra.error);
  if (Object.keys(extra.extra).length) out.extra = extra.extra;
  return out;
}

/** The same form as the editor shows it; two forms with the same key are the same entry. */
export const formKey = (form: EntryForm): string => JSON.stringify(form);

const MODEL_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$/;
const ENV_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;

/**
 * What stops the form being saved that only the page can tell (a command's quoting, the extra JSON, a provider or an
 * engine that exists, a part left empty, a server elsewhere for a task only this service runs); empty when nothing
 * does. ``providers`` and ``engines``: the names that exist; ``remoteTasks``: the tasks a server elsewhere answers.
 * An engine's fields are its form's to check. What the ModelEntry schema
 * holds (numbers' bounds, the revision, the health path, the URL, on_evict) the server's answer says.
 */
export function validateEntry(form: EntryForm, providers: string[], remoteTasks: string[], engines: string[] = []): string[] {
  const errors: string[] = [];
  if (!MODEL_ID_RE.test(form.model_id.trim())) errors.push("The model ID is letters, digits and ._:/@+-, up to 200");
  if (!remoteTasks.includes(form.task) && form.kind !== "hub" && form.kind !== "same") errors.push(`${form.task} runs in this process, so make it in-process (Hub) or the same as a model`);
  if (form.kind === "same" && !form.same.trim()) errors.push("Name the model it is another name for");
  if (form.kind === "same" && form.same.trim() && form.same.trim() === form.model_id.trim()) errors.push("It cannot be another name for itself");
  if (form.kind === "provider" && !form.provider) errors.push("Pick a provider");
  if (form.kind === "provider" && form.provider && !providers.includes(form.provider)) errors.push(`There is no provider named ${form.provider}`);
  if (form.kind === "url" && !form.url.trim()) errors.push("Give the URL");
  if (form.kind === "engine" && !form.engine) errors.push("Pick an engine");
  if (form.kind === "engine" && form.engine && !engines.includes(form.engine)) errors.push(`There is no engine named ${form.engine}`);
  if (form.kind === "hub" && !form.hub.trim()) errors.push("Give the Hub model ID");
  if (form.kind === "cmd") {
    try {
      if (!shellSplit(form.cmd).length) errors.push("Give the command");
    } catch (e) {
      errors.push((e as Error).message);
    }
    for (const row of form.env) if (!ENV_RE.test(row.key.trim())) errors.push(`${row.key.trim() || "A variable"} is not a valid variable name`);
  }
  const extra = parseExtra(form.extra);
  if ("error" in extra) errors.push(extra.error);
  const defaults = parseDefaults(form.defaults);
  if ("error" in defaults) errors.push(defaults.error);
  return errors;
}

// -------------------------------------------------------------- providers
/**
 * Providers most people run, to start from: a name and the settings (the Provider schema's fields; its form fills the
 * rest), each at its own default port. Every one answers the OpenAI routes under /v1 without a key. Only Ollama can be
 * asked to unload a model. vLLM and SGLang batch, so they take many requests at once.
 */
export const PROVIDER_PRESETS: [label: string, name: string, settings: Partial<Provider>][] = [
  ["Ollama", "ollama", { url: "http://127.0.0.1:11434", max_concurrency: 4, on_evict: "unload", description: "Ollama on this machine" }],
  ["LM Studio", "lmstudio", { url: "http://127.0.0.1:1234", max_concurrency: 4, on_evict: "stop", description: "LM Studio's server on this machine (JIT loading on)" }],
  // llama-server lists its one model by file name or alias, not by what is asked for, so /health says it is up.
  // Its default port was 8080 before release b11521, and still is in its Docker images.
  ["llama.cpp", "llamacpp", { url: "http://127.0.0.1:9931", health_path: "/health", max_concurrency: 4, on_evict: "stop", description: "llama.cpp's llama-server on this machine (-np sets how many requests it runs at once)" }],
  ["MLX LM", "mlx", { url: "http://127.0.0.1:8080", max_concurrency: 1, on_evict: "stop", description: "mlx_lm.server on this Mac (Apple silicon), one request at a time" }],
  ["Jan", "jan", { url: "http://127.0.0.1:1337", max_concurrency: 4, on_evict: "stop", description: "Jan's Local API Server on this machine, with no API key set" }],
  ["LocalAI", "localai", { url: "http://127.0.0.1:8080", max_concurrency: 4, on_evict: "stop", description: "LocalAI on this machine" }],
  ["vLLM", "vllm", { url: "http://127.0.0.1:8000", max_concurrency: 32, on_evict: "stop", description: "vLLM's OpenAI server (vllm serve) already running on this machine" }],
  ["SGLang", "sglang", { url: "http://127.0.0.1:30000", max_concurrency: 32, on_evict: "stop", description: "SGLang's server already running on this machine" }],
];

/**
 * Services on the internet that answer the OpenAI routes: pick one and paste its API key. Each URL is what comes before
 * /v1, which the client adds, so a service whose routes are elsewhere (Gemini's are under /v1beta/openai) cannot be one.
 */
export const HOSTED_PROVIDER_PRESETS: typeof PROVIDER_PRESETS = [
  ["OpenAI", "openai", { url: "https://api.openai.com", description: "OpenAI's API" }],
  ["OpenRouter", "openrouter", { url: "https://openrouter.ai/api", description: "OpenRouter: many vendors' models behind one key" }],
  ["Groq", "groq", { url: "https://api.groq.com/openai", description: "Groq's API" }],
  ["Mistral", "mistral", { url: "https://api.mistral.ai", description: "Mistral's API" }],
  ["DeepSeek", "deepseek", { url: "https://api.deepseek.com", description: "DeepSeek's API" }],
  ["Together", "together", { url: "https://api.together.xyz", description: "Together AI's API" }],
  ["Fireworks", "fireworks", { url: "https://api.fireworks.ai/inference", description: "Fireworks AI's API" }],
  ["xAI", "xai", { url: "https://api.x.ai", description: "xAI's API" }],
];

const PROVIDER_NAME_RE = /^[a-z][a-z0-9_-]{0,62}$/;

/** What is wrong with a provider's name (it is in the path, not in the Provider schema), or "". */
export const providerNameProblem = (name: string): string =>
  PROVIDER_NAME_RE.test(name.trim()) ? "" : "The name is lower case letters, digits, _ and -, starting with a letter";

// --------------------------------------------------------------- display
/** What an entry's backend is in a few words: the provider, the engine, the program, in-process with the Hub ID, the model it is the same as, or the URL. */
export function backendLabel(backend: ModelEntry): string {
  switch (kindOf(backend)) {
    case "provider":
      return backend.provider ?? "";
    case "engine":
      return backend.engine ?? "";
    case "cmd":
      return backend.cmd?.[0]?.split("/").pop() ?? "";
    case "hub":
      return `in-process ${backend.hub ?? ""}`.trim();
    case "same":
      return `same as ${backend.same ?? ""}`;
    case "url":
      return (backend.url ?? "").replace(/^https?:\/\//, "");
  }
}

export const PROBE: Record<ModelServerProbe["state"], Status> = {
  ok: { label: "can serve", color: "var(--good)" },
  unlisted: { label: "does not list the model", color: "var(--warning)" },
  unavailable: { label: "unavailable", color: "var(--critical)" },
};

export const ORIGIN: Record<ModelServerInfo["origin"], string> = {
  file: "file",
  saved: "saved here",
  replaced: "edited here",
};

export const STATUS_COLOR: Record<ModelServerInfo["status"], string> = {
  loaded: "var(--good)",
  loading: "var(--warning)",
  unloaded: "var(--muted-foreground)",
};
