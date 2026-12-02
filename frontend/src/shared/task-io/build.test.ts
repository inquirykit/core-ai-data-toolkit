import { describe, expect, it } from "vitest";
import {
  entitySegments,
  forecastInput,
  forecastStart,
  answerSpan,
  clockTime,
  cosine,
  decisionInput,
  decisionSummary,
  defaultGeneration,
  embeddingInput,
  imageProblem,
  questionAnsweringInput,
  rankedScores,
  similarityMatrix,
  tabularFields,
  tabularInput,
  tabularValues,
  speechInput,
  textGenerationInput,
  visionInput,
  zeroShotInput,
  type DraftQuestion,
} from "./build";
import type { JSONSchema, TaskLimits } from "./schema";

const limits: TaskLimits = {
  max_input_chars: 20,
  max_generation_length: 1024,
  max_media_bytes: 1000,
  max_media_parts: 8,
  max_audio_bytes: 100,
  max_embedding_inputs: 3,
};
const schema: JSONSchema = {
  properties: {
    max_length: { anyOf: [{ type: "integer", minimum: 1, maximum: 1024 }, { type: "null" }] },
    temperature: { type: "number", exclusiveMinimum: 0, maximum: 5, default: 0.7 },
    top_p: { type: "number", exclusiveMinimum: 0, maximum: 1, default: 0.9 },
    do_sample: { type: "boolean", default: true },
  },
};
const settings = defaultGeneration(schema);

describe("generation inputs", () => {
  it("send the prompt with checked settings", () => {
    expect(settings).toEqual({ maxLength: "128", temperature: "0.7", topP: "0.9", sample: true });
    expect(textGenerationInput("Hi", settings, schema, limits)).toEqual({
      input: { text: "Hi", max_length: 128, temperature: 0.7, top_p: 0.9, do_sample: true },
      problem: "",
    });
    expect(textGenerationInput("", settings, schema, limits).problem).toMatch(/empty/);
    expect(textGenerationInput("x".repeat(21), settings, schema, limits).problem).toMatch(/longer than 20/);
    expect(textGenerationInput("Hi", { ...settings, maxLength: "5000" }, schema, limits).problem).toMatch(/at most 1024/);
  });

  it("leave sampling settings out when not sampling, and max tokens out when empty", () => {
    const greedy = { ...settings, sample: false, temperature: "", maxLength: "" };
    expect(textGenerationInput("Hi", greedy, schema, limits).input).toEqual({ text: "Hi", do_sample: false });
  });

  it("put an image in a chat part", () => {
    const built = visionInput("What is it?", "data:image/png;base64,AAAA", settings, schema, limits);
    expect(built.input).toMatchObject({
      text: "What is it?",
      messages: [{ role: "user", content: [{ type: "text", text: "What is it?" }, { type: "image_url", image_url: { url: "data:image/png;base64,AAAA" } }] }],
    });
    expect(visionInput("Hi", null, settings, schema, limits).input).not.toHaveProperty("messages");
  });
});

describe("other inputs", () => {
  it("embed one text per line", () => {
    expect(embeddingInput("a\n\n b \n", limits).input).toEqual({ texts: ["a", "b"] });
    expect(embeddingInput("a\nb\nc\nd", limits).problem).toMatch(/At most 3/);
    expect(embeddingInput(" \n", limits).problem).toMatch(/at least one/);
  });

  it("name the labels comma-separated, each once, at most as many as the schema allows", () => {
    const schema: JSONSchema = { properties: { labels: { type: "array", maxItems: 2 } } };
    expect(zeroShotInput("Goal!", " sports, ,politics, sports ", true, schema, limits).input).toEqual({
      text: "Goal!",
      labels: ["sports", "politics"],
      multi_label: true,
    });
    expect(zeroShotInput("Goal!", "a, b, c", false, schema, limits).problem).toMatch(/At most 2 labels/);
    expect(zeroShotInput("Goal!", " , ", false, schema, limits).problem).toMatch(/at least one label/);
    expect(zeroShotInput(" ", "a", false, schema, limits).problem).toMatch(/text is empty/);
  });

  it("check the question and the context", () => {
    expect(questionAnsweringInput("Who?", "Bob did.", limits).input).toEqual({ question: "Who?", context: "Bob did." });
    expect(questionAnsweringInput("Who?", "", limits).problem).toMatch(/context is empty/);
  });

  it("send audio as base64 with its name", () => {
    const audio = { name: "a.wav", url: "data:audio/wav;base64,UklG", bytes: 50 };
    expect(speechInput(audio, " en ", "", limits).input).toEqual({ audio: "UklG", filename: "a.wav", language: "en" });
    expect(speechInput({ ...audio, bytes: 500 }, "", "", limits).problem).toMatch(/larger than 100 B/);
    expect(speechInput(null, "", "", limits).problem).toMatch(/Choose/);
    expect(speechInput(audio, "", "", limits, true).input).toEqual({ audio: "UklG", filename: "a.wav", timestamps: true });
  });

  it("check image type and size", () => {
    expect(imageProblem({ type: "image/png", size: 10 }, ["png", "jpeg"], 1000)).toBe("");
    expect(imageProblem({ type: "image/gif", size: 10 }, ["png", "jpeg"], 1000)).toMatch(/PNG, JPEG/);
    expect(imageProblem({ type: "image/png", size: 5000 }, ["png"], 1000)).toMatch(/larger than 5 KB|larger than 1000 B/);
  });
});

