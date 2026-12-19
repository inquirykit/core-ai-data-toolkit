// The panel at the board's right, for the card or cards selected: one file's name, where it goes, its versions and what it
// is; the step that makes a card, with its model and what it is asked; what can be made from what is selected; and, for
// several, what can be done with them all at once.
import { useState, type ReactNode } from "react";
import { ChevronDown, Copy, Plus, Sparkles, Table2, Trash2, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { fmtBytes, plural } from "../../../shared/format";
import { StepMenu, TargetMenu } from "../board/menus";
import { useDesk } from "../context";
import { GroupIcon, Part } from "../parts";
import { flags, GROUP, type Dropped } from "../read/sniff";
import { placeLabel } from "../route/rules";
import { asFile, type TextCard } from "../session";
import { NOUN, OFFERED, squeezable, versionName, type Squeezable } from "../shrink/targets";
import { VersionTab } from "./compare";
import { Details } from "./details";
import { FieldsFor } from "./fields";
import { NameField, RenameMany } from "./rename";
import { LeaveOutWhere } from "./sizes";
import { StepParts } from "./step";
import { copyable } from "../steps/card";
import { holdsRows } from "../steps/rows";

type Tab = "card" | "version" | "details";

export function Panel() {
  const { session, selected, select } = useDesk();
  // The tab stays as it was from one file to the next.
  const [tab, setTab] = useState<Tab>("card");
  const files = session.files.filter((d) => selected.has(d.id));
  const texts = session.texts.filter((t) => selected.has(t.id));
  const count = files.length + texts.length;
  if (!count) return null;
  return (
    <aside aria-label="Selected" className="absolute top-3 right-3 bottom-16 z-20 flex w-80 max-w-[calc(100%-1.5rem)] flex-col overflow-hidden rounded-lg border bg-card text-sm shadow-lg">
      <Button type="button" variant="ghost" size="icon-sm" aria-label="Close" className="absolute top-2 right-2 z-10" onClick={() => select([])}>
        <X aria-hidden="true" />
      </Button>
      {count > 1 ? <Many files={files} texts={texts} /> : files.length ? <OneFile key={files[0].id} d={files[0]} tab={tab} onTab={setTab} /> : <OneText key={texts[0].id} t={texts[0]} />}
    </aside>
  );
}

const Scroll = ({ children }: { children: ReactNode }) => <div className="grid min-h-0 flex-1 content-start gap-5 overflow-y-auto p-4">{children}</div>;

function OneFile({ d, tab, onTab }: { d: Dropped; tab: Tab; onTab(t: Tab): void }) {
  const { session, plan } = useDesk();
  const kind = d.away ? null : squeezable(d);
  const open = tab === "version" && !kind ? "card" : tab;
  const place = plan.places.find((p) => p.id === plan.routes.get(d.id)?.place);
  return (
    <>
      <header className="grid shrink-0 gap-2 border-b px-4 pt-3 pb-2">
        <div className="flex min-w-0 items-start gap-1.5">
          <GroupIcon group={d.group} color={GROUP[d.group].color} className="mt-0.5" />
          <NameField d={d} />
        </div>
        <Tabs value={open} onValueChange={(t) => onTab(t as Tab)}>
          <TabsList className="h-8 w-full">
            <TabsTrigger value="card">Card</TabsTrigger>
            {kind && <TabsTrigger value="version">Version</TabsTrigger>}
            <TabsTrigger value="details">Details</TabsTrigger>
          </TabsList>
        </Tabs>
      </header>
      <Scroll>
        {open === "card" && (
          <>
            <StepParts ids={[d.id]} />
            <Where d={d} />
            <MakeFrom ids={[d.id]} />
            {place?.kind.endsWith("bucket") && session.sent.get(d.id)?.state !== "done" && <FieldsFor items={[d]} />}
            <LeaveOutWhere items={[d]} />
            <Duplicate ids={[d.id]} />
            <Remove ids={[d.id]} />
          </>
        )}
        {open === "version" && kind && <VersionTab d={d} kind={kind} />}
        {open === "details" && <Details d={d} />}
      </Scroll>
    </>
  );
}

function OneText({ t }: { t: TextCard }) {
  const { checkRows } = useDesk();
  const d = asFile(t);
  return (
    <>
      <header className="shrink-0 border-b px-4 pt-3 pb-2">{t.kind === "note" ? <span className="font-semibold">Note</span> : <NameField d={d} />}</header>
      <Scroll>
        {t.kind === "note" ? (
          <p className="text-xs text-muted-foreground">For you alone: a note is not sent, and no step reads it.</p>
        ) : (
          <>
            <StepParts ids={[t.id]} />
            {holdsRows(t.name) && t.text && (
              <Button type="button" variant="outline" size="sm" className="justify-self-start" onClick={() => checkRows(t.id)}>
                <Table2 aria-hidden="true" /> Check the rows
              </Button>
            )}
            <Where d={d} />
            <MakeFrom ids={[t.id]} />
          </>
        )}
        <Duplicate ids={[t.id]} />
        <Remove ids={[t.id]} />
      </Scroll>
    </>
  );
}

/** Where the card goes and why, how its send went, and what to look at first. */
function Where({ d }: { d: Dropped }) {
  const { session, plan, dispatch, sending } = useDesk();
  const route = plan.routes.get(d.id);
  const sent = session.sent.get(d.id);
  const place = plan.places.find((p) => p.id === route?.place);
  const warn = sent?.state === "done" ? [] : [...flags(d), ...(route?.warn ? [route.warn] : [])];
  return (
    <Part title="Goes to">
      <TargetMenu
        ids={[d.id]}
        trigger={
          <Button type="button" variant="outline" size="sm" disabled={sending} className="w-full min-w-0 justify-between font-normal">
            <span className="truncate">{place ? placeLabel(place) : "Stays on the desk"}</span>
            <ChevronDown aria-hidden="true" />
          </Button>
        }
      />
      {route && <p className="text-xs text-muted-foreground">{route.why}</p>}
      {route?.chosen && !sending && (
        <button type="button" className="justify-self-start text-xs text-primary hover:underline" onClick={() => dispatch({ type: "choose", ids: [d.id], place: null })}>
          Use what was suggested
        </button>
      )}
      {sent?.state === "done" && (
        <p className="text-xs text-good-text">
          {sent.note}: {sent.at.workspace} / {sent.at.name}
        </p>
      )}
      {sent?.state === "failed" && <p className="text-xs text-critical-text">Not sent: {sent.why}</p>}
      {warn.map((w) => (
        <p key={w} className="rounded-md bg-warning/15 px-2 py-1 text-xs">
          {w}
        </p>
      ))}
    </Part>
  );
}

function MakeFrom({ ids }: { ids: string[] }) {
  return (
    <Part title={ids.length > 1 ? "Make something from them" : "Make something from it"} icon={<Sparkles className="size-3" aria-hidden="true" />}>
      <StepMenu
        ids={ids}
        trigger={
          <Button type="button" variant="outline" size="sm" className="justify-self-start">
            <Plus aria-hidden="true" /> Choose a step
          </Button>
        }
      />
    </Part>
  );
}

/** Cards like these: a step's, to ask another model or something else, with what it made before still there. */
function Duplicate({ ids }: { ids: string[] }) {
  const { session, duplicate } = useDesk();
  const some = ids.filter((id) => copyable(session, id));
  if (!some.length) return null;
  return (
    <Button type="button" variant="ghost" size="sm" className="justify-self-start" onClick={() => duplicate(some)}>
      <Copy aria-hidden="true" /> Duplicate{some.length > 1 ? ` ${some.length} cards` : ""}
    </Button>
  );
}

function Remove({ ids }: { ids: string[] }) {
  const { remove, sending } = useDesk();
  return (
    <Button type="button" variant="ghost" size="sm" disabled={sending} className="justify-self-start text-destructive hover:text-destructive" onClick={() => remove(ids)}>
      <Trash2 aria-hidden="true" /> Take {ids.length > 1 ? `these ${ids.length}` : "it"} off the desk
    </Button>
  );
}

/** Several cards: the steps that make them, where they all go, a version for each kind of them, their names and fields. */
function Many({ files, texts }: { files: Dropped[]; texts: TextCard[] }) {
  const { plan, sending, dispatch } = useDesk();
  const cards = texts.filter((t) => t.kind === "text");
  const ids = [...files, ...cards].map((c) => c.id);
  const all = [...files, ...texts].map((c) => c.id);
  const places = new Set(ids.map((id) => plan.routes.get(id)?.place));
  const place = places.size === 1 ? plan.places.find((p) => places.has(p.id)) : undefined;
  const kinds = [...new Set(files.filter((d) => !d.away).map(squeezable))].filter((k): k is Squeezable => k !== null);
  const toBuckets = files.filter((d) => /bucket:/.test(plan.routes.get(d.id)?.place ?? ""));
  return (
    <>
      <header className="shrink-0 border-b px-4 py-3">
        <h3 className="font-semibold">{plural(all.length, "card")}</h3>
        {files.length > 0 && <p className="text-xs text-muted-foreground">{fmtBytes(files.reduce((n, d) => n + d.size, 0))} of files</p>}
      </header>
      <Scroll>
        <StepParts ids={ids} />
        {ids.length > 0 && (
          <Part title="Send them all to">
            <TargetMenu
              ids={ids}
              trigger={
                <Button type="button" variant="outline" size="sm" disabled={sending} className="w-full min-w-0 justify-between font-normal">
                  <span className="truncate">{place ? placeLabel(place) : places.size === 1 ? "Stay on the desk" : "Different places"}</span>
                  <ChevronDown aria-hidden="true" />
                </Button>
              }
            />
          </Part>
        )}
        <MakeFrom ids={all} />
        {kinds.map((kind) => (
          <Part key={kind} title={`A version of every ${NOUN[kind]}`}>
            <div className="flex flex-wrap gap-1.5">
              {[{ level: "original" as const }, ...OFFERED[kind]].map((s) => (
                <Button
                  key={versionName(s)}
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => files.filter((d) => squeezable(d) === kind).forEach((d) => dispatch({ type: "version", id: d.id, setting: s }))}
                >
                  {versionName(s)}
                </Button>
              ))}
            </div>
          </Part>
        ))}
        {files.length > 1 && <RenameMany items={files} />}
        {toBuckets.length > 0 && <FieldsFor items={toBuckets} />}
        <LeaveOutWhere items={files} />
        <Duplicate ids={all} />
        <Remove ids={all} />
      </Scroll>
    </>
  );
}
