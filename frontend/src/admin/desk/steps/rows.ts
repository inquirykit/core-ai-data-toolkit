// Rows taken out of texts. The fields asked for are written one on each line ("total (number): what is to be paid"); a
// model's answer is made into their kinds; and the rows are kept as JSON Lines in a text's card (named .jsonl), where
// the admin corrects them and from where a table takes them.

export type Value = string | number | boolean | null;
/** ``id`` is the row's own in its table, made from its card's and its source's, so that sent again it replaces itself.
 * Nothing else is put beside the fields asked for: a strict table would refuse it. */
export type Row = Record<string, Value>;

interface Kind {
  /** What it is called on a field's line, the first as it is written there. */
  words: readonly string[];
  /** What a model may answer for it. A small one writes "1,200.50" for a number: so a text too, read here. */
  json: readonly string[];
  /** A table's field type that is this, where there is one. */
  type?: string;
  /** Said to the model with the field. */
  how?: string;
  /** What is answered as this kind; undefined when it is not one, or could be read two ways. */
  read(v: string | number | boolean): Value | undefined;
}

/** A word after a number that makes it another: 3.5 million. */
const TIMES = /^\s*(?:k|m|mn|mio|mln|bn|mlrd|thousand|million|billion)(?!\p{L})/iu;

/** The one number said in a text: 1,200.50 and 1.200,50 and € 1 200,5. None when there are two or it is part of a word
 * (INV-2024), and none for 1.200 and 1,200, which one country writes for a thousand times what another does. */