describe("decisions", () => {
  const q = (extra: Partial<DraftQuestion>): DraftQuestion => ({ name: "q", type: "choice", instructions: "", options: "a\nb", ...extra });

  it("turn drafts into questions", () => {
    const built = decisionInput("state", null, [
      q({ name: "team" }),
      q({ name: "urgent", type: "noul", instructions: "Is it urgent?" }),
      q({ name: "level", type: "score", options: "low\nhigh" }),
    ], limits);
    expect(built.problem).toBe("");
    expect(built.input).toEqual({
      state: "state",
      questions: {
        team: { type: "choice", instructions: "", criteria: { a: null, b: null } },
        urgent: { type: "noul", instructions: "Is it urgent?", criteria: null },
        level: { type: "score", instructions: "", criteria: ["low", "high"] },
      },
    });
  });

  it("send an image in place of the state", () => {
    const image = { name: "x.png", url: "data:image/png;base64,QUJD", bytes: 3 };
    expect(decisionInput("", image, [q({})], limits).input).toEqual({ image: "QUJD", questions: { q: { type: "choice", instructions: "", criteria: { a: null, b: null } } } });
  });

  it("say what a draft is missing", () => {
    expect(decisionInput("s", null, [], limits).problem).toMatch(/Add a question/);
    expect(decisionInput("s", null, [q({ name: "" })], limits).problem).toMatch(/needs a name/);
    expect(decisionInput("s", null, [q({}), q({})], limits).problem).toMatch(/Two questions/);
    expect(decisionInput("s", null, [q({ type: "noul" })], limits).problem).toMatch(/needs instructions/);
    expect(decisionInput("s", null, [q({ options: "" })], limits).problem).toMatch(/needs options/);
    expect(decisionInput("s", null, [q({ type: "score", options: Array(11).fill("x").join("\n") })], limits).problem).toMatch(/1 to 10/);
    expect(decisionInput("", null, [q({})], limits).problem).toMatch(/state is empty/);
  });

  it("read answers for display", () => {
    expect(decisionSummary({ choice: "b", probabilities: { a: 0.2, b: 0.8 }, prediction_set: ["b", "a"] })).toEqual({
      headline: "b",
      probs: [["b", 0.8], ["a", 0.2]],
      flags: ["could be any of: b, a"],
    });
    expect(decisionSummary({ noul: 0.25, abstain: true })).toEqual({
      headline: "no",
      probs: [["no", 0.75], ["yes", 0.25]],
      flags: ["abstains: not confident enough to answer"],
    });
    const score = decisionSummary({ score: 1.234, legend: { "0": "low", "1": "high" }, probabilities: { "0": 0.3, "1": 0.7 } });
    expect(score.headline).toBe("score 1.23");
    expect(score.probs).toEqual([["high", 0.7], ["low", 0.3]]);
  });
});

