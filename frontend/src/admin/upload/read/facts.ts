// What the board shows of a dropped file beyond its kind, read in the browser after it was sniffed: a few facts per
// kind (an image's size, a table's columns and rows, a PDF's pages, a model file's parameters), an image's preview,
// and the SHA-256 of its bytes, which finds the same file twice.
import { fmtBytes, fmtInt } from "../../../shared/format";
import type { Dropped } from "./sniff";

/** What facts.ts adds to a sniffed file. */
export type Extra = Pick<Dropped, "facts" | "list" | "preview" | "tint" | "sha256" | "media">;

const HASH_LIMIT = 256 * 1024 * 1024;

/** The rest of what is read of a file: its facts, by kind, and its hash. */
export async function detail(d: Dropped): Promise<Extra> {
  const extra: Extra = { facts: [] };
  try {
    if (d.group === "image") await imageFacts(d, extra);
    else if (d.group === "audio" || d.group === "video") await mediaFacts(d, extra);
    else if (d.kind === "PDF document") await pdfFacts(d, extra);
    else if (["CSV table", "TSV table"].includes(d.kind)) await tableFacts(d, extra);
    else if (d.kind === "JSON Lines") await jsonlFacts(d, extra);
    else if (d.kind === "JSON") await jsonFacts(d, extra);
    else if (d.kind === "SQLite database") await sqliteFacts(d, extra);
    else if (d.kind === "Safetensors weights") await safetensorsFacts(d, extra);
    else if (d.kind === "GGUF model") await ggufFacts(d, extra);
    else if (d.group === "text") await textFacts(d, extra);
    if (d.kind.match(/ZIP|Word|PowerPoint|Excel|OpenDocument|EPUB/)) await zipFacts(d, extra);
  } catch {
    extra.facts.push(["Read", "could not read its contents"]);
  }
  if (d.size <= HASH_LIMIT) {
    const digest = await crypto.subtle.digest("SHA-256", await d.file.arrayBuffer());
    extra.sha256 = [...new Uint8Array(digest)].map((x) => x.toString(16).padStart(2, "0")).join("");
  }
  return extra;
}

async function imageFacts(d: Dropped, extra: Extra) {
  extra.preview = URL.createObjectURL(d.file);
  const bitmap = await createImageBitmap(d.file);
  const { width, height } = bitmap;
  extra.media = { width, height };
  extra.facts.push(["Dimensions", `${fmtInt(width)} × ${fmtInt(height)}`], ["Megapixels", (width * height / 1e6).toFixed(1)]);
  const g = gcd(width, height);
  if (width / g < 30) extra.facts.push(["Aspect", `${width / g}:${height / g}`]);
  const canvas = new OffscreenCanvas(1, 1);
  const ctx = canvas.getContext("2d")!;
  ctx.drawImage(bitmap, 0, 0, 1, 1);
  const [r, g2, b] = ctx.getImageData(0, 0, 1, 1).data;
  extra.tint = `#${[r, g2, b].map((x) => x.toString(16).padStart(2, "0")).join("")}`;
  bitmap.close();
}
const gcd = (a: number, b: number): number => (b ? gcd(b, a % b) : a);

function mediaFacts(d: Dropped, extra: Extra): Promise<void> {
  return new Promise((resolve) => {
    const url = URL.createObjectURL(d.file);
    const el = document.createElement(d.group === "video" ? "video" : "audio");
    const done = () => {
      URL.revokeObjectURL(url);
      resolve();
    };
    const timer = setTimeout(done, 3000);
    el.preload = "metadata";
    el.onloadedmetadata = () => {
      clearTimeout(timer);
      if (Number.isFinite(el.duration)) extra.facts.push(["Duration", clock(el.duration)]);
      extra.media = { duration: Number.isFinite(el.duration) ? el.duration : undefined };
      if (el instanceof HTMLVideoElement && el.videoWidth) Object.assign(extra.media, { width: el.videoWidth, height: el.videoHeight });
      if (el instanceof HTMLVideoElement && el.videoWidth) extra.facts.push(["Frame", `${el.videoWidth} × ${el.videoHeight}`]);
      if (el.duration > 0) extra.facts.push(["Bitrate", `${fmtInt((d.size * 8) / el.duration / 1000)} kbit/s`]);
      done();
    };
    el.onerror = () => {
      clearTimeout(timer);
      extra.facts.push(["Playable", "not by this browser"]);
      done();
    };
    el.src = url;
  });
}
const clock = (s: number) => `${Math.floor(s / 60)}:${String(Math.round(s % 60)).padStart(2, "0")}`;

