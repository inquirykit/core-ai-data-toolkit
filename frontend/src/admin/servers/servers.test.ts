import { describe, expect, it } from "vitest";
import type { ModelEntry } from "../../shared/types";
import {
  backendLabel,
  emptyEntry,
  entryForm,
  entryFromForm,
  HOSTED_PROVIDER_PRESETS,
  locationFromHash,
  PROVIDER_PRESETS,
  providerNameProblem,
  serversHash,
  shellJoin,
  shellSplit,
  validateEntry,
} from "./servers";

const entry: ModelEntry = {
  task: "vision-language",
  description: "Qwen3.5 4B",
  tags: ["chat", "image"],
  cmd: ["mlx_vlm.server", "--model", "mlx-community/Qwen3.5-4B-4bit", "--port", "{port}"],
  memory_gb: 3.5,
  env: { HF_HOME: "/data/hf" },
  extra: { chat_template_kwargs: { enable_thinking: false } },
};

// The tasks a server elsewhere answers, as GET /admin/model-servers gives them (remote_tasks).
const REMOTE = ["text-generation", "vision-language", "embedding", "rerank", "speech-to-text"];

describe("the location in the hash", () => {
  it("reads the view", () => {
    expect(locationFromHash("#/servers")).toEqual({ view: "overview" });
    expect(locationFromHash("#/servers/new")).toEqual({ view: "new" });
    expect(locationFromHash("#/servers/new?dup=qwen3.5-4b")).toEqual({ view: "new", dup: "qwen3.5-4b" });
    expect(locationFromHash("#/servers/model/local%2Fchat")).toEqual({ view: "model", id: "local/chat" });
    expect(locationFromHash("#/enrichers/x")).toEqual({ view: "overview" });
  });

  it("round-trips, slashes in IDs included", () => {
    for (const loc of [{ view: "overview" }, { view: "new" }, { view: "new", dup: "a/b" }, { view: "model", id: "org/m:4b" }] as const) {
      expect(locationFromHash(serversHash(loc))).toEqual(loc);
    }
  });
});

describe("shell words", () => {
  it("split like shlex", () => {
    expect(shellSplit(`llama-server -hf a/b:Q4 --chat-template-kwargs '{"enable_thinking":false}' --port {port}`)).toEqual([
      "llama-server", "-hf", "a/b:Q4", "--chat-template-kwargs", '{"enable_thinking":false}', "--port", "{port}",
    ]);
    expect(shellSplit(`a "b c" d\\ e ''`)).toEqual(["a", "b c", "d e", ""]);
    expect(() => shellSplit("a 'b")).toThrow("unclosed");
  });

  it("join so they split back the same", () => {
    for (const words of [["a", "b c", "it's", "", "{port}", '{"x":1}'], ["mlx_lm.server", "--model", "org/m-4bit"]]) {
      expect(shellSplit(shellJoin(words))).toEqual(words);
    }
    expect(shellJoin(["mlx_lm.server", "--port", "{port}"])).toBe("mlx_lm.server --port {port}");
  });
});

describe("the entry form", () => {
  it("round-trips an entry, giving only what was given", () => {
    const form = entryForm(entry, "qwen3.5-4b");
    expect(form.kind).toBe("cmd");
    expect(form.cmd).toBe("mlx_vlm.server --model mlx-community/Qwen3.5-4B-4bit --port {port}");
    expect(form.tags).toBe("chat, image");
    expect(validateEntry(form, [], REMOTE)).toEqual([]);
    expect(entryFromForm(form)).toEqual(entry);
    const onOllama: ModelEntry = { task: "text-generation", provider: "ollama", upstream_model: "qwen3.5:4b" };
    expect(entryFromForm(entryForm(onOllama, "qwen"))).toEqual(onOllama);
  });

  it("drops what the backend's kind does not take", () => {
    const form = { ...entryForm(entry, "m"), kind: "url" as const, url: "http://gpu:8000" };
    expect(entryFromForm(form)).toEqual({
      task: "vision-language", description: "Qwen3.5 4B", tags: ["chat", "image"], url: "http://gpu:8000", memory_gb: 3.5,
      extra: { chat_template_kwargs: { enable_thinking: false } },
    });
  });

  it("starts a new entry on the first provider", () => {
    expect(emptyEntry("ollama")).toMatchObject({ kind: "provider", provider: "ollama" });
    expect(emptyEntry().kind).toBe("url");
  });

  it("says what stops it being saved", () => {
    const form = { ...entryForm(entry, "bad id"), cmd: "a 'b", extra: "[1]" };
    form.max_concurrency = "0.5"; // the schema's to refuse: the server says so
    expect(validateEntry(form, [], REMOTE)).toEqual([
      "The model ID is letters, digits and ._:/@+-, up to 200",
      "The command has an unclosed '",
      "Extra fields are a JSON object",
    ]);
    expect(validateEntry({ ...emptyEntry("nope"), model_id: "m" }, ["ollama"], REMOTE)).toEqual(["There is no provider named nope"]);
  });

  it("keeps a hub backend's load settings, and only a hub backend's", () => {
    const hub: ModelEntry = { task: "rerank", hub: "BAAI/bge-reranker-v2-m3", revision: "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e", max_length: 512 };
    const form = entryForm(hub, "bge-rerank");
    expect(validateEntry(form, [], REMOTE)).toEqual([]);
    expect(entryFromForm(form)).toEqual(hub);
    // Another kind drops them.
    expect(entryFromForm({ ...form, kind: "url", url: "http://gpu:8000" })).toEqual({ task: "rerank", url: "http://gpu:8000" });
    expect(validateEntry({ ...form, hub: " " }, [], REMOTE)).toEqual(["Give the Hub model ID"]);
  });

  it("gives a task no server elsewhere answers only an in-process backend", () => {
    const remote = ["text-generation", "embedding"];
    const form = entryForm({ task: "text-classification", url: "http://gpu:8000" }, "intent");
    expect(validateEntry(form, [], remote)).toEqual(["text-classification runs in this process, so make it in-process (Hub) or the same as a model"]);
    expect(validateEntry({ ...form, task: "embedding" }, [], remote)).toEqual([]);
    expect(validateEntry(entryForm({ task: "text-classification", hub: "trained:ab12cd34" }, "intent"), [], remote)).toEqual([]);
  });
});

