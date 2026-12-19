// The card a step makes, before the step has run: it stands beside its sources, with what it will hold still to come;
// and cards made again beside themselves.
import { kindByName, type Dropped } from "../read/sniff";
import { NOWHERE } from "../route/rules";
import { extOf, MOST_NAME, stemOf } from "../send/names";
import { cardOf, cardsOf, type Action, type At, type Making, type Session } from "../session";
import { stepOf, type StepType } from "./steps";

/** ``name``, numbered when a card of the desk has it: "scan answer 2.txt". */
function free(s: Session, name: string): string {
  const taken = new Set(cardsOf(s).map((c) => c.name));
  const ext = extOf(name);
  // The copy of a numbered one is the next of the same, where its first is there too: "report 2024" keeps its year.
  const first = stemOf(name).replace(/ \d+$/, "");
  const stem = taken.has(first + ext) ? first : stemOf(name);
  let to = name;
  for (let n = 2; taken.has(to); n++) to = `${stem.slice(0, MOST_NAME - ext.length - ` ${n}`.length)} ${n}${ext}`;
  return to;
}

/** What puts a step's card on the desk: it stays there until the admin gives it a place. ``named``: the card it is
 * named for. */
export function cardActions(s: Session, id: string, step: StepType, making: Making, at: At, named = making.sources[0]): Action[] {
  const of = cardOf(s, named);
  // Rows are of all their cards, and their card's name is what a new table is called.
  const stem = step.gives === "rows" ? step.made : `${of ? stemOf(of.name) : "Desk"} ${step.made.toLowerCase()}`.slice(0, 240);
  const name = free(s, `${stem}.${step.gives === "text" ? "txt" : step.gives === "rows" ? "jsonl" : step.gives.ext}`);
  if (typeof step.gives === "string") return [{ type: "write", card: { id, kind: "text", name, text: "" }, at, making }];
  const { ext, type } = step.gives;
  const file: Dropped = { id, file: new File([], name, { type }), name, size: 0, told: "extension", facts: [], ready: true, away: "gone", ...kindByName(`x.${ext}`, type) };
  return [
    { type: "add", files: [file], at: [at], making },
    { type: "choose", ids: [id], place: NOWHERE },
  ];
}

/** Whether a card can be made again: a text, or one a step makes. A file dropped is the one it is. */
export const copyable = (s: Session, id: string) => s.texts.some((t) => t.id === id) || Boolean(stepOf(s.making.get(id)?.step.action ?? ""));

/** What puts a card like ``id`` on the desk, made from the same cards. ``to``: the ids of the cards copied together and
 * of their copies, so that those of a chain are made from each other. */
export function copyActions(s: Session, id: string, to: ReadonlyMap<string, string>, at: At): Action[] {
  const copy = to.get(id)!;
  const m = s.making.get(id);
  const step = m && stepOf(m.step.action);
  if (step) return cardActions(s, copy, step, { step: m.step, sources: m.sources.map((x) => to.get(x) ?? x), stale: true }, at, m.sources[0]);
  const t = s.texts.find((x) => x.id === id);
  return t ? [{ type: "write", card: { ...t, id: copy, name: t.kind === "note" ? t.name : free(s, t.name) }, at }] : [];
}
