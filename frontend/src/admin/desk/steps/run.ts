// How each step runs (steps.ts names these), over the routes any client of the service uses: /v1 for chats and
// transcripts, /inference for the rest, /desks/text for a file's words. Media goes inline, so it is made fit for the
// service here first: an image drawn at most 2,048 pixels wide in a format models read, sound as one low-rate channel.
import type { ApiClient } from "../../../shared/api";
import type { Dropped } from "../read/sniff";
import { stemOf } from "../send/names";
import { shrinkQueue } from "../shrink/queue";
import { containerOf, type Job } from "../shrink/targets";

/** A card as a step reads it. */
export interface Source {
  name: string;
  /** A text card's words. */
  text?: string;
  /** A file: what it is, and the bytes of its open version. */
  file?: { d: Dropped; blob: Blob };
}

export interface Running {
  client: ApiClient;
  /** The card's id: what is made ready for it is made under it, and stops with it. */
  id: string;
  sources: Source[];
  model: string;
  prompt: string;
  /** The most tokens the service writes in one go (GET /playground/limits). */
  mostTokens: number;
  signal: AbortSignal;
}

/** What a step made: the words of its card, or its file (named for its extension: the card has its own name). */
export type Result = ({ text: string } | { file: File }) & { note?: string };
export type Runner = (r: Running) => Promise<Result>;

/** A chat's reply, as much of OpenAI's as is read here: the schema leaves it open, as a stream has another. */
export interface Reply {
  choices: { message: { content?: string | null; tool_calls?: unknown }; finish_reason?: string }[];
}

/** What a chat's message holds, in OpenAI's shape. */
type Part = { type: "text"; text: string } | { type: "image_url"; image_url: { url: string } };

const dataUrl = (blob: Blob) =>
  new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as string);
    reader.onerror = () => reject(reader.error ?? new Error("The file could not be read"));
    reader.readAsDataURL(blob);
  });

/** ``blob`` made into what a model takes, by the worker that makes versions; stopped with the step. */
async function prepared(r: Running, n: number, name: string, blob: Blob, job: Job): Promise<File> {
  const key = `step:${r.id}:${n}`;
  const stop = () => shrinkQueue().stop(key);
  r.signal.addEventListener("abort", stop, { once: true });
  try {
    const o = await shrinkQueue().run(key, blob instanceof File ? blob : new File([blob], name, { type: blob.type }), { ...job, must: true });
    if ("stopped" in o) throw new DOMException("Stopped", "AbortError");
    if ("failed" in o) throw new Error(`${name} could not be made ready for the model: ${o.failed}`);
    if ("same" in o) throw new Error(o.same);
    const { ext, type } = containerOf(o.done);
    return new File([o.done.blob], `${stemOf(name)}.${ext}`, { type });
  } finally {
    r.signal.removeEventListener("abort", stop);
  }
}

/** The most of an image a model is sent: more is drawn smaller by the model itself. */
const MOST_SIDE = 2048;

/** The words of a file, read by the service (a PDF, a Word file, a page, or text as it is). */
async function words(r: Running, s: Source): Promise<{ text: string; cut: boolean }> {
  if (s.text !== undefined) return { text: s.text, cut: false };
  const { d, blob } = s.file!;
  return r.client.upload("/desks/text", { params: { query: { name: d.file.name } }, file: blob, contentType: blob.type || "application/octet-stream", signal: r.signal });
}

const CUT = "Only its first 200,000 characters";

export const wordsOf: Runner = async (r) => {
  const { text, cut } = await words(r, r.sources[0]);
  if (!text.trim()) throw new Error("There is no text in it: if it is a scan, put its pages on the desk as images and read those");
  return { text, ...(cut && { note: CUT }) };
};

