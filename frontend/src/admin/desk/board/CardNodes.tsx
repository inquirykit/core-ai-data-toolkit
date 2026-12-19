// The cards of the board. A file: over it the tabs of its versions, then the file itself, its name and what it comes to,
// and where it goes. A text: its words, written or made by a step. A note: a yellow one, for the admin alone. A card a
// step makes has an input on its left, says the step over it, and runs it again; every card that can be read has an
// output on its right, with a button for what can be made from it.
import { memo, useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { Handle, Position, type Node, type NodeProps } from "@xyflow/react";
import { AlertTriangle, Check, ChevronDown, Files, Loader2, Play, Plus, RotateCw, Sparkles, Square, Table2 } from "lucide-react";
import { cn } from "@/lib/utils";
import { useActs } from "../context";
import { flags, type GroupKey } from "../read/sniff";
import { goingUp, MOST_TEXT, type Making, type Run, type Sent } from "../session";
import { squeezable } from "../shrink/targets";
import { placeLabel, placeOf } from "../route/rules";
import { holdsRows } from "../steps/rows";
import { stepOf } from "../steps/steps";
import { measures, progressOf, type Progress } from "../tile";
import type { FileData, TextData } from "./card-data";
import { CARD, FACE } from "./layout";
import { Face, Media } from "./media";
import { StepMenu, TargetMenu, VersionMenu } from "./menus";
import { RowsFace } from "./rows";

export type FileNode = Node<FileData, "file">;
export type TextNode = Node<TextData, "text">;
export type NoteNode = Node<TextData, "note">;
export type CardNode = FileNode | TextNode | NoteNode;

const BOX = "relative rounded-lg border bg-card text-card-foreground shadow-sm";
const edge = (selected: boolean, sent?: Sent, run?: Run) =>
  selected ? "border-primary ring-2 ring-primary/60" : sent?.state === "failed" || run?.state === "failed" ? "border-critical" : sent?.state === "done" ? "border-good/60" : "";

/** Its output: drawn to another card, or to the empty board; and the button beside it. */
function Out({ id, name }: { id: string; name: string }) {
  return (
    <>
      <Handle type="source" position={Position.Right} />
      <StepMenu
        ids={[id]}
        trigger={
          <button
            type="button"
            aria-label={`Make something from ${name}`}
            title="Make something from it"
            className="nodrag absolute top-1/2 -right-10 grid size-6 -translate-y-1/2 place-content-center rounded-full border bg-card text-muted-foreground opacity-0 shadow-sm transition-opacity group-hover/card:opacity-100 hover:text-foreground focus-visible:opacity-100 data-[state=open]:opacity-100"
          >
            <Plus className="size-3.5" aria-hidden="true" />
          </button>
        }
      />
    </>
  );
}

/** Over a card a step makes: the step, how it goes, and running it. ``ran``: it holds what the step made once. ``fixed``: it is going up. */
function StepBar({ id, making, ran, run, fixed }: { id: string; making: Making; ran: boolean; run?: Run; fixed: boolean }) {
  const acts = useActs();
  const running = run?.state === "running";
  return (
    <span className="flex min-w-0 items-center gap-1.5">
      <Sparkles className="size-3 shrink-0" aria-hidden="true" />
      <span className="flex min-w-0 gap-1" title={[making.step.model, making.step.prompt].filter(Boolean).join("\n")}>
        <span className="shrink-0">{stepOf(making.step.action)?.made ?? making.step.action}</span>
        {making.step.model && <span className="truncate">· {making.step.model.split("/").pop()}</span>}
      </span>
      {making.stale && ran && !running && (
        <span className="shrink-0 rounded-sm bg-warning/20 px-1 text-foreground" title={`What it is made from, or what it is asked, changed since it ran${making.edited ? ". You changed it by hand, so only running this card writes over it" : ""}`}>
          out of date
        </span>
      )}
      <button
        type="button"
        aria-label={running ? "Stop" : "Run it"}
        disabled={fixed && !running}
        title={running ? "Stop" : ran ? "Run it again" : "Run it"}
        className="nodrag shrink-0 rounded p-0.5 hover:bg-muted hover:text-foreground"
        onClick={(e) => {
          e.stopPropagation();
          if (running) acts.stop(id);
          else acts.run(id);
        }}
      >
        {running ? <Square className="size-3" aria-hidden="true" /> : <RotateCw className="size-3" aria-hidden="true" />}
      </button>
    </span>
  );
}

/** What is said of a card that goes nowhere. A file is only in this browser until it is sent; a text's words are kept with
 * the desk, and a card its step has not made yet holds nothing. */
const NO_PLACE = {
  file: { is: "Not stored", choose: "choose a target", title: "The file is only in your browser until it is sent to a bucket or a table" },
  other: { is: "No target", choose: "choose one", title: "It is not sent to a bucket or a table until you choose one" },
};

type NoPlace = (typeof NO_PLACE)[keyof typeof NO_PLACE];

/** "Target: photos", and the places it could go instead; while it goes nowhere, the one suggested, taken by a press. */
function Target({ id, name: card, none, data }: { id: string; name: string; none: NoPlace; data: FileData | TextData }) {
  const { place, route, sent, sending } = data;
  const { dispatch } = useActs();
  const done = sent?.state === "done" ? sent : undefined;
  const to = done?.at ?? place;
  const could = !to && route?.suggested ? placeOf(route.suggested) : null;
  const warn = done ? undefined : route?.warn;
  const Icon = (done ? !done.at.file_id : place?.kind.endsWith("table")) ? Table2 : Files;
  return (
    <div className="nodrag flex items-center rounded-b-lg border-t text-xs">
      <TargetMenu
        ids={[id]}
        trigger={
          <button
            type="button"
            disabled={sending}
            title={[to ? `${to.workspace} / ${to.name}` : none.title, done ? done.note : place && route?.why, warn].filter(Boolean).join("\n")}
            className="flex min-w-0 flex-1 items-center gap-1.5 rounded-b-lg px-3 py-2 text-left hover:bg-muted/60 disabled:opacity-60"
          >
            <Icon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
            {to && <span className="text-muted-foreground">Target:</span>}
            <span className={cn("truncate", to ? "font-medium" : "text-muted-foreground")}>{to?.name ?? (could ? none.is : `${none.is}: ${none.choose}`)}</span>
            {warn && <AlertTriangle className="size-3.5 shrink-0 text-warning" aria-label={warn} />}
            {done ? (
              <span className="ml-auto flex shrink-0 items-center gap-1 text-good-text">
                <Check className="size-3" aria-hidden="true" /> Sent
              </span>
            ) : (
              <ChevronDown className={cn("size-3.5 shrink-0 text-muted-foreground", !could && "ml-auto")} aria-hidden="true" />
            )}
          </button>
        }
      />
      {could && (
        <button
          type="button"
          disabled={sending}
          aria-label={`Use the target suggested for ${card}: ${placeLabel(could)}`}
          title={`Suggested: ${placeLabel(could)}\n${route?.why}`}
          className="mr-2 max-w-32 shrink-0 truncate rounded-full border border-dashed border-primary/60 px-2 py-0.5 text-primary hover:bg-primary/10 disabled:opacity-60"
          onClick={(e) => {
            // This button goes with its suggestion, so the menu beside it takes the focus.
            (e.currentTarget.previousElementSibling as HTMLElement | null)?.focus();
            dispatch({ type: "choose", ids: [id], place: could.id });
          }}
        >
          {could.name}?
        </button>
      )}
    </div>
  );
}

/** What a file is, in a word. */
const ONE: Record<GroupKey, string> = { image: "Image", video: "Video", audio: "Audio", document: "Document", data: "Data", text: "Text", archive: "Archive", model: "Model", other: "File" };

const TONE: Record<Progress["tone"], string> = { plain: "bg-axis", working: "bg-primary", sending: "bg-primary", sent: "bg-good", failed: "bg-critical" };

const FileCard = memo(function FileCard({ id, data, selected }: NodeProps<FileNode>) {
  const { d, versions, sq, sent, run, making, light, sending } = data;
  const { dispatch, fetchSent } = useActs();
  const kind = d.away ? null : squeezable(d);
  const open = versions?.open ?? 0;
  const progress = progressOf(d, open ? sq : undefined, sent);
  const warn = sent?.state === "done" || d.away ? [] : flags(d);
  const failed = sent?.state === "failed" ? sent.why : run?.state === "failed" ? run.why : open && sq?.state === "failed" ? sq.note : undefined;
  const tab = (at: number, name: string) => (
    <button
      key={at}
      type="button"
      role="tab"
      aria-selected={open === at}
      disabled={sending}
      className={cn("nodrag h-7 shrink-0 rounded-t-md border border-b-0 px-2.5", open === at ? "z-10 bg-card font-medium text-foreground" : "bg-muted hover:text-foreground")}
      onClick={() => dispatch({ type: "open", id, open: at })}
    >
      {name}
    </button>
  );
  return (
    <div className="group/card" style={{ width: CARD }}>
      <div className="relative -mb-px flex h-7 items-end gap-1 text-xs text-muted-foreground">
        {making ? <StepBar id={id} making={making} ran={!d.away} run={run} fixed={goingUp(sent)} /> : null}
        {(kind || versions) && (
          <div role="tablist" aria-label={`Versions of ${d.name}`} className="flex min-w-0 items-center gap-1 overflow-x-auto [scrollbar-width:none]">
            {tab(0, "Original")}
            {versions?.list.map((v, i) => tab(i + 1, v.name))}
            {kind && (
              <VersionMenu
                id={id}
                kind={kind}
                trigger={
                  <button type="button" aria-label={`Add a version of ${d.name}`} title="Add a version" className="nodrag shrink-0 rounded p-0.5 hover:bg-muted hover:text-foreground">
                    <Plus className="size-3.5" aria-hidden="true" />
                  </button>
                }
              />
            )}
          </div>
        )}
      </div>
      <div className={cn(BOX, (kind || versions) && !making && "rounded-tl-none", edge(selected, sent, run))}>
        {making && <Handle type="target" position={Position.Left} />}
        <div className="relative m-1.5 overflow-hidden rounded-md bg-muted/60" style={{ height: FACE[d.group] }}>
          {run?.state === "running" ? (
            <Waiting>Making it…</Waiting>
          ) : d.away === "reading" ? (
            <Waiting>Reading it…</Waiting>
          ) : d.away ? (
            making ? (
              <NotRun id={id} />
            ) : (
              <>
                <Face d={d} />
                <div className="absolute inset-x-2 bottom-2 rounded-md border bg-card/95 px-2 py-1 text-center text-[11px] text-muted-foreground">
                  Its bytes are not in this browser.{" "}
                  {sent?.state === "done" && sent.at.file_id ? (
                    <button type="button" className="nodrag text-primary hover:underline" onClick={() => fetchSent(id)}>
                      Read it back from {sent.at.name}
                    </button>
                  ) : (
                    "Drop it again to work with it."
                  )}
                </div>
              </>
            )
          ) : (
            <Media d={d} blob={open && sq?.state === "done" && sq.blob ? sq.blob : d.file} light={light && !open} />
          )}
          {open > 0 && sq?.state === "working" && (
            <span className="pointer-events-none absolute top-1.5 left-1.5 flex items-center gap-1 rounded bg-black/70 px-1.5 py-0.5 text-[10px] text-white tabular-nums">
              <Loader2 className="size-3 animate-spin" aria-hidden="true" /> {Math.round((sq.progress ?? 0) * 100)}%
            </span>
          )}
          {warn.length > 0 && (
            <span className="absolute top-1.5 right-1.5 grid size-5 place-content-center rounded-full bg-warning text-black shadow" title={warn.join("\n")}>
              <AlertTriangle className="size-3" aria-label={warn[0]} />
            </span>
          )}
        </div>
        <div className="grid gap-0.5 px-3 pt-0.5 pb-2">
          <span className="flex items-baseline justify-between gap-2">
            <span className="truncate text-[13px] font-medium" title={d.name}>
              {d.name}
            </span>
            <span className="shrink-0 text-xs text-muted-foreground">{ONE[d.group]}</span>
          </span>
          <span className="flex items-baseline justify-between gap-2 text-[11px] text-muted-foreground tabular-nums">
            <span className="truncate">{!d.ready ? "Reading it…" : making && d.away ? "Not made yet" : measures(d, open ? sq : undefined)}</span>
            {progress.words && progress.tone !== "sent" && <span className="shrink-0">{progress.words}</span>}
          </span>
          {failed && (
            <span className="line-clamp-2 text-[11px] text-critical-text" title={failed}>
              {failed}
            </span>
          )}
        </div>
        {progress.share !== undefined && progress.tone !== "plain" && progress.tone !== "sent" && (
          <span className={cn("block h-0.5 transition-[width] duration-300", TONE[progress.tone])} style={{ width: `${progress.share * 100}%` }} />
        )}
        <Target id={id} name={d.name} none={d.size ? NO_PLACE.file : NO_PLACE.other} data={data} />
        <Out id={id} name={d.name} />
      </div>
    </div>
  );
});

const Waiting = ({ children }: { children: ReactNode }) => (
  <div className="absolute inset-0 grid place-content-center justify-items-center gap-2 text-xs text-muted-foreground">
    <Loader2 className="size-5 animate-spin" aria-hidden="true" /> {children}
  </div>
);

function NotRun({ id }: { id: string }) {
  const { run } = useActs();
  return (
    <div className="absolute inset-0 grid place-content-center">
      <button type="button" className="nodrag flex items-center gap-1.5 rounded-md border bg-card px-2.5 py-1 text-xs hover:bg-muted" onClick={() => run(id)}>
        <Play className="size-3" aria-hidden="true" /> Run it
      </button>
    </div>
  );
}

/** How long the typing rests before the desk has it. */
const TYPED_MS = 400;

/** Words written on a card: a click into them writes. ``fresh``: the card was just made, to be written in. */
function Words({ id, text, fresh, fixed, placeholder, className }: { id: string; text: string; fresh: boolean; fixed?: boolean; placeholder: string; className?: string }) {
  const { dispatch } = useActs();
  const [typed, setTyped] = useState(text);
  const field = useRef<HTMLTextAreaElement>(null);
  // What the desk has of it, and what is typed: handed over once the typing rests, so a page closed mid-sentence keeps it.
  const told = useRef(text);
  const now = useRef(typed);
  now.current = typed;
  const tell = useCallback(() => {
    if (now.current === told.current) return;
    told.current = now.current;
    dispatch({ type: "text", id, text: now.current });
  }, [dispatch, id]);
  useEffect(() => {
    if (text === told.current) return;
    // Its step's words came while it was written in: what is typed stays.
    if (now.current !== told.current) return tell();
    told.current = text;
    setTyped(text);
  }, [text, tell]);
  useEffect(() => {
    const rest = setTimeout(tell, TYPED_MS);
    return () => clearTimeout(rest);
  }, [typed, tell]);
  useEffect(() => tell, [tell]);
  // The board hides a card until it has measured it, and what is hidden takes no focus: so it is tried for a few frames.
  useEffect(() => {
    if (!fresh) return;
    let left = 20;
    let frame = 0;
    const take = () => {
      field.current?.focus({ preventScroll: true });
      if (document.activeElement !== field.current && left-- > 0) frame = requestAnimationFrame(take);
    };
    take();
    return () => cancelAnimationFrame(frame);
  }, []);
  return (
    <textarea
      ref={field}
      value={typed}
      maxLength={MOST_TEXT}
      readOnly={fixed}
      placeholder={placeholder}
      aria-label={placeholder}
      className={cn("nodrag nowheel block w-full resize-none bg-transparent text-[13px] leading-relaxed outline-none placeholder:text-muted-foreground", className)}
      onChange={(e) => setTyped(e.target.value)}
      onBlur={tell}
      onKeyDown={(e) => {
        if (e.key === "Escape") e.currentTarget.blur();
        // The board's own keys (Delete takes a card away) are not for a text being written.
        e.stopPropagation();
      }}
    />
  );
}

const TextBox = memo(function TextBox({ id, data, selected }: NodeProps<TextNode>) {
  const { t, sent, run, making } = data;
  return (
    <div className="group/card" style={{ width: CARD }}>
      <div className="flex h-7 items-center pb-1 text-xs text-muted-foreground">{making ? <StepBar id={id} making={making} ran={Boolean(t.text)} run={run} fixed={goingUp(sent)} /> : <span>Text</span>}</div>
      <div className={cn(BOX, edge(selected, sent, run))}>
        {making && <Handle type="target" position={Position.Left} />}
        <div className="cursor-grab px-3 pt-2 text-[13px] font-medium">
          <span className="block truncate" title={t.name}>
            {t.name}
          </span>
        </div>
        <div className="relative min-h-28 px-3 py-1.5">
          {run?.state === "running" && !t.text ? <Waiting>Writing it…</Waiting> : making && !t.text ? <NotRun id={id} /> : holdsRows(t.name) ? <RowsFace t={t} /> : <Words id={id} text={t.text} fresh={Boolean(selected) && !making && !t.text} fixed={goingUp(sent)} placeholder="Write something" className="h-28" />}
        </div>
        {run?.state === "failed" && (
          <p className="line-clamp-3 mx-3 mb-1.5 text-[11px] text-critical-text" title={run.why}>
            {run.why}
          </p>
        )}
        {run?.state === "done" && (
          <p className="line-clamp-2 mx-3 mb-1.5 text-[11px] text-muted-foreground" title={run.note}>
            {run.note}
          </p>
        )}
        {sent?.state === "failed" && <p className="line-clamp-2 mx-3 mb-1.5 text-[11px] text-critical-text">{sent.why}</p>}
        <Target id={id} name={t.name} none={NO_PLACE.other} data={data} />
        <Out id={id} name={t.name} />
      </div>
    </div>
  );
});

const NoteBox = memo(function NoteBox({ id, data, selected }: NodeProps<NoteNode>) {
  return (
    <div
      style={{ width: CARD }}
      className={cn("cursor-grab rounded-sm border border-amber-300/70 bg-amber-100 p-3 pt-4 text-amber-950 shadow-sm dark:border-amber-200/20 dark:bg-amber-200/15 dark:text-amber-50", selected && "ring-2 ring-primary/60")}
    >
      <Words id={id} text={data.t.text} fresh={Boolean(selected) && !data.t.text} placeholder="A note to yourself" className="h-24 placeholder:text-amber-900/50 dark:placeholder:text-amber-100/50" />
    </div>
  );
});

export const CARD_TYPES = { file: FileCard, text: TextBox, note: NoteBox };