describe("an engine backend", () => {
  const onEngine: ModelEntry = {
    task: "vision-language",
    engine: "llama.cpp",
    args: { model: "~/models/ocr.gguf", ctx: 16384 },
  };

  it("round-trips, giving only the fields filled in", () => {
    const form = entryForm(onEngine, "ocr");
    expect(form.kind).toBe("engine");
    expect(entryFromForm(form)).toEqual(onEngine);
    expect(entryFromForm({ ...form, args: { model: " ~/models/ocr.gguf ", mmproj: "", ctx: 16384 } })).toEqual(onEngine);
    expect(entryFromForm({ ...form, args: {} })).toEqual({ task: "vision-language", engine: "llama.cpp" });
    expect(backendLabel(onEngine)).toBe("llama.cpp");
  });

  it("names an engine the file sets up", () => {
    const form = entryForm(onEngine, "ocr");
    expect(validateEntry(form, [], REMOTE, ["llama.cpp"])).toEqual([]);
    expect(validateEntry(form, [], REMOTE, ["vllm"])).toEqual(["There is no engine named llama.cpp"]);
    expect(validateEntry({ ...form, engine: "" }, [], REMOTE, ["llama.cpp"])).toEqual(["Pick an engine"]);
  });
});

describe("a name for another model", () => {
  const ocr: ModelEntry = { task: "vision-language", same: "qwen3-vl-4b", defaults: { text: "OCR:" } };

  it("round-trips, setting nothing of how the model runs", () => {
    const form = entryForm(ocr, "ocr");
    expect(form.kind).toBe("same");
    expect(entryFromForm(form)).toEqual(ocr);
    expect(entryFromForm({ ...form, same: " qwen3-vl-4b ", memory_gb: "4", upstream_model: "x", extra: '{"a": 1}' })).toEqual(ocr);
    expect(backendLabel(ocr)).toBe("same as qwen3-vl-4b");
  });

  it("names the model, for any task, with defaults that are a JSON object", () => {
    const form = entryForm({ task: "text-classification", same: "trained:ab12cd34" }, "intent");
    expect(validateEntry(form, [], ["text-generation"])).toEqual([]);
    expect(validateEntry({ ...form, same: "" }, [], ["text-generation"])).toEqual(["Name the model it is another name for"]);
    expect(validateEntry({ ...form, same: "intent" }, [], ["text-generation"])).toEqual(["It cannot be another name for itself"]);
    expect(validateEntry({ ...form, defaults: "[1]" }, [], ["text-generation"])).toHaveLength(1);
    // Defaults go with any backend.
    expect(entryFromForm({ ...entryForm(entry, "m"), defaults: '{"text": "hi"}' }).defaults).toEqual({ text: "hi" });
  });
});

describe("the provider's name", () => {
  it("is lower case letters, digits, _ and -", () => {
    expect(providerNameProblem("ollama")).toBe("");
    expect(providerNameProblem("lm-studio_2")).toBe("");
    expect(providerNameProblem("LM Studio")).toMatch(/lower case/);
    expect(providerNameProblem("")).toMatch(/lower case/);
  });
});

describe("the provider presets", () => {
  it("each have a name the API takes, their own, and a base URL without /v1", () => {
    const names = PROVIDER_PRESETS.map(([, name]) => name);
    expect(names.map(providerNameProblem).filter(Boolean)).toEqual([]);
    expect(new Set(names).size).toBe(names.length);
    // The client adds /v1/... to the URL itself.
    for (const [, , settings] of PROVIDER_PRESETS) expect(settings.url).toMatch(/^http:\/\/127\.0\.0\.1:\d+$/);
  });

  it("ask only Ollama to unload a model, the one server that understands it", () => {
    expect(PROVIDER_PRESETS.filter(([, , s]) => s.on_evict === "unload").map(([, name]) => name)).toEqual(["ollama"]);
  });
});

describe("the hosted provider presets", () => {
  it("have names of their own and send their key over https, to a URL without /v1", () => {
    const names = [...PROVIDER_PRESETS, ...HOSTED_PROVIDER_PRESETS].map(([, name]) => name);
    expect(names.map(providerNameProblem).filter(Boolean)).toEqual([]);
    expect(new Set(names).size).toBe(names.length);
    for (const [, , settings] of HOSTED_PROVIDER_PRESETS) {
      expect(settings.url).toMatch(/^https:\/\//);
      expect(settings.url).not.toMatch(/\/v1\/?$/);
    }
  });
});

describe("labels", () => {
  it("name a backend in a few words", () => {
    const task = "text-generation";
    expect([{ task, provider: "ollama" }, entry, { task, hub: "Qwen/Qwen3.5-4B" }, { task, url: "http://gpu-box:8000" }].map(backendLabel)).toEqual([
      "ollama", "mlx_vlm.server", "in-process Qwen/Qwen3.5-4B", "gpu-box:8000",
    ]);
  });
});
