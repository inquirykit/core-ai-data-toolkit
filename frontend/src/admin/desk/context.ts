// What every part of an open desk reads: its state and what is worked out from it (where each card goes, what each
// version came to, what the service holds), and the ways to change it. Desk.tsx gives both. The acts are apart from the
// rest and never change, so a card on the board, which needs only them, is not drawn again when another card changes.
import { createContext, useContext, type Dispatch } from "react";
import type { Schemas } from "../../shared/api";
import type { Dropped } from "./read/sniff";
import type { Known, Plan } from "./route/rules";
import type { Action, At, Session } from "./session";
import type { DeskInfo } from "./spec";
import type { Defaults, Squeezed } from "./shrink/targets";
import type { StepType } from "./steps/steps";

/** What the New bucket dialog is opened for: the cards to send there. */
export interface Ask {
  ids: string[];
}

/** What can be done on a desk, the same for as long as it is open. */
export interface Acts {
  dispatch: Dispatch<Action>;
  /** Opens the New bucket dialog. */
  ask(a: Ask): void;
  /** Opens the rows of a card, to correct them. */
  checkRows(id: string): void;
  /** Puts files on the desk: around a point of the board, else in its free part. */
  add(files: File[], how?: { folders?: ReadonlyMap<File, string>; at?: At; here?: Dropped["here"] }): Promise<void>;
  /** A text or a note to write in. */
  write(kind: "text" | "note", at?: At, text?: string): void;
  /** Takes cards off the desk, with a way back. */
  remove(ids: string[]): void;
  /** Makes a step's card (one from all of ``ids`` when the step reads several, unless ``each``; else one from each), and
   * runs it when nothing is left to choose. */
  make(step: StepType, ids: string[], how?: { prompt?: string; at?: At; each?: boolean }): void;
  /** Cards like these beside them: a text with its words, a step's card not run yet, to be asked otherwise. */
  duplicate(ids: string[]): void;
  /** Runs a card's step, after those it is made from that are out of date. */
  run(id: string): void;
  stop(id: string): void;
  /** Reads a sent file back from its bucket. */
  fetchSent(id: string): void;
  /** The cards selected, and no others. */
  select(ids: string[]): void;
}

export type ChatLink = DeskInfo["chat"];

export interface Desk extends Acts {
  id: string;
  session: Session;
  plan: Plan;
  known: Known;
  /** The models the service lists, by task. */
  catalog: Schemas["CatalogTask"][];
  /** The choices remembered in this browser. */
  defaults: Defaults;
  setDefaults(d: Defaults): void;
  /** What making each file's open version came to. */
  shrunk: ReadonlyMap<string, Squeezed>;
  /** Whether a file's version is sent with its original. */
  keep(d: Dropped): boolean;
  selected: ReadonlySet<string>;
  /** Files are going up: where they go cannot be changed. */
  sending: boolean;
  /** The conversation beside the desk, and its model. */
  chat: ChatLink;
  setChat(chat: ChatLink): void;
}

export const DeskContext = createContext<Desk | null>(null);
export const ActsContext = createContext<Acts | null>(null);

function given<T>(value: T | null): T {
  if (!value) throw new Error("Outside an open desk: Desk.tsx gives it");
  return value;
}
export const useDesk = (): Desk => given(useContext(DeskContext));
export const useActs = (): Acts => given(useContext(ActsContext));
