import { describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../../../shared/api";
import type { Dropped } from "../read/sniff";
import { answer, extract, shares, transcript, type Running } from "./run";

const run = vi.hoisted(() => vi.fn());
vi.mock("../shrink/queue", () => ({ shrinkQueue: () => ({ run, stop: vi.fn() }) }));

/** A step's run against a service that answers ``reply``, and what it was sent. */
function running(reply: unknown, over: Partial<Running>): { r: Running; post: ReturnType<typeof vi.fn> } {
  const post = vi.fn().mockResolvedValue(reply);
  const limits = { max_input_chars: 100, max_generation_length: 50, max_audio_bytes: 10 };
  return { post, r: { client: { post } as unknown as ApiClient, id: "c", sources: [], model: "m", prompt: "Summarize this.", limits, signal: new AbortController().signal, ...over } };
}
const REPLY = { choices: [{ message: { content: "Short." }, finish_reason: "stop" }] };
const asked = (post: ReturnType<typeof vi.fn>): string => post.mock.calls[0][1].body.messages[0].content;

describe("how much of each text is read", () => {
  it("gives the short ones whole and the long ones the same", () => {
    expect(shares([10, 500, 300], 110)).toEqual([10, 50, 50]);
    expect(shares([10, 20], 100)).toEqual([10, 20]);
    expect(shares([], 100)).toEqual([]);
  });
});

describe("asking a model", () => {
  it("keeps what is asked and the start of a text too long for the service, and says so", async () => {
    const { r, post } = running(REPLY, { sources: [{ id: "l", name: "long.txt", text: `START ${"x".repeat(500)}` }] });
    const made = await answer(r);
    expect(asked(post)).toMatch(/^Summarize this\.\n\nSTART x+$/);
    expect(asked(post).length).toBeLessThanOrEqual(100 - "User: \nAssistant:".length);
    expect(made).toMatchObject({ text: "Short.", note: expect.stringContaining("Only the start of it was read") });
  });

  it("reads all of several cards that fit, each under its name, with nothing to say of it", async () => {
    const { r, post } = running(REPLY, { sources: [{ id: "a", name: "a", text: "one" }, { id: "b", name: "b", text: "two" }] });
    expect((await answer(r)).note).toBeUndefined();
    expect(asked(post)).toBe("Summarize this.\n\na:\none\n\nb:\ntwo");
  });

  it("refuses a question that leaves no room for the cards", async () => {
    const { r, post } = running(REPLY, { prompt: "?".repeat(120), sources: [{ id: "a", name: "a", text: "one" }] });
    await expect(answer(r)).rejects.toThrow("leaves no room");
    expect(post).not.toHaveBeenCalled();
  });
});

describe("taking fields out", () => {
  const limits = { max_input_chars: 2000, max_generation_length: 50, max_audio_bytes: 10 };
  const said = (content: string) => ({ choices: [{ message: { content } }] });
  const cards = ["a", "b", "c"].map((id) => ({ id, name: `${id}.txt`, text: `${id} ${"x".repeat(id === "c" ? 3000 : 5)}` }));

  it("gives a row of each card, keeps those that came, and says what did not", async () => {
    const { r, post } = running(null, { prompt: "total (number)", sources: cards, limits });
    post.mockImplementation(async (_: string, { body }: { body: { messages: { content: string }[] } }) => {
      const text = body.messages[0].content.split("The text:\n")[1];
      if (text.startsWith("b")) throw new Error("The model did not reply with JSON");
      return said(text.startsWith("a") ? '{"total": "1,5"}' : '{"total": "a lot"}');
    });
    const made = (await extract(r)) as { text: string; note?: string };
    expect(made.text.split("\n").map((l) => JSON.parse(l) as unknown)).toEqual([
      { id: "c_a", total: 1.5 },
      { id: "c_c", total: null },
    ]);
    expect(made.note).toContain("No row from 1 of 3: b.txt (The model did not reply with JSON)");
    expect(made.note).toContain("total of c.txt");
    expect(made.note).toContain("Only the start of");
    for (const [, { body }] of post.mock.calls) expect(body.messages[0].content.length + JSON.stringify(body.response_format.json_schema.schema).length).toBeLessThan(2000);
  });

  it("keeps the rows that fit on a card, and says so", async () => {
    const { r } = running(said(JSON.stringify({ text: "x".repeat(90_000) })), { prompt: "text", sources: cards, limits });
    const made = (await extract(r)) as { text: string; note?: string };
    expect(made.text.split("\n")).toHaveLength(2);
    expect(made.note).toContain("Only 2 of 3 rows fit");
  });

  it("fails when no card gave a row, and when it is stopped", async () => {
    const none = running(null, { prompt: "total (number)", sources: cards, limits });
    none.post.mockRejectedValue(new Error("no idea"));
    await expect(extract(none.r)).rejects.toThrow("No row came of it: a.txt");
    const stopped = new AbortController();
    const { r, post } = running(null, { prompt: "total (number)", sources: cards, limits, signal: stopped.signal });
    post.mockImplementation(async () => {
      stopped.abort();
      throw stopped.signal.reason;
    });
    await expect(extract(r)).rejects.toThrow(/abort/i);
  });
});

describe("transcribing", () => {
  const wav = (size: number) => {
    const file = new File(["x".repeat(size)], "call.wav", { type: "audio/wav" });
    return { id: "w", name: "call.wav", file: { d: { file, kind: "WAV audio", group: "audio" } as unknown as Dropped, blob: file } };
  };
  it("sends a recording as it is up to the service's limit, and makes a larger one smaller first", async () => {
    run.mockResolvedValue({ done: { blob: new Blob(["small"]), type: "audio/ogg", ext: "ogg" } });
    const sent = async (size: number) => {
      const { r, post } = running({ text: "Hello" }, { sources: [wav(size)] });
      await transcript(r);
      return (post.mock.calls[0][1].body as FormData).get("file") as File;
    };
    expect((await sent(10)).name).toBe("call.wav");
    expect(run).not.toHaveBeenCalled();
    expect((await sent(11)).size).toBe(5);
    expect(run).toHaveBeenCalledOnce();
  });
});
