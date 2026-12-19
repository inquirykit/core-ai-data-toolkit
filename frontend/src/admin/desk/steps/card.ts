// The card a step makes, before the step has run: it stands beside its sources, with what it will hold still to come.
import { kindByName, type Dropped } from "../read/sniff";
import { NOWHERE } from "../route/rules";
import { stemOf } from "../send/names";
import { cardOf, type Action, type At, type Making, type Session } from "../session";
import type { StepType } from "./steps";

/** What puts a step's card on the desk: it stays there until the admin gives it a place. */
export function cardActions(s: Session, id: string, step: StepType, making: Making, at: At): Action[] {
  const of = cardOf(s, making.sources[0]);
  const name = `${of ? stemOf(of.name) : "Desk"} ${step.made.toLowerCase()}`.slice(0, 240);
  if (step.gives === "text") return [{ type: "write", card: { id, kind: "text", name: `${name}.txt`, text: "" }, at, making }];
  const { ext, type } = step.gives;
  const file: Dropped = { id, file: new File([], `${name}.${ext}`, { type }), name: `${name}.${ext}`, size: 0, told: "extension", facts: [], ready: true, away: "gone", ...kindByName(`x.${ext}`, type) };
  return [
    { type: "add", files: [file], at: [at], making },
    { type: "choose", ids: [id], place: NOWHERE },
  ];
}
