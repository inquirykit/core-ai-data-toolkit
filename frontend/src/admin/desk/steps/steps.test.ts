import { describe, expect, it } from "vitest";
import { NOWHERE } from "../route/rules";
import { EMPTY, session, type Making } from "../session";
import { cardActions, copyable, copyActions } from "./card";
import { runOrder } from "./order";
import { missing, stepOf, STEPS, stepsFor } from "./steps";

const actions = (...inputs: Parameters<typeof stepsFor>[0]) => stepsFor(inputs).map((s) => s.action);

describe("the steps", () => {
  it("names each once, and asks a model of something only when it runs one", () => {
    expect(new Set(STEPS.map((s) => s.action)).size).toBe(STEPS.length);
    for (const s of STEPS) if (s.prompt) expect(s.tasks([s.takes[0]]), s.action).not.toEqual([]);
  });

  it("offers those that take every card", () => {
    expect(actions("image")).toEqual(["read", "describe", "summarize", "ask"]);
    expect(actions("audio")).toEqual(["transcribe"]);
    expect(actions("image", "text-card")).toEqual(["summarize", "ask"]);
    expect(actions("archive")).toEqual([]);
    expect(actions()).toEqual([]);
  });

  it("sends words to a text model, and an image among them to one that sees", () => {
    expect(stepOf("ask")!.tasks(["text-card"])).toEqual(["text-generation", "vision-language"]);
    expect(stepOf("ask")!.tasks(["text-card", "image"])).toEqual(["vision-language"]);
  });

  it("says what is missing before a step can run", () => {
    expect(missing(stepOf("read")!, [], "m", "p")).toBe("Join a card to it first");
    expect(missing(stepOf("read")!, ["image"], "", "p")).toBe("Choose a model");
    expect(missing(stepOf("ask")!, ["text"], "m", " ")).toBe("Write your question");
    expect(missing(stepOf("words")!, ["document"], "", "")).toBeNull();
    expect(missing(stepOf("words")!, ["image"], "", "")).toContain("cannot read");
  });
});

describe("the order to run in", () => {
  const card = (stale: boolean, ...sources: string[]): Making => ({ step: { action: "ask", model: "", prompt: "" }, stale, sources });
  it("runs what is out of date before what is made from it, each once, and leaves the rest", () => {
    const making = new Map([["b", card(true, "a")], ["c", card(false, "a")], ["d", card(true, "b", "c")], ["e", card(false, "b", "d")]]);
    expect(runOrder(making, "e")).toEqual(["b", "d", "e"]);
    expect(runOrder(making, "c")).toEqual(["c"]);
    // One still running is up to date already, and is waited for.
    expect(runOrder(new Map([["b", card(false, "a")], ["d", card(true, "b")]]), "d", (id) => id === "b")).toEqual(["b", "d"]);
  });
});

describe("what was changed by hand", () => {
  it("is read as it is by what is made from it, and written over only when it is run itself", () => {
    const step = { action: "ask", model: "", prompt: "" };
    const making = new Map<string, Making>([["ocr", { step, stale: true, sources: ["scan"], edited: true }], ["sum", { step, stale: true, sources: ["ocr"] }]]);
    expect(runOrder(making, "sum")).toEqual(["sum"]);
    expect(runOrder(making, "ocr")).toEqual(["ocr"]);
    expect(runOrder(making, "sum", (id) => id === "ocr")).toEqual(["ocr", "sum"]);
  });
});

describe("a card duplicated", () => {
  const making = { step: { action: "ask", model: "m", prompt: "When?" }, sources: ["t"], stale: false };
  const s = [
    { type: "write" as const, card: { id: "t", kind: "text" as const, name: "report 2024.txt", text: "warm light" }, at: { x: 0, y: 0 } },
    { type: "write" as const, card: { id: "a", kind: "text" as const, name: "report answer.txt", text: "In May" }, at: { x: 400, y: 0 }, making },
  ].reduce(session, EMPTY);
  const copy = (from: string, to: string, of = s) => copyActions(of, from, new Map([[from, to]]), { x: 0, y: 400 }).reduce(session, of);

  it("asks the same of the same cards, not run yet, under a name of its own", () => {
    const two = copy("a", "b");
    expect(two.making.get("b")).toEqual({ ...making, stale: true });
    expect(two.texts[2]).toMatchObject({ name: "report 2024 answer.txt", text: "" });
    expect(copy("b", "c", two).texts[3].name).toBe("report 2024 answer 2.txt");
    expect(copy("c", "d", copy("b", "c", two)).texts[4].name).toBe("report 2024 answer 3.txt");
  });

  it("is made from the copies of what is copied with it, in the same order", () => {
    const step = { action: "ask", model: "m", prompt: "" };
    const of = [
      { type: "write" as const, card: { id: "x", kind: "text" as const, name: "x.txt", text: "x" }, at: { x: 0, y: 900 } },
      { type: "write" as const, card: { id: "z", kind: "text" as const, name: "z.txt", text: "z" }, at: { x: 800, y: 0 }, making: { step, sources: ["a", "x"], stale: false } },
    ].reduce(session, s);
    const to = new Map([["z", "z2"], ["a", "a2"]]);
    const all = ["z", "a"].reduce((now, id) => copyActions(now, id, to, { x: 0, y: 400 }).reduce(session, now), of);
    expect([all.making.get("z2")?.sources, all.making.get("a2")?.sources]).toEqual([["a2", "x"], ["t"]]);
    expect(all.texts.find((t) => t.id === "z2")?.name).toBe("report answer answer.txt");
  });

  it("has a name the service takes", () => {
    const long = session(s, { type: "rename", names: [["t", `${"n".repeat(251)}.txt`]] });
    expect(copy("t", "u", long).texts[2].name).toBe(`${"n".repeat(249)} 2.txt`);
  });

  it("has a text's words, and is none of a file dropped", () => {
    expect(copy("t", "u").texts[2]).toMatchObject({ name: "report 2024 2.txt", text: "warm light" });
    expect([copyable(s, "t"), copyable(s, "a"), copyable(s, "scan")]).toEqual([true, true, false]);
  });
});

describe("the card a step makes", () => {
  it("is a text, or the file the step will give, kept on the desk until it has a place", () => {
    const s = session(EMPTY, { type: "write", card: { id: "t", kind: "text", name: "dunes.txt", text: "warm light" }, at: { x: 0, y: 0 } });
    const put = (action: string) => cardActions(s, "n", stepOf(action)!, { step: { action, model: "", prompt: "" }, sources: ["t"], stale: true }, { x: 400, y: 0 }).reduce(session, s);
    expect(put("summarize").texts[1]).toMatchObject({ id: "n", name: "dunes summary.txt", text: "" });
    const image = put("image");
    expect(image.files[0]).toMatchObject({ name: "dunes image.png", group: "image", kind: "PNG image", away: "gone" });
    expect([image.making.get("n")?.sources, image.chosen.get("n")]).toEqual([["t"], NOWHERE]);
  });
});