/** The first ``bytes`` as text, and whether that is all of it. */
async function headText(d: Dropped, bytes: number): Promise<[string, boolean]> {
  const whole = d.size <= bytes;
  return [await d.file.slice(0, bytes).text(), whole];
}

/** Lines in the file, less ``header`` lines: counted when it was all read, else estimated from the share read. */
function lineCount(text: string, whole: boolean, size: number, header = 0): string {
  const lines = text.split("\n").filter((l, i, all) => l || i < all.length - 1).length;
  if (whole) return fmtInt(Math.max(0, lines - header));
  return `≈ ${fmtInt(Math.max(0, (lines / new Blob([text]).size) * size - header))}`;
}

async function tableFacts(d: Dropped, extra: Extra) {
  const [text, whole] = await headText(d, 64 * 1024);
  const first = text.split(/\r?\n/, 1)[0] ?? "";
  const delimiter = d.kind.startsWith("TSV") ? "\t" : [",", ";", "\t", "|"].sort((a, b) => first.split(b).length - first.split(a).length)[0];
  const columns = first.split(delimiter).map((c) => c.trim().replace(/^"|"$/g, ""));
  extra.facts.push(["Columns", fmtInt(columns.length)], ["Rows", lineCount(text, whole, d.size, 1)]);
  if (delimiter !== ",") extra.facts.push(["Delimiter", delimiter === "\t" ? "tab" : delimiter]);
  extra.list = { label: "Columns", items: columns };
}

async function jsonlFacts(d: Dropped, extra: Extra) {
  const [text, whole] = await headText(d, 64 * 1024);
  const first = JSON.parse(text.split("\n", 1)[0]) as Record<string, unknown>;
  const keys = Object.keys(first);
  extra.facts.push(["Fields", fmtInt(keys.length)], ["Rows", lineCount(text, whole, d.size)]);
  extra.list = { label: "Fields of the first row", items: keys };
}

async function jsonFacts(d: Dropped, extra: Extra) {
  if (d.size > 8 * 1024 * 1024) {
    extra.facts.push(["Shape", "too large to read here"]);
    return;
  }
  const value = JSON.parse(await d.file.text()) as unknown;
  if (Array.isArray(value)) {
    extra.facts.push(["Shape", `a list of ${fmtInt(value.length)}`]);
    if (value[0] && typeof value[0] === "object") extra.list = { label: "Fields of the first item", items: Object.keys(value[0] as object) };
  } else if (value && typeof value === "object") {
    const keys = Object.keys(value);
    extra.facts.push(["Shape", `an object of ${fmtInt(keys.length)} keys`]);
    extra.list = { label: "Keys", items: keys };
  } else extra.facts.push(["Shape", typeof value]);
}

