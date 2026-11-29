// What every part of the board reads: the upload's session and the plan made from it, what the service holds, the
// size choices and what they came to, and the ways to change them (the New bucket dialog among them). Given by
// Stage.tsx.
import { createContext, useContext, type Dispatch } from "react";
import type { Dropped } from "../read/sniff";
import type { Known, Place, Plan } from "../route/rules";
import type { Action, Session } from "../session";
import type { Defaults, Squeezed } from "../shrink/targets";
import type { Ask } from "./bucket";

export interface Upload {
  session: Session;
  dispatch: Dispatch<Action>;
  /** Opens the New bucket dialog: for these files, or to rename a new bucket. */
  ask(a: Ask): void;
  plan: Plan;
  known: Known;
  /** The boxes shown, in their order. */
  places: Place[];
  /** The choice for each kind of file, remembered in this browser. */
  defaults: Defaults;
  setDefaults(d: Defaults): void;
  /** What making each file smaller came to. */
  shrunk: ReadonlyMap<string, Squeezed>;
  /** Whether a file made smaller is sent with its original. */
  keep(d: Dropped): boolean;
  /** Files are going up: nothing can be moved. */
  sending: boolean;
}

export const UploadContext = createContext<Upload | null>(null);

export function useUpload(): Upload {
  const upload = useContext(UploadContext);
  if (!upload) throw new Error("useUpload() outside the upload board: Stage.tsx gives it");
  return upload;
}
