import { describe, expect, it } from "vitest";
import { ShrinkQueue, type FromWorker, type ToWorker, type WorkerLike } from "./queue";
import type { Job } from "./targets";

/** A worker that keeps what it was sent and answers when told. */
class FakeWorker implements WorkerLike {
  sent: ToWorker[] = [];
  onmessage: ((e: MessageEvent<FromWorker>) => void) | null = null;
  onerror: ((e: Event) => void) | null = null;
  ended = false;
  postMessage(m: ToWorker) {
    this.sent.push(m);
  }
  terminate() {
    this.ended = true;
  }
  say(m: FromWorker) {
    this.onmessage?.({ data: m } as MessageEvent<FromWorker>);
  }
  jobs = () => this.sent.filter((m): m is Extract<ToWorker, { file: File }> => "file" in m);
}

const IMAGE: Job = { kind: "image", mime: "image/webp", quality: 0.8, maxSide: 0 };
const VIDEO: Job = { kind: "video", codec: "avc", height: 720, bitrate: 1_800_000, audioBitrate: 128_000 };
const f = (name: string) => new File(["x"], name);
const flush = () => new Promise((r) => setTimeout(r, 0));

function queue() {
  const worker = new FakeWorker();
  let made = 0;
  const q = new ShrinkQueue(() => {
    made++;
    return worker;
  });
  return { q, worker, made: () => made };
}

describe("ShrinkQueue", () => {
  it("starts its worker with the first job, and runs one video and two images at a time", async () => {
    const { q, worker, made } = queue();
    expect(made()).toBe(0);
    const outcomes: string[] = [];
    for (const [key, job] of [
      ["v1", VIDEO],
      ["v2", VIDEO],
      ["i1", IMAGE],
      ["i2", IMAGE],
      ["i3", IMAGE],
    ] as const)
      void q.run(key, f(key), job).then((o) => outcomes.push(`${key}:${Object.keys(o)[0]}`));
    expect(made()).toBe(1);
    expect(worker.jobs().map((m) => m.file.name)).toEqual(["v1", "i1", "i2"]);

    const id = (name: string) => worker.jobs().find((m) => m.file.name === name)!.id;
    worker.say({ id: id("i1"), done: { blob: new Blob(["s"]), kind: "image", mime: "image/webp", note: "WebP" } });
    worker.say({ id: id("v1"), same: "Already small" });
    await flush();
    expect(worker.jobs().map((m) => m.file.name)).toEqual(["v1", "i1", "i2", "i3", "v2"]);
    worker.say({ id: id("v2"), failed: "No encoder" });
    await flush();
    expect(outcomes).toEqual(["i1:done", "v1:same", "v2:failed"]);
  });

  it("stops a file's job when another replaces it or it is stopped, and does not hear it after", async () => {
    const { q, worker } = queue();
    const first = q.run("a", f("a"), VIDEO);
    const firstId = worker.jobs()[0].id;
    const second = q.run("a", f("a"), { ...VIDEO, height: 480 });
    expect(await first).toEqual({ stopped: true });
    expect(worker.sent).toContainEqual({ id: firstId, cancel: true });
    // The worker's late answer for the stopped job is not taken for the new one.
    worker.say({ id: firstId, done: { blob: new Blob(["late"]), kind: "video", codec: "avc", note: "" } });
    const secondId = worker.jobs()[1].id;
    worker.say({ id: secondId, failed: "x" });
    expect(await second).toEqual({ failed: "x" });

    const waiting = q.run("b", f("b"), VIDEO);
    const queued = q.run("c", f("c"), VIDEO);
    q.stop("c");
    expect(await queued).toEqual({ stopped: true });
    expect(worker.jobs().map((m) => m.file.name)).toEqual(["a", "a", "b"]);
    q.close();
    expect(await waiting).toEqual({ stopped: true });
    expect(worker.ended).toBe(true);
  });

  it("fails the jobs of a worker that stops, and starts another for the next", async () => {
    const { q, worker, made } = queue();
    const running = q.run("v", f("v"), VIDEO);
    worker.onerror?.(new Event("error"));
    expect(await running).toMatchObject({ failed: expect.stringContaining("The encoder stopped") });
    expect(worker.ended).toBe(true);
    void q.run("w", f("w"), VIDEO);
    expect(made()).toBe(2);
  });

  it("passes a job's progress on, and asks what this browser can make", async () => {
    const { q, worker } = queue();
    const seen: number[] = [];
    void q.run("v", f("v"), VIDEO, (p) => seen.push(p));
    const id = worker.jobs()[0].id;
    worker.say({ id, progress: 0.25 });
    worker.say({ id, progress: 0.5 });
    expect(seen).toEqual([0.25, 0.5]);

    const asked = q.probe();
    const probe = worker.sent.at(-1)!;
    worker.say({ id: probe.id, formats: { webp: true, av1: false } });
    expect(await asked).toEqual({ webp: true, av1: false });
  });
});