async function textFacts(d: Dropped, extra: Extra) {
  const [text, whole] = await headText(d, 1024 * 1024);
  extra.facts.push(["Lines", lineCount(text, whole, d.size)]);
  if (whole) extra.facts.push(["Words", fmtInt(text.split(/\s+/).filter(Boolean).length)]);
  if (d.kind === "Markdown") {
    const headings = text.split("\n").filter((l) => /^#{1,6} /.test(l));
    if (headings.length) extra.list = { label: "Headings", items: headings.map((h) => h.replace(/^#+ /, "")) };
  }
  try {
    new TextDecoder("utf-8", { fatal: true }).decode(new TextEncoder().encode(text));
    extra.facts.push(["Encoding", "UTF-8"]);
  } catch {
    extra.facts.push(["Encoding", "not UTF-8"]);
  }
}

async function pdfFacts(d: Dropped, extra: Extra) {
  const head = await d.file.slice(0, 16).text();
  extra.facts.push(["Version", head.match(/%PDF-(\d\.\d)/)?.[1] ?? "?"]);
  if (d.size > 40 * 1024 * 1024) return;
  const bytes = new Uint8Array(await d.file.arrayBuffer());
  const text = new TextDecoder("latin1").decode(bytes);
  const pages = text.match(/\/Type\s*\/Page(?!s)/g)?.length ?? 0;
  if (pages) extra.facts.push(["Pages", fmtInt(pages)]);
  if (text.includes("/Encrypt")) extra.facts.push(["Locked", "encrypted: its text may not be read"]);
  if (!/\/Font/.test(text)) extra.facts.push(["Text", "no fonts: likely a scan"]);
}

async function sqliteFacts(d: Dropped, extra: Extra) {
  const b = new DataView(await d.file.slice(0, 100).arrayBuffer());
  if (b.byteLength < 32) return;
  const page = b.getUint16(16) === 1 ? 65536 : b.getUint16(16);
  extra.facts.push(["Page size", fmtBytes(page)], ["Pages", fmtInt(b.getUint32(28))]);
}

async function safetensorsFacts(d: Dropped, extra: Extra) {
  const view = new DataView(await d.file.slice(0, 8).arrayBuffer());
  const n = Number(view.getBigUint64(0, true));
  const header = JSON.parse(await d.file.slice(8, 8 + Math.min(n, 16 * 1024 * 1024)).text()) as Record<string, { dtype: string; shape: number[] }>;
  const tensors = Object.entries(header).filter(([k]) => k !== "__metadata__");
  const params = tensors.reduce((sum, [, t]) => sum + t.shape.reduce((a, b) => a * b, 1), 0);
  const dtypes = [...new Set(tensors.map(([, t]) => t.dtype))];
  extra.facts.push(["Tensors", fmtInt(tensors.length)], ["Parameters", params > 1e6 ? `${(params / 1e6).toFixed(1)} M` : fmtInt(params)], ["Types", dtypes.join(", ")]);
  extra.list = { label: "Tensors", items: tensors.slice(0, 40).map(([k, t]) => `${k} ${t.shape.join("×")}`) };
}

async function ggufFacts(d: Dropped, extra: Extra) {
  const view = new DataView(await d.file.slice(0, 24).arrayBuffer());
  extra.facts.push(["Version", String(view.getUint32(4, true))], ["Tensors", fmtInt(Number(view.getBigUint64(8, true)))]);
}

/** A zip's entries, from its central directory at the end: no unpacking. */
async function zipFacts(d: Dropped, extra: Extra) {
  const tailSize = Math.min(d.size, 66 * 1024);
  const tail = new DataView(await d.file.slice(d.size - tailSize).arrayBuffer());
  let eocd = -1;
  for (let i = tail.byteLength - 22; i >= 0; i--) {
    if (tail.getUint32(i, true) === 0x06054b50) {
      eocd = i;
      break;
    }
  }
  if (eocd < 0) return;
  const entries = tail.getUint16(eocd + 10, true);
  const cdSize = tail.getUint32(eocd + 12, true);
  const cdOffset = tail.getUint32(eocd + 16, true);
  const cd = new DataView(await d.file.slice(cdOffset, cdOffset + Math.min(cdSize, 4 * 1024 * 1024)).arrayBuffer());
  const names: string[] = [];
  let unpacked = 0;
  for (let p = 0; p + 46 <= cd.byteLength && cd.getUint32(p, true) === 0x02014b50; ) {
    unpacked += cd.getUint32(p + 24, true);
    const nameLen = cd.getUint16(p + 28, true);
    names.push(new TextDecoder().decode(new Uint8Array(cd.buffer, p + 46, nameLen)));
    p += 46 + nameLen + cd.getUint16(p + 30, true) + cd.getUint16(p + 32, true);
  }
  const files = names.filter((n) => !n.endsWith("/"));
  if (d.kind === "Excel workbook") extra.facts.push(["Sheets", fmtInt(files.filter((n) => /^xl\/worksheets\/sheet\d+\.xml$/.test(n)).length)]);
  else if (d.kind === "PowerPoint deck") extra.facts.push(["Slides", fmtInt(files.filter((n) => /^ppt\/slides\/slide\d+\.xml$/.test(n)).length)]);
  else if (d.group === "archive") {
    extra.facts.push(["Entries", fmtInt(entries)], ["Unpacked", fmtBytes(unpacked)]);
    if (unpacked > 0) extra.facts.push(["Ratio", `${((d.size / unpacked) * 100).toFixed(0)}%`]);
    extra.list = { label: "Entries", items: files.slice(0, 40) };
  }
}