export function numberIn(v: string | number | boolean): number | undefined {
  if (typeof v !== "string") return typeof v === "number" ? v : undefined;
  const [found, ...more] = v.matchAll(/(?:(?<![\p{L}\d])[.,])?\d(?:[\d.,\s'’]*\d)?/gu);
  if (!found || more.length) return undefined;
  const [before, after] = [v.slice(0, found.index), v.slice(found.index + found[0].length)];
  // (5), ($5) and 5- are how books write -5, and "Total - 5" may be either.
  if (/\p{L}[-−]?$/u.test(before) || TIMES.test(after) || /^\s*[-−]/.test(after)) return undefined;
  if (/\([-−\s\p{Sc}]*$/u.test(before) && /^[\s\p{Sc}]*\)/u.test(after)) return undefined;
  const minus = /[-−](\s*)\p{Sc}?\s*$/u.exec(before);
  if (minus?.[1] && /\p{L}/u.test(before)) return undefined;
  const n = digitsOf(found[0]);
  return n === undefined ? undefined : minus ? -n : n;
}

function digitsOf(s: string): number | undefined {
  if (/^[1-9]\d{0,2}[.,]\d{3}$/.test(s)) return undefined;
  if (/^\d*(?:[.,]\d+)?$/.test(s)) return Number(s.replace(",", "."));
  const [, whole, by, part] = /^(\d{1,3}(?:([\s'’.,])\d{3})(?:\2\d{3})*)(?:[.,](\d+))?$/.exec(s) ?? [];
  if (!whole || (part && s[whole.length] === by)) return undefined;
  return Number(`${whole.replace(/\D/g, "")}.${part ?? 0}`);
}

/** A day there is, as YYYY-MM-DD. */
const isDay = (s: string) => /^\d{4}-\d\d-\d\d$/.test(s) && !Number.isNaN(Date.parse(s)) && new Date(s).toISOString().startsWith(s);

const YES_NO = new Map([["true", true], ["yes", true], ["1", true], ["false", false], ["no", false], ["0", false]]);

const TEXT: Kind = { words: ["text", "string"], json: ["string", "number", "null"], type: "string", read: (v) => String(v).trim() };
const NUMBER: Kind = { words: ["number", "amount", "decimal"], json: ["number", "string", "null"], type: "number", read: numberIn };
const WHOLE: Kind = {
  words: ["whole number", "integer"],
  json: ["integer", "string", "null"],
  type: "integer",
  read: (v) => {
    const n = numberIn(v);
    return Number.isSafeInteger(n) ? n : undefined;
  },
};
const DATE: Kind = {
  words: ["date"],
  json: ["string", "null"],
  how: "as YYYY-MM-DD",
  read: (v) => {
    const day = String(v).trim();
    return isDay(day) ? day : undefined;
  },
};
const YES: Kind = { words: ["yes or no", "yes/no", "boolean"], json: ["boolean", "string", "null"], type: "boolean", how: "true or false", read: (v) => YES_NO.get(String(v).trim().toLowerCase()) };
const KINDS: readonly Kind[] = [TEXT, NUMBER, WHOLE, DATE, YES];

/** The kind of a value whose field is not asked for any more. */
export const kindOf = (v: Value | undefined): Kind => (typeof v === "number" ? NUMBER : typeof v === "boolean" ? YES : TEXT);

/** What an admin typed, as a kind: their dot is a decimal point, where a text's could be either. */
export const typedAs = (kind: Kind, s: string): Value | undefined => (s.trim() ? kind.read(kind !== TEXT && /^-?\d*\.?\d+$/.test(s.trim()) ? Number(s) : s) : null);

export interface Field {
  name: string;
  kind: Kind;
  says: string;
}

const NAME = /^[A-Za-z][A-Za-z0-9_]{0,127}$/;
/** A name as a table takes it: one that is one already stays; "Due date" is due_date, "Mokėtojas" moketojas. */
const nameOf = (said: string) =>
  NAME.test(said)
    ? said
    : said
        .normalize("NFKD")
        .replace(/\p{M}/gu, "")
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "_")
        .replace(/^_+|_+$/g, "");

/** The fields written in ``text``, one on each line, or what is wrong with them. */
export function fieldsIn(text: string): { fields: Field[]; wrong: string | null } {
  const fields: Field[] = [];
  const no = (wrong: string) => ({ fields, wrong });
  for (const line of text.split("\n").map((l) => l.trim()).filter(Boolean)) {
    const [, said = "", of, says = ""] = /^(.+?)\s*(?:\(([^()]*)\))?\s*(?::\s*(.*))?$/.exec(line) ?? [];
    // Two fields on one line, or a sentence, would otherwise be one field with a long name.
    const name = /[^\p{L}\p{M}\d _-]/u.test(said) ? "" : nameOf(said);
    const kind = of === undefined ? TEXT : KINDS.find((k) => k.words.includes(of.trim().toLowerCase()));
    if (!NAME.test(name)) return no(`“${said || line}” cannot name a field: write one on each line, as name (kind): what it is`);
    if (!kind) return no(`${name}: (${of}) is no kind. Use ${KINDS.map((k) => k.words[0]).join(", ")}`);
    if (name.toLowerCase() === "id") return no("id is the row's own: give the field another name");
    if (fields.some((f) => f.name.toLowerCase() === name.toLowerCase())) return no(`${name} is there twice`);
    fields.push({ name, kind, says });
  }
  return { fields, wrong: fields.length ? null : "Write the fields to take, one on each line" };
}

/** A table's fields as they are written on lines; those that hold no plain value are left out. */
export const linesOf = (fields: readonly { name: string; type: string; list?: boolean }[]): string =>
  fields
    .flatMap((f) => {
      const kind = f.list ? undefined : f.type === "any" ? TEXT : KINDS.find((k) => k.type === f.type);
      return kind ? [kind === TEXT ? f.name : `${f.name} (${kind.words[0]})`] : [];
    })
    .join("\n");

/** What a model is asked, over a text put after it. */
export const asking = (fields: readonly Field[]): string =>
  [
    "Take these fields out of the text below. Answer with one JSON object that has these names, and null for what the text does not say.",
    ...fields.map((f) => `- ${f.name} (${[f.kind.words[0], f.kind.how].filter(Boolean).join(", ")})${f.says ? `: ${f.says}` : ""}`),
    "",
    "The text:",
  ].join("\n");

/** The JSON Schema of its answer. A field left out is one not found, so none is required. */
export const schemaOf = (fields: readonly Field[]) => ({ type: "object", properties: Object.fromEntries(fields.map((f) => [f.name, { type: f.kind.json }])) });

/** A model's answer as a row's values, and the fields whose answer was not of their kind: left empty. */
export function valuesOf(answer: Readonly<Record<string, unknown>>, fields: readonly Field[]): { values: Row; odd: string[] } {
  const odd: string[] = [];
  const values = Object.fromEntries(
    fields.map(({ name, kind }) => {
      const v = Object.hasOwn(answer, name) ? answer[name] : null;
      if (v === null || v === undefined || v === "") return [name, null];
      const read = typeof v === "object" ? undefined : kind.read(v as string | number | boolean);
      if (read === undefined) odd.push(name);
      return [name, read ?? null];
    }),
  );
  return { values, odd };
}

/** Whether a text's card holds rows. */
export const holdsRows = (name: string) => name.endsWith(".jsonl");

export const writeRows = (rows: readonly Row[]): string => rows.map((r) => JSON.stringify(r)).join("\n");

/** The rows of a card; a line that is none is left out. */
export function readRows(text: string): Row[] {
  return text.split("\n").flatMap((line) => {
    try {
      const row = JSON.parse(line) as unknown;
      return row && typeof row === "object" && !Array.isArray(row) ? [row as Row] : [];
    } catch {
      return [];
    }
  });
}

/** The columns of rows, but for their ids. */
export const columnsOf = (rows: readonly Row[]): string[] => [...new Set(rows.flatMap(Object.keys))].filter((c) => c !== "id");

const BETWEEN = "_";
export const rowId = (card: string, source: string) => card + BETWEEN + source;
/** The card a row was taken from. */
export const sourceOf = (row: Row): string => String(row.id ?? "").split(BETWEEN)[1] ?? "";
