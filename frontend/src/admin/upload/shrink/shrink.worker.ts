// Makes files smaller off the page's thread, so the board keeps moving while a video encodes; the only code that
// imports Mediabunny, loaded with the worker when the first job is sent. An image is drawn again on an
// OffscreenCanvas, at most as large as asked, in the format asked. A video or a recording goes through Mediabunny's
// Conversion, on the browser's own encoders (WebCodecs): the codec asked for when the browser can make it, else the
// first it can. What would come out no smaller is left as it was. Each job is known by its id; a cancel stops it.
import {
  ALL_FORMATS,
  BlobSource,
  BufferTarget,
  canEncodeAudio,
  canEncodeVideo,
  Conversion,
  getFirstEncodableAudioCodec,
  getFirstEncodableVideoCodec,
  Input,
  Mp4OutputFormat,
  OggOutputFormat,
  Output,
  Quality,
  WebMOutputFormat,
  type AudioCodec,
  type VideoCodec,
} from "mediabunny";
import type { FromWorker, Made, ToWorker } from "./queue";
import type { Job } from "./targets";

/** The worker's own scope, as much of it as is used (the page's types are the DOM's, not a worker's). */
const scope = self as unknown as { postMessage(m: FromWorker): void; onmessage: ((e: MessageEvent<ToWorker>) => void) | null };
const post = (m: FromWorker) => scope.postMessage(m);
/** The conversions running, to stop by id; and the jobs stopped, which each step looks at before going on. */
const running = new Map<number, Conversion>();
const stopped = new Set<number>();
const STOPPED = { failed: "Stopped" };
/** A video or recording larger than this is sent as it is: what is made is held in memory until it is whole. */
const LARGEST = 2 * 1024 * 1024 * 1024;

const WORD: Record<string, string> = { "image/webp": "WebP", "image/jpeg": "JPEG", "image/avif": "AVIF", avc: "H.264", vp9: "VP9", av1: "AV1", hevc: "HEVC", opus: "Opus", aac: "AAC" };
const SAME = "Already as small as this would make it, so it is sent as it is";
const px = (n: number) => n.toLocaleString("en-US");

type Answer = { done: Made } | { same: string } | { failed: string };

async function image(id: number, file: File, job: Extract<Job, { kind: "image" }>): Promise<Answer> {
  let bitmap: ImageBitmap;
  try {
    bitmap = await createImageBitmap(file);
  } catch {
    return { failed: "This browser cannot read this kind of image, so it is sent as it is" };
  }
  if (stopped.has(id)) {
    bitmap.close();
    return STOPPED;
  }
  const long = Math.max(bitmap.width, bitmap.height);
  const scale = job.maxSide && long > job.maxSide ? job.maxSide / long : 1;
  const [width, height] = [Math.max(1, Math.round(bitmap.width * scale)), Math.max(1, Math.round(bitmap.height * scale))];
  const canvas = new OffscreenCanvas(width, height);
  const c = canvas.getContext("2d")!;
  c.imageSmoothingQuality = "high";
  c.drawImage(bitmap, 0, 0, width, height);
  bitmap.close();
  let mime: string = job.mime;
  let blob = await canvas.convertToBlob({ type: mime, quality: job.quality });
  if (stopped.has(id)) return STOPPED;
  let said = "";
  // A browser that cannot make the format answers PNG: JPEG, which every browser makes, instead.
  if (blob.type !== mime) {
    said = `This browser does not make ${WORD[mime]}: `;
    mime = "image/jpeg";
    blob = await canvas.convertToBlob({ type: mime, quality: job.quality });
  }
  if (blob.size >= file.size) return { same: SAME };
  return { done: { blob, kind: "image", mime, width, height, note: `${said}${WORD[mime]} · ${px(width)} × ${px(height)} · quality ${Math.round(job.quality * 100)}` } };
}

/** The bits a second the file holds now, all tracks together. */
const bitrateOf = (file: File, seconds: number) => (seconds > 0 ? (file.size * 8) / seconds : Infinity);

