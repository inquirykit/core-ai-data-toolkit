// The menus a card opens, the same on the board and in the panel: where it goes, what can be made from it, and the
// versions of a file. What each lists is worked out when it opens, not for every card on the board.
import type { ReactNode } from "react";
import { Check, FolderPlus, Minus } from "lucide-react";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { fmtInt } from "../../../shared/format";
import { useActs, useDesk } from "../context";
import type { Dropped } from "../read/sniff";
import { choices, NOWHERE, type Place, type PlaceKind } from "../route/rules";
import { asFile } from "../session";
import { OFFERED, SAYS, settingWords, versionName, type Squeezable } from "../shrink/targets";
import { inputOf } from "../steps/inputs";
import { stepsFor, together } from "../steps/steps";

const KIND_WORD: Record<PlaceKind, string> = { bucket: "", table: "its rows", "new-table": "its rows, new" };

function Menu({ trigger, label, children, align = "start" }: { trigger: ReactNode; label: string; children: ReactNode; align?: "start" | "end" }) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>{trigger}</DropdownMenuTrigger>
      <DropdownMenuContent align={align} aria-label={label} className="max-h-80 max-w-80 min-w-52">
        {children}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** Where every one of ``ids`` could go, under their workspaces; a new bucket; or nowhere. */
function Targets({ ids }: { ids: string[] }) {
  const { session, known, plan } = useDesk();
  const { dispatch, ask } = useActs();
  const asked = new Set(ids);
  const cards: Dropped[] = [...session.files, ...session.texts.map(asFile)].filter((d) => asked.has(d.id));
  const open = cards.map((d) => choices(d, known));
  // How many of the cards each place takes: those that take all are offered.
  const takes = new Map<string, number>();
  for (const p of open.flat()) takes.set(p.id, (takes.get(p.id) ?? 0) + 1);
  const common = (open[0] ?? []).filter((p) => takes.get(p.id) === cards.length);
  const by = new Map<string, Place[]>();
  for (const p of common) by.set(p.workspace, [...(by.get(p.workspace) ?? []), p]);
  const now = new Set(ids.map((id) => plan.routes.get(id)?.place ?? NOWHERE));
  const mark = (id: string) => <Check className={now.size === 1 && now.has(id) ? "" : "invisible"} aria-hidden="true" />;
  return (
    <>
      <DropdownMenuItem onSelect={() => dispatch({ type: "choose", ids, place: NOWHERE })}>
        {mark(NOWHERE)} Stays on the desk <Minus className="ml-auto" aria-hidden="true" />
      </DropdownMenuItem>
      {[...by].map(([workspace, places]) => (
        <div key={workspace} role="group" aria-label={workspace}>
          <div className="px-2 pt-2 pb-1 text-xs text-muted-foreground">{workspace}</div>
          {places.map((p) => (
            <DropdownMenuItem key={p.id} onSelect={() => dispatch({ type: "choose", ids, place: p.id })}>
              {mark(p.id)} <span className="truncate">{p.name}</span>
              {KIND_WORD[p.kind] && <span className="ml-auto text-xs text-muted-foreground">{KIND_WORD[p.kind]}</span>}
            </DropdownMenuItem>
          ))}
        </div>
      ))}
      <div className="my-1 border-t" />
      <DropdownMenuItem onSelect={() => ask({ ids })}>
        <FolderPlus aria-hidden="true" /> New bucket…
      </DropdownMenuItem>
    </>
  );
}

export const TargetMenu = ({ ids, trigger }: { ids: string[]; trigger: ReactNode }) => (
  <Menu trigger={trigger} label="Where it goes">
    <Targets ids={ids} />
  </Menu>
);

/** The steps that take every one of ``ids``, each with what it does; one that reads several, also card by card. */
export function StepItems({ ids, at }: { ids: string[]; at?: { x: number; y: number } }) {
  const { session } = useDesk();
  const { make } = useActs();
  const inputs = ids.map((id) => inputOf(session, id));
  const steps = inputs.includes(null) ? [] : stepsFor(inputs.filter((i) => i !== null));
  if (!steps.length) return <p className="px-2 py-1.5 text-sm text-muted-foreground">{ids.length > 1 ? "Nothing takes all of these together" : "Nothing can be made from this kind of card yet"}</p>;
  const many = ids.length > 1;
  return steps
    .flatMap((s) => (many && s.joins === "asked" ? [false, true] : [undefined]).map((each) => ({ s, each })))
    .map(({ s, each }) => (
      <DropdownMenuItem key={`${s.action} ${each}`} className="grid gap-0.5" onSelect={() => make(s, ids, { at, each })}>
        <span>
          {s.label}
          {each !== undefined && (each ? ", each on its own" : ", all together")}
        </span>
        <span className="text-xs text-muted-foreground">{!many ? s.says : together(s, each) ? "One card from them all" : `${fmtInt(ids.length)} cards, one from each`}</span>
      </DropdownMenuItem>
    ));
}

export const StepMenu = ({ ids, trigger }: { ids: string[]; trigger: ReactNode }) => (
  <Menu trigger={trigger} label="Make something from it">
    <StepItems ids={ids} />
  </Menu>
);

/** The versions a file can be given. */
export function VersionMenu({ id, kind, trigger }: { id: string; kind: Squeezable; trigger: ReactNode }) {
  const { dispatch } = useActs();
  return (
    <Menu trigger={trigger} label="Add a version">
      {OFFERED[kind].map((s) => (
        <DropdownMenuItem key={versionName(s)} className="grid gap-0.5" onSelect={() => dispatch({ type: "version", id, setting: s })}>
          <span>{versionName(s)}</span>
          <span className="text-xs text-muted-foreground">{s.level === "custom" ? (kind === "image" ? settingWords(kind, s) : "Keep only a part: choose which in the panel") : SAYS[kind][s.level]}</span>
        </DropdownMenuItem>
      ))}
    </Menu>
  );
}
