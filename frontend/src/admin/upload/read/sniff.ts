// What a dropped file is, read in the browser from its first bytes before anything is sent: its group (images,
// audio, data...) and kind ("PNG image", "CSV table"), from its signature, then its extension, then the browser's
// type, with what does not add up (a .jpg whose bytes are PNG). Quick, so the board draws the file at once;
// facts.ts reads the rest. Data only: the board draws it.

export type GroupKey = "image" | "audio" | "video" | "document" | "data" | "text" | "archive" | "model" | "other";

export interface Group {
  key: GroupKey;
  label: string;
  /** Drawn on a dark stage in either theme, so one color for both. */
  color: string;
  /** What the toolkit can do with such a file, once it is in a bucket. */
  hint: string;
  href?: string;
}

/** The groups in the order they are drawn. */
export const GROUPS: Group[] = [
  { key: "image", label: "Images", color: "#60a5fa", hint: "Ask a vision model about it", href: "#/playground" },
  { key: "audio", label: "Audio", color: "#fb923c", hint: "Transcribe it with a speech model", href: "#/playground" },
  { key: "video", label: "Video", color: "#fb7185", hint: "Kept as a file: no video task yet" },
  { key: "document", label: "Documents", color: "#a78bfa", hint: "A workflow's File node reads its text", href: "#/workflows" },
  { key: "data", label: "Data", color: "#2dd4bf", hint: "Import it into a table, or train a predictor", href: "#/autogluon" },
  { key: "text", label: "Text & code", color: "#facc15", hint: "Split, embed and search it in a workflow", href: "#/workflows" },
  { key: "archive", label: "Archives", color: "#a3e635", hint: "Kept as it is: nothing unpacks it" },
  { key: "model", label: "Model files", color: "#e879f9", hint: "Weights belong in a model folder, not a bucket", href: "#/models" },
  { key: "other", label: "Other", color: "#94a3b8", hint: "Kept as a file" },
];
export const GROUP: Record<GroupKey, Group> = Object.fromEntries(GROUPS.map((g) => [g.key, g])) as Record<GroupKey, Group>;
export const groupIndex = (key: GroupKey) => GROUPS.findIndex((g) => g.key === key);

export interface Dropped {
  id: string;
  file: File;
  name: string;
  ext: string;
  size: number;
  group: GroupKey;
  /** "PNG image", "CSV table" */
  kind: string;
  /** How the kind was told: by the bytes, the name, or the browser. */
  told: "signature" | "extension" | "browser" | "guess";
  /** "Named .jpg, but its bytes are PNG" */
  mismatch?: string;
  facts: [string, string][];
  /** A table's columns, a zip's first entries, a model file's first tensors. */
  list?: { label: string; items: string[] };
  /** An image's small picture, an object URL revoked when the file leaves the board. */
  preview?: string;
  /** An image's or a video's size in pixels, and a recording's length in seconds: what making it smaller works from. */
  media?: { width?: number; height?: number; duration?: number };
  sha256?: string;
  /** The folders it was in, from where it was dropped or picked: "trip/day1". */
  folder?: string;
  /** Fields of its own for its row in its bucket, set by the admin: a label, a source. */
  fields?: Record<string, string>;
  /** When a photo was taken, and where, as its EXIF says (exif.ts). */
  taken?: string;
  at?: { lat: number; lon: number };
  /** The same bytes as a file dropped before it (one already in its bucket is found by the rules: route/). */
  duplicate?: boolean;
  /** Its facts and hash are read. */
  ready: boolean;
}


// --- Telling the kind ---------------------------------------------------------------------------------------------

/** What a signature or an extension names: the format, its group and its words. */
interface Format {
  format: string;
  group: GroupKey;
  kind: string;
}

