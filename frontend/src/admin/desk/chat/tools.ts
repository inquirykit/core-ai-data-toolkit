// What the chat beside a desk tells its model of the desk, and what the model may propose to do on it: a step, a place, a
// name, a text. A proposal is the admin's to accept; nothing a model says is done by itself. The steps come from the
// step table (steps/steps.ts), so a step added there is one the chat can propose.
import type { Schemas } from "../../../shared/api";
import { fmtBytes } from "../../../shared/format";
import type { Acts } from "../context";
import { choices, NOWHERE, placeLabel, type Known, type Plan } from "../route/rules";
import { named } from "../send/names";
import { asFile, cardOf, cardsOf, type Session } from "../session";
import { inputOf } from "../steps/inputs";
import { stepOf, STEPS, stepsFor, together } from "../steps/steps";

export interface Proposal {
  /** In words, before the button. */
  says: string;
  /** Why it cannot be done; none when it can. */
  refused?: string;
  accept?(acts: Acts): void;
}

/** What a proposal is checked against. */
export interface Board {
  session: Session;
  plan: Plan;
  known: Known;
  selected: ReadonlySet<string>;
}

/** Cards are told to the model by number, in the desk's order: ids are long, and a small model copies them wrongly. */
const inOrder = (s: Session): string[] => cardsOf(s).map((c) => c.id);

const MOST_CARDS = 80;
/** How much of the cards' words goes along, all together and of one. */
const MOST_WORDS = 12_000;
const MOST_OF_ONE = 4_000;

/** The desk in words: its cards, and the words of those selected (of every text, when none is). */
export function deskInWords({ session: s, plan, known, selected }: Board): string {
  const ids = inOrder(s);
  const lines = ids.slice(0, MOST_CARDS).map((id, i) => {
    const d = s.files.find((f) => f.id === id);
    const t = s.texts.find((x) => x.id === id);
    const place = plan.places.find((p) => p.id === plan.routes.get(id)?.place);
    const what = d ? `${d.kind}, ${fmtBytes(d.size)}` : t!.kind;
    const from = s.making.get(id)?.sources.map((x) => `#${ids.indexOf(x) + 1}`).join(", ");
    return `#${i + 1} ${d?.name ?? t!.name} (${what})${from ? `, made from ${from}` : ""}${place ? `, goes to ${place.workspace}/${place.name}` : ""}${selected.has(id) ? " [selected]" : ""}`;
  });
  if (ids.length > MOST_CARDS) lines.push(`and ${ids.length - MOST_CARDS} more`);
  let left = MOST_WORDS;
  const words: string[] = [];
  for (const t of s.texts) {
    if (!t.text || (selected.size && !selected.has(t.id)) || left <= 0) continue;
    const some = t.text.slice(0, Math.min(MOST_OF_ONE, left));
    left -= some.length;
    words.push(`#${ids.indexOf(t.id) + 1} ${t.name}:\n${some}${some.length < t.text.length ? "\n(cut)" : ""}`);
  }
  const places = known.workspaces.flatMap((w) => w.tables.filter((t) => !t.kept).map((t) => `${w.name}/${t.name}${t.bucket ? "" : " (table)"}`));
  return [
    `The desk "${s.title}" has ${ids.length} cards:`,
    ...lines,
    places.length ? `Buckets and tables: ${places.slice(0, 40).join(", ")}` : "There is no bucket yet.",
    ...(words.length ? ["", "The words of the cards:", ...words] : []),
  ].join("\n");
}

/** ``tools``: the model takes them, so it can propose; one that sees takes none (POST /v1/chat/completions refuses them). */
export const system = (tools: boolean) =>
  "You help with a desk: a board of cards (files, texts, notes) that can be turned into other cards and sent to buckets or tables. Answer in a few plain sentences. " +
  (tools
    ? "When the user wants something done on the desk, call a tool: each call is shown to them to accept. You see the words of text cards only, not files: to look into a file, propose a step."
    : "You see the words of text cards only, not files. You cannot change the desk: say what the user could do on it.");

/** The cards a call names, as its tool works on them. */
interface Named {
  ids: string[];
  /** Their names, in words. */
  names: string;
  board: Board;
}

/** A thing the model may propose: how it is told of it, and what a call of it would do, or why it cannot. */
interface DeskTool {
  name: string;
  description: string;
  properties: Record<string, unknown>;
  required: string[];
  /** It puts something new on the desk, so it names no card there. */
  alone?: boolean;
  propose(args: Record<string, unknown>, on: Named): Proposal;
}

const CARDS = { type: "array", items: { type: "integer" }, description: "The cards' numbers" };

