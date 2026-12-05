import { describe, expect, it } from "vitest";
import {
  entitiesOf,
  entityReference,
  selectedSpan,
  toCodePoints,
  withSpan,
  compareHref,
  evalsFromHash,
  evalsHref,
  fmtMean,
  fmtScore,
  fmtShare,
  inputPreview,
  labelForKey,
  matchingLabel,
  parseConfidence,
  parseLabels,
  parseTestShare,
  splitText,
  suggestionOf,
  metricLabel,
  outputPreview,
  parseObject,
  parseReference,
  runProgress,
  scoreTone,
  textOf,
  thresholdBody,
  thresholdText,
  trainingSchema,
} from "./evals";
import type { Run } from "./evals";

describe("hashes", () => {
  it("reads the evals location", () => {
    expect(evalsFromHash("#/evals")).toEqual({ dataset: null, run: null, compare: null });
    expect(evalsFromHash("#/evals/d1")).toEqual({ dataset: "d1", run: null, compare: null });
    expect(evalsFromHash("#/evals/d1/runs/r1")).toEqual({ dataset: "d1", run: "r1", compare: null });
    expect(evalsFromHash("#/evals/d1/compare/r1/r2")).toEqual({ dataset: "d1", run: null, compare: ["r1", "r2"] });
    expect(evalsFromHash("#/evals/d1/compare/r1")).toEqual({ dataset: "d1", run: null, compare: null });
    expect(evalsFromHash("#/traces/x")).toEqual({ dataset: null, run: null, compare: null });
  });

  it("writes them back", () => {
    expect(evalsHref()).toBe("#/evals");
    expect(evalsFromHash(evalsHref("d 1", "r/1"))).toEqual({ dataset: "d 1", run: "r/1", compare: null });
    expect(evalsFromHash(compareHref("d", "a", "b")).compare).toEqual(["a", "b"]);
  });
});

describe("previews", () => {
  it("find the prompt and the answer", () => {
    expect(inputPreview({ messages: [{ role: "system", content: "be brief" }, { role: "user", content: "hello" }] })).toBe("hello");
    expect(inputPreview({ text: "a prompt", temperature: 0.7 })).toBe("a prompt");
    expect(inputPreview({ texts: ["a", "b"], embedding: [1, 2] })).toBe("a b");
    expect(textOf({ $media: { kind: "bytes" } })).toBe("");
    expect(outputPreview({ text: "the answer", tool_calls: null })).toBe("the answer");
    expect(outputPreview({ results: [1] })).toBe('{"results":[1]}');
    expect(outputPreview(null)).toBe("");
    expect(inputPreview({ text: "x".repeat(500) }, 10)).toHaveLength(10);
  });
});

describe("scores", () => {
  it("read as shares, judge marks or verdicts", () => {
    expect(fmtScore(null, "exact_match")).toBe("–");
    expect(fmtScore(0.666, "exact_match")).toBe("67%");
    expect(fmtScore(0.75, "judge", "pass")).toBe("75%");
    expect(fmtScore(1, "judge_vs_abc", "win")).toBe("win");
    expect(fmtMean({ count: 3, scored: 2, mean: 0.75 }, "judge")).toBe("75%");
    expect(fmtMean({ count: 3, scored: 3, mean: 0.5, wins: 1, ties: 1, losses: 1 }, "judge_vs_x")).toBe("1W 1T 1L");
    expect(fmtMean({ count: 3, scored: 3, mean: 0.5 }, "contains")).toBe("50%");
    expect(fmtMean(undefined, "contains")).toBe("–");
    expect([scoreTone(0.9), scoreTone(0.6), scoreTone(0.1), scoreTone(null)]).toEqual(["good", "warning", "critical", null]);
    // A word error rate reads the other way round.
    expect([scoreTone(0.05, true), scoreTone(0.4, true), scoreTone(1.3, true)]).toEqual(["good", "warning", "critical"]);
    expect([fmtShare(0.666), fmtShare(null)]).toEqual(["67%", "–"]);
    expect(metricLabel("exact_match")).toBe("exact match");
    expect(metricLabel("judge_vs_r2", [{ id: "r2", name: "wordy" }])).toBe("vs wordy");
    expect(metricLabel("judge_vs_abcdefghijk")).toBe("vs abcdefgh");
  });

  it("describes what a run is doing", () => {
    const run = { status: "succeeded", activity: null } as unknown as Run;
    expect(runProgress(run)).toBe("Succeeded");
    expect(runProgress({ ...run, status: "running", activity: { kind: "running", done: 3, total: 10 } })).toBe("Running 3/10");
    expect(runProgress({ ...run, activity: { kind: "judging", done: 2, total: 10 } })).toBe("Judging 2/10");
    expect(runProgress({ ...run, judge_error: "boom" })).toBe("Judging failed: boom");
    expect(runProgress({ ...run, judge_stopped: "judged 2 of 4 items" })).toBe("Judging cancelled: judged 2 of 4 items");
    // Judged again, it says how far, not why the last one failed.
    expect(runProgress({ ...run, judge_error: null, activity: { kind: "judging", done: 1, total: 10 } })).toBe("Judging 1/10");
    expect(runProgress({ ...run, status: "queued", activity: { kind: "queued" } })).toBe("Queued");
  });
});