const EXT: Record<string, Format> = {};
function ext(names: string, format: string, group: GroupKey, kind: string) {
  for (const n of names.split(" ")) EXT[n] = { format, group, kind };
}
ext("png", "png", "image", "PNG image");
ext("jpg jpeg", "jpeg", "image", "JPEG image");
ext("gif", "gif", "image", "GIF image");
ext("webp", "webp", "image", "WebP image");
ext("avif", "avif", "image", "AVIF image");
ext("heic heif", "heic", "image", "HEIC image");
ext("svg", "svg", "image", "SVG drawing");
ext("bmp", "bmp", "image", "Bitmap image");
ext("tif tiff", "tiff", "image", "TIFF image");
ext("wav", "wav", "audio", "WAV audio");
ext("mp3", "mp3", "audio", "MP3 audio");
ext("flac", "flac", "audio", "FLAC audio");
ext("ogg oga opus", "ogg", "audio", "Ogg audio");
ext("m4a aac", "m4a", "audio", "M4A audio");
ext("mp4 m4v", "mp4", "video", "MP4 video");
ext("mov", "mov", "video", "QuickTime video");
ext("webm mkv", "webm", "video", "WebM video");
ext("avi", "avi", "video", "AVI video");
ext("pdf", "pdf", "document", "PDF document");
ext("docx", "zip", "document", "Word document");
ext("pptx", "zip", "document", "PowerPoint deck");
ext("odt", "zip", "document", "OpenDocument text");
ext("rtf", "text", "document", "Rich text");
ext("epub", "zip", "document", "EPUB book");
ext("csv", "text", "data", "CSV table");
ext("tsv", "text", "data", "TSV table");
ext("jsonl ndjson", "text", "data", "JSON Lines");
ext("json", "text", "data", "JSON");
ext("parquet", "parquet", "data", "Parquet table");
ext("arrow feather", "arrow", "data", "Arrow table");
ext("xlsx", "zip", "data", "Excel workbook");
ext("ods", "zip", "data", "OpenDocument sheet");
ext("sqlite db duckdb", "sqlite", "data", "Database file");
ext("txt log", "text", "text", "Plain text");
ext("md markdown", "text", "text", "Markdown");
ext("html htm", "text", "text", "HTML");
ext("xml", "text", "text", "XML");
ext("yaml yml toml ini cfg env", "text", "text", "Config");
ext("py", "text", "text", "Python");
ext("js mjs ts tsx jsx", "text", "text", "JavaScript / TypeScript");
ext("sql", "text", "text", "SQL");
ext("sh zsh bash", "text", "text", "Shell script");
ext("rs go java c h cpp rb php swift kt", "text", "text", "Source code");
ext("css", "text", "text", "CSS");
ext("zip", "zip", "archive", "ZIP archive");
ext("gz tgz", "gzip", "archive", "Gzip archive");
ext("tar", "tar", "archive", "Tar archive");
ext("7z", "7z", "archive", "7-Zip archive");
ext("rar", "rar", "archive", "RAR archive");
ext("bz2", "bzip2", "archive", "Bzip2 archive");
ext("xz", "xz", "archive", "XZ archive");
ext("safetensors", "safetensors", "model", "Safetensors weights");
ext("gguf", "gguf", "model", "GGUF model");
ext("onnx", "onnx", "model", "ONNX model");
ext("pt pth ckpt", "pickle", "model", "PyTorch weights");

const ascii = (b: Uint8Array, from: number, to: number) => String.fromCharCode(...b.subarray(from, to));

/** The encoding its byte-order mark names, when its bytes are UTF-16 text. */
export function utf16(b: Uint8Array): "utf-16le" | "utf-16be" | null {
  if (b[0] === 0xff && b[1] === 0xfe) return "utf-16le";
  if (b[0] === 0xfe && b[1] === 0xff) return "utf-16be";
  return null;
}