const DESK_TOOLS: readonly DeskTool[] = [
  {
    name: "run_step",
    description: `Make a new card from cards. ${STEPS.map((s) => `${s.action}: ${s.says}`).join(". ")}`,
    properties: { step: { type: "string", enum: STEPS.map((s) => s.action) }, cards: CARDS, each: { type: "boolean", description: "A card from each of them, rather than one from them all" }, prompt: { type: "string", description: `What to ask, for the steps that ask; leave it out for the usual. ${STEPS.flatMap((s) => (s.prompt?.fields ? [`For ${s.action}, the fields, one on each line as here:\n${s.prompt.fields}`] : [])).join("\n")}` } },
    required: ["step", "cards"],
    propose(args, { ids, names, board }) {
      const step = stepOf(String(args.step));
      const each = args.each === true && ids.length > 1 && step !== undefined && !together(step, true);
      const says = `${step?.label ?? String(args.step)}${each ? ", each on its own" : ""}: ${names}`;
      if (!step) return { says, refused: "There is no such step" };
      const inputs = ids.map((id) => inputOf(board.session, id));
      if (inputs.includes(null) || !stepsFor(inputs.filter((i) => i !== null)).includes(step)) return { says, refused: "That step does not read this kind of card" };
      const prompt = typeof args.prompt === "string" && args.prompt.trim() ? args.prompt : undefined;
      return { says: prompt && step.prompt ? `${says} (“${prompt.slice(0, 120)}”)` : says, accept: (acts) => acts.make(step, ids, { prompt, each }) };
    },
  },
  {
    name: "set_target",
    description: "Choose the bucket or table cards are sent to, or 'desk' to keep them on the desk",
    properties: { cards: CARDS, target: { type: "string", description: "workspace/name, or desk" } },
    required: ["cards", "target"],
    propose(args, { ids, names, board: { session, known } }) {
      const target = String(args.target ?? "");
      if (target === "desk") return { says: `Keep ${names} on the desk`, accept: (acts) => acts.dispatch({ type: "choose", ids, place: NOWHERE }) };
      const open = cardsOf(session)
        .filter((c) => ids.includes(c.id))
        .map((c) => choices("file" in c ? c : asFile(c), known));
      const place = open[0].find((p) => `${p.workspace}/${p.name}` === target && open.every((places) => places.some((x) => x.id === p.id)));
      if (!place) return { says: `Send ${names} to ${target}`, refused: "They cannot go there, or it is not there" };
      return { says: `Send ${names} to ${placeLabel(place)}`, accept: (acts) => acts.dispatch({ type: "choose", ids, place: place.id }) };
    },
  },
  {
    name: "rename_card",
    description: "Give a card another name",
    properties: { card: { type: "integer" }, name: { type: "string" } },
    required: ["card", "name"],
    propose(args, { ids: [id], names, board }) {
      const card = cardOf(board.session, id)!;
      const stem = String(args.name ?? "").replace(/\.[A-Za-z0-9]{1,5}$/, "").trim();
      if (!stem) return { says: `Rename ${names}`, refused: "It gave no name" };
      const to = named("file" in card ? card : asFile(card), stem);
      return { says: `Rename ${names} to ${to}`, accept: (acts) => acts.dispatch({ type: "rename", names: [[id, to]] }) };
    },
  },
  {
    name: "write_text",
    description: "Put a text on the desk as a new card",
    properties: { text: { type: "string" } },
    required: ["text"],
    alone: true,
    propose(args) {
      const text = String(args.text ?? "").trim();
      if (!text) return { says: "Put a text on the desk", refused: "It gave no text" };
      return { says: `Put a text on the desk: “${text.slice(0, 120)}${text.length > 120 ? "…" : ""}”`, accept: (acts) => acts.write("text", undefined, text) };
    },
  },
];

/** The same, as the models' API takes them. */
export const TOOLS: Schemas["Tool"][] = DESK_TOOLS.map(({ name, description, properties, required }) => ({
  type: "function",
  function: { name, description, parameters: { type: "object", properties, required } },
}));

/** One call of a model as a proposal: what it would do, or why it cannot. */
function proposal(name: string, args: Record<string, unknown>, board: Board): Proposal {
  const tool = DESK_TOOLS.find((t) => t.name === name);
  if (!tool) return { says: name, refused: "There is nothing of that name to do here" };
  if (tool.alone) return tool.propose(args, { ids: [], names: "", board });
  const order = inOrder(board.session);
  const numbers = (Array.isArray(args.cards) ? args.cards : [args.card]).map(Number);
  const ids = numbers.map((n) => order[n - 1]);
  const lost = numbers.find((_, i) => !ids[i]);
  if (lost !== undefined || !ids.length) return { says: name.replace(/_/g, " "), refused: `There is no card #${lost ?? "?"}` };
  const all = cardsOf(board.session);
  return tool.propose(args, { ids, names: ids.map((id) => all.find((c) => c.id === id)!.name).join(", "), board });
}

/** The calls of a reply as proposals; one whose arguments are not JSON is refused, not dropped. */
export function proposals(calls: unknown, board: Board): Proposal[] {
  if (!Array.isArray(calls)) return [];
  return (calls as { function?: { name?: string; arguments?: unknown } }[]).map(({ function: f }) => {
    const name = f?.name ?? "";
    try {
      const args = typeof f?.arguments === "string" ? (JSON.parse(f.arguments) as unknown) : f?.arguments;
      return proposal(name, (args ?? {}) as Record<string, unknown>, board);
    } catch {
      return { says: name.replace(/_/g, " "), refused: "What it asked for could not be read" };
    }
  });
}