describe("output maths", () => {
  it("ranks scores", () => {
    expect(rankedScores({ NEG: 0.1, POS: 0.9 })).toEqual([["POS", 0.9], ["NEG", 0.1]]);
  });

  it("finds the answer in the context", () => {
    expect(answerSpan("Paris is the capital.", "paris")).toEqual(["", "Paris", " is the capital."]);
    expect(answerSpan("Paris", "Rome")).toBeNull();
  });

  it("compares vectors", () => {
    expect(cosine([1, 0], [0, 1])).toBe(0);
    expect(cosine([1, 1], [2, 2])).toBeCloseTo(1);
    expect(cosine([0, 0], [1, 1])).toBe(0);
    expect(similarityMatrix([[1, 0], [0, 1]])).toEqual([[1, 0], [0, 1]]);
  });

  it("writes a segment's time as a clock", () => {
    expect(clockTime(0)).toBe("0:00.0");
    expect(clockTime(61.54)).toBe("1:01.5");
    expect(clockTime(3725.004)).toBe("1:02:05.0");
    expect(clockTime(59.96)).toBe("1:00.0");
  });
});

describe("tabular prediction", () => {
  const fields = tabularFields({ age: "int", income: "float", city: "object" });

  it("types each field by the column it was trained on", () => {
    expect(fields).toEqual([{ name: "age", kind: "number" }, { name: "income", kind: "number" }, { name: "city", kind: "text" }]);
  });

  it("sends a true/false column as a boolean, which is all AutoGluon reads right", () => {
    const vip = tabularFields({ vip: "bool" });
    expect(vip).toEqual([{ name: "vip", kind: "bool" }]);
    expect(tabularInput(vip, tabularValues({ vip: true }), false).input).toEqual({ rows: [{ vip: true }], probabilities: false });
    expect(tabularInput(vip, { vip: "False" }, false).input).toEqual({ rows: [{ vip: false }], probabilities: false });
    expect(tabularInput(vip, { vip: "yes" }, false).problem).toBe("vip is true or false.");
  });

  it("sends one row, numbers as numbers and empty fields as missing", () => {
    expect(tabularInput(fields, { age: " 42 ", income: "", city: "oslo" }, true)).toEqual({
      input: { rows: [{ age: 42, income: null, city: "oslo" }], probabilities: true },
      problem: "",
    });
    expect(tabularInput(fields, { age: "forty" }, false)).toEqual({ input: null, problem: "age is a number." });
  });

  it("fills the fields from a training row", () => {
    expect(tabularValues({ age: 70, income: null, city: "oslo" })).toEqual({ age: "70", income: "", city: "oslo" });
  });
});

describe("forecastStart and forecastInput", () => {
  const report = { target: "sold", series: [{ id: "A", history: [{ t: "2026-01-01T00:00:00", y: 3 }] }] };

  it("starts from the predictor's own history, in its columns", () => {
    expect(forecastStart({ id_column: "store", timestamp_column: "day" }, report)).toEqual({ rows: [{ store: "A", day: "2026-01-01T00:00:00", sold: 3 }] });
    expect(forecastStart({}, { ...report, series: [{ id: null, history: report.series[0].history }] })).toEqual({ rows: [{ timestamp: "2026-01-01T00:00:00", sold: 3 }] });
    expect(forecastStart(undefined, report)).toEqual({ rows: [] });
  });

  it("needs rows of history", () => {
    expect(forecastInput('{"rows": [{"t": 1}]}')).toEqual({ input: { rows: [{ t: 1 }] }, problem: "" });
    expect(forecastInput('{"rows": []}').problem).toMatch(/history/);
    expect(forecastInput("{").problem).toMatch(/JSON/);
  });
});

describe("entitySegments", () => {
  const e = (start: number, end: number, label = "PER") => ({ label, text: "", start, end, score: 1 });

  it("cuts the text at its entities, in order", () => {
    expect(entitySegments("Anna met Bo.", [e(9, 11), e(0, 4)]).map((s) => [s.text, s.entity?.start ?? null])).toEqual([
      ["Anna", 0],
      [" met ", null],
      ["Bo", 9],
      [".", null],
    ]);
  });

  it("counts code points, as the server does", () => {
    expect(entitySegments("😀😀 Anna", [e(3, 7)]).map((s) => s.text)).toEqual(["😀😀 ", "Anna"]);
  });

  it("leaves out an entity that overlaps one before it or falls outside the text", () => {
    expect(entitySegments("Anna", [e(0, 4), e(2, 4), e(3, 9)]).map((s) => s.text)).toEqual(["Anna"]);
  });
});
