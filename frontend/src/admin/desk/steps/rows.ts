// Rows taken out of texts. The fields asked for are written one on each line ("total (number): what is to be paid"); a
// model's answer is made into their kinds; and the rows are kept as JSON Lines in a text's card (named .jsonl), where
// the admin corrects them and from where a table takes them.

export type Value = string | number | boolean | null;
/** ``id`` is the row's own in its table, made from its card and its source's, so that sent again it replaces itself. */
export type Row = Record<string, Value>;

interface Kind {
  /** What it is called on a field's line, the first as it is written there. */
  words: readonly string[];
  /** What a model may answer for it. A small one writes "1,200.50" for a number: so a text too, read here. */
  json: readonly string[];
  /** A table's field type that is this. */
  type: string;
  /** Said to the model with the field. */
  how?: string;
  /** What is answered, or typed, as this kind; undefined when it is not one. */
  read(v: string | number | boolean): Value | undefined;
}

/** A number in a text: its thousands grouped by a space or ', or by a comma or a dot, whichever is not its decimal one. */
const NUMBER = /(?:(?<![\p{L}\d])[-−])?(?:\d{1,3}(?:[\s'’]\d{3})+(?:[.,]\d+)?|\d(?:[\d.,]*\d)?|(?<![\p{L}\d.,])[.,]\d+)/gu;

/** The one number said in a text: 1,200.50 and 1.200,50 and € 1 200,5. None when there are two, which may be a date.
 * One comma before three digits groups them (1,200), and one dot is a decimal point (1.200): so JSON writes it. */
export function numberIn(v: string | number | boolean): number | undefined {
  if (typeof v !== "string") return typeof v === "number" ? v : undefined;
  const found = v.match(NUMBER) ?? [];
  if (found.length !== 1) return undefined;
  const s = found[0].replace("−", "-").replace(/[\s'’]/g, "");
  const [dots, commas] = [s.split(".").length - 1, s.split(",").length - 1];
  let decimal = "";
  if (dots && commas) decimal = s.lastIndexOf(".") > s.lastIndexOf(",") ? "." : ",";
  else if (dots === 1) decimal = ".";
  else if (commas === 1 && !/^-?[1-9]\d{0,2},\d{3}$/.test(s)) decimal = ",";
  const plain = [...s].filter((c) => /[\d-]/.test(c) || c === decimal).join("").replace(",", ".");
  return /^-?(\d+(\.\d+)?|\.\d+)$/.test(plain) ? Number(plain) : undefined;
}

const KINDS: readonly Kind[] = [
  { words: ["text", "string"], json: ["string", "number", "null"], type: "string", read: (v) => String(v).trim() },
  { words: ["number", "amount", "decimal"], json: ["number", "string", "null"], type: "number", read: numberIn },
  {
    words: ["whole number", "integer"],
    json: ["integer", "string", "null"],
    type: "integer",
    read: (v) => {
      const n = numberIn(v);
      return Number.isSafeInteger(n) ? n : undefined;
    },
  },
  { words: ["date"], json: ["string", "null"], type: "", how: "as YYYY-MM-DD", read: (v) => String(v).trim() },
  {
    words: ["yes or no", "yes/no", "boolean"],
    json: ["boolean", "string", "null"],
    type: "boolean",
    how: "true or false",
    read: (v) => ({ true: true, yes: true, "1": true, false: false, no: false, "0": false })[String(v).trim().toLowerCase()],
  },
];
const TEXT = KINDS[0];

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
    const name = nameOf(said);
    const kind = of === undefined ? TEXT : KINDS.find((k) => k.words.includes(of.trim().toLowerCase()));
    if (!NAME.test(name)) return no(`“${said || line}” cannot name a field: use letters, digits and underscores, starting with a letter`);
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

/** The JSON object in a model's answer: some put it in a fenced block, or a word before it. */
export function objectIn(answer: string): Record<string, unknown> {
  try {
    const found = JSON.parse(answer.slice(answer.indexOf("{"), answer.lastIndexOf("}") + 1)) as unknown;
    if (found && typeof found === "object") return found as Record<string, unknown>;
  } catch {
    // Said below.
  }
  throw new Error("the model did not answer with fields");
}

/** A model's answer as a row's values, and the fields whose answer was not of their kind: left empty. */
export function valuesOf(answer: Readonly<Record<string, unknown>>, fields: readonly Field[]): { values: Row; odd: string[] } {
  const odd: string[] = [];
  const values = Object.fromEntries(
    fields.map(({ name, kind }) => {
      const v = answer[name];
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
