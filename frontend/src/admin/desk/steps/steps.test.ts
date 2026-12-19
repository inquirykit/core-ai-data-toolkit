import { describe, expect, it } from "vitest";
import { NOWHERE } from "../route/rules";
import { EMPTY, session, type Making } from "../session";
import { cardActions } from "./card";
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