/** The reply of a chat model to the prompt, over the cards: images as they are seen, the rest as words under their names. */
export const answer: Runner = async (r) => {
  const parts: Part[] = [{ type: "text", text: r.prompt }];
  let cut = false;
  for (const [n, s] of r.sources.entries()) {
    if (s.file?.d.group === "image") {
      const ready = await prepared(r, n, s.name, s.file.blob, { kind: "image", mime: "image/jpeg", quality: 0.9, maxSide: MOST_SIDE });
      parts.push({ type: "image_url", image_url: { url: await dataUrl(ready) } });
      continue;
    }
    const read = await words(r, s);
    cut ||= read.cut;
    parts.push({ type: "text", text: r.sources.length > 1 ? `${s.name}:\n${read.text}` : read.text });
  }
  // A text alone goes as a text: the models that take only words take no list of parts.
  const seen = parts.some((p) => p.type === "image_url");
  const content = seen ? parts : parts.map((p) => (p.type === "text" ? p.text : "")).join("\n\n");
  const reply = (await r.client.post("/v1/chat/completions", {
    body: { model: r.model, messages: [{ role: "user", content: content as never }], temperature: 0, max_tokens: r.mostTokens },
    signal: r.signal,
  })) as Reply;
  const choice = reply.choices[0];
  const text = (choice?.message.content ?? "").trim();
  if (!text) throw new Error("The model answered nothing");
  const note = choice?.finish_reason === "length" ? `It stopped at ${r.mostTokens} tokens, the most the service writes (MAX_GENERATION_LENGTH)` : cut ? CUT : undefined;
  return { text, note };
};

/** The recordings the service reads as they are; the rest, and a video's sound, are made into one it does. */
const READ_AS_THEY_ARE = new Set(["WAV audio", "MP3 audio", "FLAC audio", "Ogg audio"]);

export const transcript: Runner = async (r) => {
  const { d, blob } = r.sources[0].file!;
  const asItIs = READ_AS_THEY_ARE.has(d.kind) && blob === d.file;
  const sound = asItIs ? d.file : await prepared(r, 0, d.file.name, blob, { kind: "audio", codec: "opus", bitrate: 32_000, channels: 1 });
  const body = new FormData();
  body.append("file", sound, sound.name);
  body.append("model", r.model);
  const reply = await r.client.post("/v1/audio/transcriptions", { body: body as never, bodySerializer: (b: unknown) => b as BodyInit, signal: r.signal });
  const text = (reply as { text?: string }).text?.trim();
  if (!text) throw new Error("Nothing was heard in it");
  return { text };
};

export const entities: Runner = async (r) => {
  const { text } = await words(r, r.sources[0]);
  const reply = (await r.client.post("/inference", { body: { model_id: r.model, task: "token-classification", input: { text } } as never, signal: r.signal })) as unknown as {
    result: { entities: { label: string; text: string }[] };
  };
  // Each once, under what it is.
  const by = new Map<string, Set<string>>();
  for (const e of reply.result.entities) by.set(e.label, (by.get(e.label) ?? new Set()).add(e.text));
  if (!by.size) return { text: "Nothing was found in it." };
  return { text: [...by].map(([label, texts]) => `${label}: ${[...texts].join(", ")}`).join("\n") };
};

export const image: Runner = async (r) => {
  const text = [...r.sources.map((s) => s.text ?? ""), r.prompt].filter((t) => t.trim()).join("\n\n");
  if (!text) throw new Error("The text it is made from is empty");
  const reply = (await r.client.post("/inference", { body: { model_id: r.model, task: "image-generation", input: { text } } as never, signal: r.signal })) as unknown as { result: { images: string[] } };
  const [, type, data] = /^data:([^;]+);base64,(.*)$/s.exec(reply.result.images[0]) ?? [];
  if (!data) throw new Error("The model answered no image");
  const bytes = Uint8Array.from(atob(data), (c) => c.charCodeAt(0));
  return { file: new File([bytes], `image.${type === "image/jpeg" ? "jpg" : type.slice(6)}`, { type }) };
};