describe("forms", () => {
  it("take JSON objects and references", () => {
    expect(parseObject('{"text": "hi"}')).toEqual({ ok: true, value: { text: "hi" } });
    expect(parseObject("")).toEqual({ ok: false, error: "The input is required" });
    expect(parseObject("[1]").ok).toBe(false);
    expect(parseObject("{oops", "Params")).toMatchObject({ ok: false, error: expect.stringContaining("Params is not valid JSON") });
    expect(parseReference("")).toBeNull();
    expect(parseReference("Paris")).toBe("Paris");
    expect(parseReference('{"text": "Paris"}')).toEqual({ text: "Paris" });
    expect(parseReference("{not json")).toBe("{not json");
  });
});

describe("labeling", () => {
  it("reads label choices typed as a list", () => {
    expect(parseLabels(" positive, negative\nneutral,, positive ")).toEqual(["positive", "negative", "neutral"]);
    expect(parseLabels("")).toEqual([]);
  });

  it("reads what a suggestion proposes", () => {
    expect(suggestionOf({ label: "POSITIVE", confidence: 0.9, scores: {} })).toEqual({ label: "POSITIVE", confidence: 0.9, text: "POSITIVE" });
    expect(suggestionOf({ text: "a transcript" })).toEqual({ label: null, confidence: null, text: "a transcript" });
    expect(suggestionOf(null)).toBeNull();
    expect(matchingLabel(suggestionOf({ label: "POSITIVE" }), ["negative", "positive"])).toBe("positive");
    expect(matchingLabel(suggestionOf({ label: "other" }), ["negative", "positive"])).toBeNull();
  });

  it("picks a choice by its number key", () => {
    expect(labelForKey("2", ["a", "b"])).toBe("b");
    expect([labelForKey("3", ["a", "b"]), labelForKey("0", ["a"]), labelForKey("x", ["a"])]).toEqual([null, null, null]);
  });
});

describe("entities", () => {
  it("reads an output's or a reference's entities, in order", () => {
    const output = { entities: [{ label: "LOC", text: "Paris", start: 13, end: 18, score: 0.9 }, { label: "PER", start: 0, end: 3 }, { label: "X", start: 4, end: 4 }] };
    expect(entitiesOf(output)).toEqual([{ label: "PER", start: 0, end: 3 }, { label: "LOC", start: 13, end: 18 }]);
    expect(entitiesOf({ label: "positive" })).toBeNull();
    expect(entitiesOf("PER")).toBeNull();
    expect(entitiesOf({ entities: [] })).toEqual([]);
  });

  it("counts places in code points, as the API does, where the page counts UTF-16 units", () => {
    const text = "😀 Ada";
    expect(toCodePoints(text, 3)).toBe(2);
    // A selection of " Ada" (units 2 to 6) is Ada, at code points 2 to 5.
    expect(selectedSpan(text, 6, 2)).toEqual({ start: 2, end: 5 });
    expect(selectedSpan(text, 2, 3)).toBeNull();
  });

  it("adds an entity in place of those it overlaps, and saves each with its text", () => {
    const spans = [{ label: "PER", start: 0, end: 3 }, { label: "LOC", start: 13, end: 18 }];
    expect(withSpan(spans, { label: "ORG", start: 2, end: 8 })).toEqual([{ label: "ORG", start: 2, end: 8 }, { label: "LOC", start: 13, end: 18 }]);
    const text = "Ada lives in Paris";
    expect(entityReference(text, spans)).toEqual({
      entities: [{ label: "PER", start: 0, end: 3, text: "Ada" }, { label: "LOC", start: 13, end: 18, text: "Paris" }],
    });
  });
});

describe("training", () => {
  it("leaves out the params the training file fills in", () => {
    const schema = { type: "object", properties: { train_file: {}, text_column: {}, label_column: {}, epochs: {} }, required: ["train_file", "epochs"] };
    expect(trainingSchema(schema)).toEqual({ type: "object", properties: { epochs: {} }, required: ["epochs"] });
  });
});

describe("threshold", () => {
  it("reads the run form's fields", () => {
    expect(thresholdBody("", "0.9")).toBeNull();
    expect(thresholdBody("accuracy", "0.9")).toEqual({ metric: "accuracy", value: 0.9 });
    expect(thresholdBody("accuracy", " ")).toMatch(/Give the value/);
  });

  it("says what a run measured against it, the other way round where less is better", () => {
    const run = { threshold: { metric: "accuracy" as const, value: 0.9 }, measured: 0.934, failed: 0, passed: true };
    expect(thresholdText(run)).toBe("accuracy 93% ≥ 90%");
    expect(thresholdText({ ...run, measured: null, passed: null })).toBe("accuracy ≥ 90%");
    expect(thresholdText({ ...run, threshold: { metric: "wer", value: 0.2 }, measured: 0.25, failed: 2, passed: false })).toBe("wer 25% ≤ 20%, 2 failed");
    expect(thresholdText({ ...run, threshold: null })).toBe("");
  });
});

describe("split", () => {
  it("reads a test share as a percentage and says the split in words", () => {
    expect(parseTestShare("25")).toBe(0.25);
    expect(parseTestShare("12.5")).toBe(0.125);
    expect(parseTestShare(" ")).toBe(0);
    expect(parseTestShare("60")).toMatch(/0 to 50/);
    expect(parseTestShare("x")).toMatch(/0 to 50/);
    expect(splitText({ test_share: 0.25, test_examples: 15 })).toBe("25% held out for testing (15 examples)");
    expect(splitText({ test_share: 0, test_examples: 0 })).toBe("");
  });

  it("reads the least confidence a bulk accept takes", () => {
    expect(parseConfidence("")).toBeNull();
    expect(parseConfidence("0.9")).toBe(0.9);
    expect(parseConfidence("1.5")).toMatch(/0 to 1/);
  });
});