async function media(id: number, file: File, job: Extract<Job, { kind: "video" | "audio" }>): Promise<Answer> {
  if (file.size > LARGEST) return { failed: "Over 2 GB: too large to make smaller in the browser, so it is sent as it is" };
  const input = new Input({ source: new BlobSource(file), formats: ALL_FORMATS });
  try {
    const seconds = await input.computeDuration();
    if (stopped.has(id)) return STOPPED;
    // A sample is its first seconds: it is judged against the same share of the file.
    const clip = job.clip && seconds > job.clip ? job.clip : undefined;
    const share = clip ? clip / seconds : 1;
    const trim = clip ? { start: 0, end: clip } : undefined;
    let width: number | undefined;
    let tallOut: number | undefined;
    let output: Output;
    let conversion: Conversion;
    let note: string;
    let codec: string;
    if (job.kind === "video") {
      const track = await input.getPrimaryVideoTrack();
      if (!track) return { failed: "It holds no video this browser can read" };
      const tall = await track.getDisplayHeight();
      const height = job.height && tall > job.height ? job.height : undefined;
      tallOut = height ?? tall;
      width = Math.round(((await track.getDisplayWidth()) * tallOut) / tall / 2) * 2;
      if (!height && bitrateOf(file, seconds) <= job.bitrate + job.audioBitrate) return { same: SAME };
      const made = await getFirstEncodableVideoCodec([...new Set<VideoCodec>([job.codec, "avc", "vp9", "av1"])], { height: height ?? tall });
      if (!made) return { failed: "This browser cannot encode video" };
      const format = made === "vp9" ? new WebMOutputFormat() : new Mp4OutputFormat();
      const sound = await getFirstEncodableAudioCodec(format.getSupportedAudioCodecs().filter((c): c is AudioCodec => c === "aac" || c === "opus"));
      output = new Output({ format, target: new BufferTarget() });
      conversion = await Conversion.init({
        input,
        output,
        video: { codec: made, height, quality: new Quality({ bitrate: job.bitrate }), forceTranscode: true },
        audio: sound ? { codec: sound, quality: new Quality({ bitrate: job.audioBitrate }) } : { discard: true },
        trim,
      });
      codec = made;
      note = `${WORD[made]} · ${height ?? tall}p · ${(job.bitrate / 1e6).toFixed(1)} Mbit/s`;
    } else {
      if (bitrateOf(file, seconds) <= job.bitrate) return { same: SAME };
      const made = (await canEncodeAudio(job.codec)) ? job.codec : await getFirstEncodableAudioCodec(["opus", "aac"]);
      if (!made) return { failed: "This browser cannot encode sound" };
      output = new Output({ format: made === "aac" ? new Mp4OutputFormat() : new OggOutputFormat(), target: new BufferTarget() });
      conversion = await Conversion.init({
        input,
        output,
        video: { discard: true },
        audio: { codec: made, numberOfChannels: job.channels === 1 ? 1 : undefined, quality: new Quality({ bitrate: job.bitrate }), forceTranscode: true },
        trim,
      });
      codec = made;
      note = `${WORD[made]} · ${job.bitrate / 1000} kbit/s${job.channels === 1 ? " · one channel" : ""}`;
    }
    if (stopped.has(id)) return STOPPED;
    if (!conversion.isValid) return { failed: `This browser cannot convert it (${conversion.discardedTracks.map((t) => t.reason.replace(/_/g, " ")).join(", ")})` };
    // Progress a few times a second, not every frame.
    let told = 0;
    conversion.onProgress = (share) => {
      const now = performance.now();
      if (now - told > 200) {
        told = now;
        post({ id, progress: share });
      }
    };
    running.set(id, conversion);
    await conversion.execute();
    if (stopped.has(id)) return STOPPED;
    const buffer = (output.target as BufferTarget).buffer;
    if (!buffer || buffer.byteLength >= file.size * share) return { same: SAME };
    return { done: { blob: new Blob([buffer], { type: output.format.mimeType }), kind: job.kind, codec, note, width, height: tallOut, share } };
  } finally {
    running.delete(id);
    input.dispose();
  }
}

/** The formats this browser can make. */
async function probe(): Promise<Record<string, boolean>> {
  const out: Record<string, boolean> = {};
  for (const [f, mime] of [
    ["webp", "image/webp"],
    ["jpeg", "image/jpeg"],
    ["avif", "image/avif"],
  ]) {
    try {
      const canvas = new OffscreenCanvas(2, 2);
      canvas.getContext("2d");
      out[f] = (await canvas.convertToBlob({ type: mime })).type === mime;
    } catch {
      out[f] = false;
    }
  }
  const video: [string, VideoCodec][] = [
    ["h264", "avc"],
    ["vp9", "vp9"],
    ["av1", "av1"],
  ];
  for (const [f, codec] of video) out[f] = await canEncodeVideo(codec, { width: 1280, height: 720 }).catch(() => false);
  for (const f of ["opus", "aac"] as const) out[f] = await canEncodeAudio(f).catch(() => false);
  return out;
}

const words = (e: unknown) => (e instanceof Error ? e.message : String(e));

scope.onmessage = (e) => {
  const m = e.data;
  if ("cancel" in m) {
    // A job between two steps sees it at the next; a conversion running is stopped at once.
    stopped.add(m.id);
    void running.get(m.id)?.cancel();
    return;
  }
  if ("probe" in m) {
    void probe().then((formats) => post({ id: m.id, formats }));
    return;
  }
  const work = m.job.kind === "image" ? image(m.id, m.file, m.job) : media(m.id, m.file, m.job);
  void work
    .then(
      (answer) => post({ id: m.id, ...answer }),
      (error: unknown) => post({ id: m.id, failed: stopped.has(m.id) ? "Stopped" : `It could not be made smaller: ${words(error)}` }),
    )
    .finally(() => stopped.delete(m.id));
};