/** The format its first bytes name, if they name one. */
function bySignature(b: Uint8Array): Format | null {
  const at = (from: number, text: string) => ascii(b, from, from + text.length) === text;
  // UTF-16's mark, FF FE, would read as an MP3 frame's start.
  if (utf16(b)) return null;
  if (b[0] === 0x89 && at(1, "PNG")) return { format: "png", group: "image", kind: "PNG image" };
  if (b[0] === 0xff && b[1] === 0xd8 && b[2] === 0xff) return { format: "jpeg", group: "image", kind: "JPEG image" };
  if (at(0, "GIF8")) return { format: "gif", group: "image", kind: "GIF image" };
  if (at(0, "RIFF") && at(8, "WEBP")) return { format: "webp", group: "image", kind: "WebP image" };
  if (at(0, "RIFF") && at(8, "WAVE")) return { format: "wav", group: "audio", kind: "WAV audio" };
  if (at(0, "RIFF") && at(8, "AVI ")) return { format: "avi", group: "video", kind: "AVI video" };
  if (at(0, "%PDF")) return { format: "pdf", group: "document", kind: "PDF document" };
  if (at(0, "PK\x03\x04")) return { format: "zip", group: "archive", kind: "ZIP archive" };
  if (b[0] === 0x1f && b[1] === 0x8b) return { format: "gzip", group: "archive", kind: "Gzip archive" };
  if (at(0, "7z\xbc\xaf\x27\x1c")) return { format: "7z", group: "archive", kind: "7-Zip archive" };
  if (at(0, "Rar!")) return { format: "rar", group: "archive", kind: "RAR archive" };
  if (at(0, "BZh")) return { format: "bzip2", group: "archive", kind: "Bzip2 archive" };
  if (at(0, "\xfd7zXZ")) return { format: "xz", group: "archive", kind: "XZ archive" };
  if (b.length > 262 && at(257, "ustar")) return { format: "tar", group: "archive", kind: "Tar archive" };
  if (at(0, "PAR1")) return { format: "parquet", group: "data", kind: "Parquet table" };
  if (at(0, "ARROW1")) return { format: "arrow", group: "data", kind: "Arrow table" };
  if (at(0, "SQLite format 3")) return { format: "sqlite", group: "data", kind: "SQLite database" };
  if (at(0, "ID3") || (b[0] === 0xff && (b[1] & 0xe0) === 0xe0)) return { format: "mp3", group: "audio", kind: "MP3 audio" };
  if (at(0, "fLaC")) return { format: "flac", group: "audio", kind: "FLAC audio" };
  if (at(0, "OggS")) return { format: "ogg", group: "audio", kind: "Ogg audio" };
  if (b[0] === 0x1a && b[1] === 0x45 && b[2] === 0xdf && b[3] === 0xa3) return { format: "webm", group: "video", kind: "WebM video" };
  if (at(4, "ftyp")) {
    const brand = ascii(b, 8, 12);
    if (brand.startsWith("M4A")) return { format: "m4a", group: "audio", kind: "M4A audio" };
    if (brand === "qt  ") return { format: "mov", group: "video", kind: "QuickTime video" };
    if (brand.startsWith("heic") || brand.startsWith("heix") || brand.startsWith("mif1")) return { format: "heic", group: "image", kind: "HEIC image" };
    if (brand.startsWith("avif")) return { format: "avif", group: "image", kind: "AVIF image" };
    return { format: "mp4", group: "video", kind: "MP4 video" };
  }
  if (at(0, "GGUF")) return { format: "gguf", group: "model", kind: "GGUF model" };
  // safetensors: an 8-byte little-endian header length, then the header's JSON.
  if (b.length > 9 && b[8] === 0x7b && b[6] === 0 && b[7] === 0) return { format: "safetensors", group: "model", kind: "Safetensors weights" };
  return null;
}

/** Whether the first bytes read as text: no NULs, and valid UTF-8. */
function looksLikeText(b: Uint8Array): boolean {
  if (b.includes(0)) return false;
  try {
    new TextDecoder("utf-8", { fatal: true }).decode(b.subarray(0, Math.max(0, b.length - 4)));
    return true;
  } catch {
    return false;
  }
}

function byMime(type: string): Format | null {
  const [top] = type.split("/");
  if (top === "image") return { format: type, group: "image", kind: "Image" };
  if (top === "audio") return { format: type, group: "audio", kind: "Audio" };
  if (top === "video") return { format: type, group: "video", kind: "Video" };
  if (type === "application/pdf") return { format: "pdf", group: "document", kind: "PDF document" };
  if (top === "text") return { format: "text", group: "text", kind: "Text" };
  return null;
}

