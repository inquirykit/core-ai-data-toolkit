// What can be made from a card: a row for each step, saying what it takes, which task's models do it, what it asks, and
// how it runs. A new step is a new row: the menu, the card it makes, its panel and the chat read this table. A step
// gives a text, or a file, on a card of its own joined to the cards it was made from.
import type { Schemas } from "../../../shared/api";
import type { GroupKey } from "../read/sniff";
import { fieldsIn } from "./rows";
import { answer, entities, extract, image, transcript, wordsOf, type Runner } from "./run";

/** What a card is to a step: a file's group, or a text. Notes are not read. */
export type Input = GroupKey | "text-card";

export interface StepType {
  action: string;
  /** In the menu. */
  label: string;
  /** Over the card it makes. */
  made: string;
  says: string;
  /** The cards it reads. */
  takes: readonly Input[];
  /** It reads several cards at once: always, or when asked to (else each gets a card); one only otherwise. */
  joins?: "asked" | "always";
  /** The tasks whose models do it, for what it reads; none: no model is needed. */
  tasks(inputs: Input[]): string[];
  /** What the model is asked, to start from; none: it is asked nothing. ``check``: what is wrong with it, or missing.
   * ``fields``: it is a list of fields (rows.ts), which a table's can fill, with an example of one. */
  prompt?: { start: string; label: string; check?(text: string): string | null; fields?: string };
  /** Words on a text's card, rows on one, or a file: what one is called and is until the step has made it. */
  gives: "text" | "rows" | { ext: string; type: string };
  /** What a model server needs to have for it, said when no model here does it. */
  server?: string;
  run: Runner;
}

const SEES: readonly Input[] = ["image"];
const WORDS: readonly Input[] = ["document", "text", "data", "text-card"];

/** Words alone go to a text model; with an image among them, to one that sees. */
const chats = (inputs: Input[]) => (inputs.includes("image") ? ["vision-language"] : ["text-generation", "vision-language"]);

/** Whether a step over several cards makes one card from them all, when ``each`` on its own is asked for or not. */
export const together = (step: StepType, each?: boolean): boolean => step.joins === "always" || (step.joins === "asked" && !each);

export const STEPS: readonly StepType[] = [
  {
    action: "read",
    label: "Read the text in it",
    made: "Read text",
    says: "A vision model writes out the words in a scan or a photo (OCR)",
    takes: SEES,
    tasks: () => ["vision-language"],
    prompt: { start: "Write out all the text in this image, exactly as it is, in reading order. Answer with the text only.", label: "What to read" },
    gives: "text",
    run: answer,
  },
  {
    action: "describe",
    label: "Describe it",
    made: "Description",
    says: "A vision model says what the picture shows",
    takes: SEES,
    tasks: () => ["vision-language"],
    prompt: { start: "Describe this image in a few sentences.", label: "What to describe" },
    gives: "text",
    run: answer,
  },
  {
    action: "transcribe",
    label: "Transcribe it",
    made: "Transcript",
    says: "A speech model writes down what is said in a recording or a video",
    takes: ["audio", "video"],
    tasks: () => ["speech-to-text"],
    gives: "text",
    run: transcript,
  },
  {
    action: "words",
    label: "Take out its text",
    made: "Text",
    says: "The words of a PDF, a Word file or a page, without a model",
    takes: ["document", "text", "data"],
    tasks: () => [],
    gives: "text",
    run: wordsOf,
  },
  {
    action: "summarize",
    label: "Summarize",
    made: "Summary",
    says: "The main points, of one card or of several together",
    takes: [...WORDS, "image"],
    joins: "asked",
    tasks: chats,
    prompt: { start: "Summarize this in a few sentences.", label: "How to summarize" },
    gives: "text",
    run: answer,
  },
  {
    action: "ask",
    label: "Ask about it",
    made: "Answer",
    says: "A question of your own, over one card or several together",
    takes: [...WORDS, "image"],
    joins: "asked",
    tasks: chats,
    prompt: { start: "", label: "Your question", check: (text) => (text.trim() ? null : "Write your question") },
    gives: "text",
    run: answer,
  },
  {
    action: "entities",
    label: "Find names and details",
    made: "Names and details",
    says: "People, organizations, places or personal data, by the model",
    takes: ["text-card", "text", "document"],
    tasks: () => ["token-classification"],
    gives: "text",
    run: entities,
  },
  {
    action: "extract",
    label: "Take fields out into rows",
    made: "Extracted rows",
    says: "A table's row from each card: say which fields, one on each line",
    takes: ["text-card", "text", "document"],
    joins: "always",
    // The service takes a JSON schema for these alone.
    tasks: () => ["text-generation"],
    prompt: {
      start: "",
      label: "The fields, one on each line",
      check: (text) => fieldsIn(text).wrong,
      fields: "supplier\ntotal (number): with tax\ndue_date (date)\npaid (yes or no)",
    },
    gives: "rows",
    run: extract,
  },
  {
    action: "image",
    label: "Make an image from it",
    made: "Image",
    says: "An image model draws what the text says",
    takes: ["text-card"],
    joins: "asked",
    tasks: () => ["image-generation"],
    prompt: { start: "", label: "Added to the text" },
    gives: { ext: "png", type: "image/png" },
    server: "/v1/images/generations",
    run: image,
  },
];

const BY_ACTION = new Map(STEPS.map((s) => [s.action, s]));
/** The step a saved card names; none for one this version of the page does not have. */
export const stepOf = (action: string) => BY_ACTION.get(action);

/** The steps that take every one of ``inputs``. */
export const stepsFor = (inputs: Input[]) => (inputs.length ? STEPS.filter((s) => inputs.every((i) => s.takes.includes(i))) : []);

/** What a step still needs before it can run, in words; null when it can. */
export function missing(step: StepType, inputs: Input[], model: string, prompt: string): string | null {
  if (!inputs.length) return "Join a card to it first";
  if (inputs.some((i) => !step.takes.includes(i))) return "It cannot read one of the cards joined to it";
  if (step.tasks(inputs).length && !model) return "Choose a model";
  return step.prompt?.check?.(prompt) ?? null;
}

type CatalogTask = Schemas["CatalogTask"];

/** The task a model is asked for: the first of the step's that lists it, else the first (an ID entered by hand). */
export const taskOf = (tasks: string[], model: string, catalog: CatalogTask[]) =>
  tasks.find((t) => catalog.some((c) => c.task === t && c.models.some((m) => m.id === model))) ?? tasks[0];