/** Formats whose bytes are never plain text. */
const BINARY = new Set(["png", "jpeg", "gif", "webp", "avif", "heic", "wav", "mp3", "flac", "ogg", "m4a", "mp4", "mov", "webm", "avi", "pdf", "zip", "gzip", "7z", "rar", "parquet", "arrow", "sqlite", "safetensors", "gguf"]);

let nextId = 0;

/** A file's group and kind, from its first bytes: quick, so the animation starts at once. */
export async function sniff(file: File): Promise<Dropped> {
  const head = new Uint8Array(await file.slice(0, 512).arrayBuffer());
  const extension = file.name.includes(".") ? file.name.split(".").pop()!.toLowerCase() : "";
  const byName = EXT[extension] ?? null;
  let sig = bySignature(head);
  // A zip whose name says what it holds (a .docx, an .xlsx) is that.
  if (sig?.format === "zip" && byName?.format === "zip") sig = byName;
  let told: Dropped["told"] = "guess";
  let found: Format;
  if (sig) [found, told] = [sig, "signature"];
  else if (byName) [found, told] = [byName, "extension"];
  else if (byMime(file.type)) [found, told] = [byMime(file.type)!, "browser"];
  else if (head.length && (utf16(head) || looksLikeText(head))) found = { format: "text", group: "text", kind: "Text" };
  else found = { format: "binary", group: "other", kind: extension ? `.${extension} file` : "Binary file" };

  let mismatch: string | undefined;
  if (sig && byName && byName.format !== sig.format && !(byName.format === "text" && sig.group === "text")) {
    mismatch = `Named .${extension}, but its bytes are ${sig.kind.replace(/ (image|audio|video|archive|table|document)$/, "")}`;
  }
  if (!sig && byName && BINARY.has(byName.format) && head.length && looksLikeText(head)) mismatch = `Named .${extension}, but it is text`;
  if (!sig && byName?.format === "text" && head.length && !utf16(head) && !looksLikeText(head)) mismatch = `Named .${extension}, but it is not text`;
  if (utf16(head) && found.group === "data") mismatch = "UTF-16 text: rows are imported from UTF-8, so save it as UTF-8 first";
  return {
    id: `f${++nextId}`,
    file,
    name: file.name,
    ext: extension,
    size: file.size,
    group: found.group,
    kind: found.kind,
    told,
    mismatch,
    facts: [],
    ready: false,
  };
}

// --- What the board says of files -------------------------------------------------------------------------------------

/** The dropped files by group, in the groups' order, each with its count and bytes. */
export function grouped(items: Dropped[]): { group: Group; items: Dropped[]; bytes: number }[] {
  return GROUPS.map((group) => {
    const its = items.filter((i) => i.group === group.key);
    return { group, items: its, bytes: its.reduce((s, i) => s + i.size, 0) };
  }).filter((g) => g.items.length > 0);
}

/** A file's flags: what an admin would want to know before uploading it. */
export function flags(d: Dropped): string[] {
  const out: string[] = [];
  if (d.mismatch) out.push(d.mismatch);
  if (d.duplicate) out.push("Same bytes as another dropped file");
  if (d.size === 0) out.push("Empty");
  return out;
}

const AS_IS = new Set(["Dimensions", "Frame", "Duration", "Aspect", "Encoding", "Shape", "Types", "Text", "Read", "Playable", "Preview", "Locked"]);
/** A fact as a few words: "240 rows", "1280 × 720", "v1.7". */
function factWords([label, value]: [string, string]): string {
  if (AS_IS.has(label)) return value;
  if (label === "Version") return `v${value}`;
  if (label === "Delimiter") return `${value}-separated`;
  return `${value} ${label.toLowerCase()}`;
}
/** A file's first ``n`` facts, in a line. */
export const factLine = (d: Dropped, n = 3) => d.facts.slice(0, n).map(factWords).join(" · ");
