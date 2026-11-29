// What the board draws of files and places: a file's card, a box's head in plain words, and the panel a click opens.
// Written for someone who does not know what a bucket or a table is: a box says what happens to what is in it, and a
// card what its file is, how small it is sent, and how its send went. Every place is named with its workspace, as a
// tag before its name: two workspaces may each have a bucket of the same name.
import { useState, type ReactNode } from "react";
import { Check, FolderOpen, FolderPlus, Pencil, Sparkles, Table2, TableProperties, X } from "lucide-react";
import { cn } from "@/lib/utils";
import { fmtBytes, plural } from "../../../shared/format";
import { factLine, flags, GROUP, type Dropped, type GroupKey } from "../read/sniff";
import { choices, placeLabel, placeSummary, type Place, type PlaceKind, type Route } from "../route/rules";
import { ORIGINAL, squeezable, type Squeezed } from "../shrink/targets";
import type { Sent } from "../session";
import { useUpload } from "./context";
import { FIELD, GroupIcon } from "./parts";
import { AfterUpload } from "./after";
import { FieldsFor } from "./fields";
import { NameField, RenameMany } from "./rename";
import { SizeTab } from "./compare";
import { BOARD_LEFT, PanelEdge, usePanelWidth } from "./edge";
import { KeepOriginal, LeaveOutWhere, SizeChoices, useFileUrl } from "./sizes";

/** A box's colour by what it is: files kept, rows added, or something new. */
export const BOX_COLOR: Record<PlaceKind, string> = { bucket: "#38bdf8", table: "#2dd4bf", "new-bucket": "#c084fc", "new-table": "#c084fc" };
export const BOX_ICON: Record<PlaceKind, typeof FolderOpen> = { bucket: FolderOpen, "new-bucket": FolderPlus, table: Table2, "new-table": TableProperties };
const KIND_WORD: Record<PlaceKind, string> = { bucket: "Bucket", "new-bucket": "New bucket", table: "Table", "new-table": "New table" };
/** What happens to a box's files, in words anyone can follow. */
export const BOX_SAYS: Record<PlaceKind, string> = {
  bucket: "The files are kept as they are",
  "new-bucket": "Made when you upload",
  table: "Each row is added to this table",
  "new-table": "A table is made from the rows",
};


/** The workspace a place is in, as a tag before its name. */
export function WorkspaceTag({ name, big }: { name: string; big?: boolean }) {
  return (
    <span
      className={cn("max-w-[45%] shrink-0 truncate rounded bg-white/10 px-1.5 font-medium text-white/75 ring-1 ring-white/15", big ? "py-0.5 text-lg" : "py-px text-[11px]")}
      title={`In the workspace ${name}`}
    >
      {name}
    </span>
  );
}

/** What to look at before a file is sent: its flags, and what the rules found (in its bucket already, weights). */
export const concerns = (d: Dropped, route?: Route) => [...flags(d), ...(route?.warn ? [route.warn] : [])];

export function Thumb({ d, size, icon }: { d: Dropped; size: string; icon: string }) {
  const color = GROUP[d.group].color;
  if (d.preview) return <img src={d.preview} alt="" draggable={false} className={cn("shrink-0 rounded-md object-cover ring-1 ring-white/15", size)} />;
  return (
    <span className={cn("grid shrink-0 place-content-center rounded-md ring-1 ring-white/10", size)} style={{ background: `${color}1f` }}>
      <GroupIcon group={d.group} color={color} className={icon} />
    </span>
  );
}


/** How far a file is, as a share: going up, or being made smaller. */
function progressOf(sq: Squeezed | undefined, sent: Sent | undefined) {
  if (sent?.state === "sending") return { share: sent.total ? sent.sent / sent.total : 0, color: "bg-sky-300" };
  if (sq?.state === "working") return { share: sq.progress ?? 0, color: "bg-emerald-300" };
  return null;
}

/**
 * A file's card, one line high: far off (0) its name; at its size (1) what it is, how small it is sent, or how its
 * send goes; close (2) its facts and why it is in its box. All of it is the card's tooltip, and the panel's.
 */
export function FileCard({ d, route, detail, selected, className, remove }: { d: Dropped; route?: Route; detail: 0 | 1 | 2; selected?: boolean; className?: string; remove?: ReactNode }) {
  const { shrunk, session } = useUpload();
  const color = GROUP[d.group].color;
  const warn = concerns(d, route);
  const sq = shrunk.get(d.id);
  const sent = session.sent.get(d.id);
  const smaller = sq?.state === "done" && sq.blob ? sq.blob.size : null;
  const tip = [d.name, ...warn, route?.why, sq?.note, sent?.state === "failed" ? sent.why : sent?.state === "done" ? sent.note : undefined].filter(Boolean).join("\n");
  const bar = progressOf(sq, sent);
  return (
    <div
      className={cn(
        "group relative size-full overflow-hidden rounded-md border-l-[3px] bg-[#0b1122] text-left text-white ring-1 transition-opacity animate-in fade-in",
        selected ? "ring-2 ring-white/70" : sent?.state === "done" ? "ring-emerald-400/60" : sent?.state === "failed" ? "ring-red-400/70" : "ring-white/10",
        className,
      )}
      style={{ borderLeftColor: color }}
      title={tip}
    >
      {sent?.state === "done" ? (
        <Check className="absolute top-1 right-1 size-3 text-emerald-300" aria-label="Sent" />
      ) : (
        warn.length > 0 && <span className={cn("absolute top-1.5 right-1.5 size-1.5 rounded-full bg-amber-400 shadow-[0_0_6px_#fbbf24]", remove && "group-hover:hidden")} />
      )}
      {sent?.state !== "done" && remove}
      {detail === 0 && (
        <div className="flex h-full items-center gap-2 px-2">
          <Thumb d={d} size="size-8" icon="size-5" />
          <span className="line-clamp-2 min-w-0 text-[15px] leading-[1.1] font-semibold tracking-tight break-all">{d.name}</span>
        </div>
      )}
      {detail === 1 && (
        <div className="flex h-full items-center gap-2 px-1.5">
          <Thumb d={d} size="size-8" icon="size-4" />
          <div className="grid min-w-0 flex-1">
            <span className="truncate pr-2 text-[12.5px] leading-4 font-medium">{d.name}</span>
            <span className="truncate text-[10.5px] leading-[14px] text-white/55">
              {sent?.state === "failed" ? (
                <span className="text-red-300">{sent.why}</span>
              ) : sent?.state === "sending" ? (
                <span className="text-sky-200">{sent.note ?? `Sending… ${Math.round(bar ? bar.share * 100 : 0)}%`}</span>
              ) : sent?.state === "done" ? (
                <span className="text-emerald-300">{sent.note}</span>
              ) : warn.length ? (
                <span className="text-amber-300">{warn[0]}</span>
              ) : sq?.state === "working" ? (
                <span className="text-emerald-200/80">Making it smaller… {Math.round((sq.progress ?? 0) * 100)}%</span>
              ) : smaller !== null ? (
                <>
                  {d.kind} · {fmtBytes(d.size)} <span className="text-emerald-300">→ {fmtBytes(smaller)}</span>
                </>
              ) : (
                <>
                  {d.kind} · {fmtBytes(d.size)}
                  {d.ready && d.facts.length > 0 && <span className="text-white/75"> · {factLine(d, 1)}</span>}
                </>
              )}
            </span>
          </div>
        </div>
      )}
      {detail === 2 && (
        <div className="grid h-full content-center gap-px px-1.5">
          <div className="flex min-w-0 items-center gap-1.5 pr-2">
            <Thumb d={d} size="size-4" icon="size-2.5" />
            <span className="truncate text-[9.5px] leading-3 font-medium">{d.name}</span>
            <span className="ml-auto shrink-0 text-[7px] text-white/55">
              {d.kind} · {fmtBytes(d.size)}
              {smaller !== null && <span className="text-emerald-300"> → {fmtBytes(smaller)}</span>}
            </span>
          </div>
          {(d.facts.length > 0 || d.list) && (
            <span className="truncate text-[7px] leading-[9px] tabular-nums">
              {d.facts.slice(0, 6).map(([k, v], i) => (
                <span key={k}>
                  {i > 0 && <span className="text-white/30"> · </span>}
                  <span className="text-white/45">{k} </span>
                  <span className="text-white/85">{v}</span>
                </span>
              ))}
              {d.list && (
                <span className="text-white/55">
                  {d.facts.length > 0 && " · "}
                  {d.list.label}: {d.list.items.slice(0, 12).join(", ")}
                </span>
              )}
            </span>
          )}
          <span className="truncate text-[7px] leading-[9px] text-white/60">{warn.length ? <span className="text-amber-300">{warn.join(" · ")}</span> : route?.why}</span>
        </div>
      )}
      {bar && <span className={cn("absolute bottom-0 left-0 h-0.5 transition-[width] duration-200", bar.color)} style={{ width: `${bar.share * 100}%` }} aria-hidden="true" />}
    </div>
  );
}

/** "240 rows", "3 files": how much is in a box, in a word or two. */
function amount(place: Place, items: Dropped[]): string {
  if (place.kind === "table" || place.kind === "new-table") return placeSummary(place, items).replace(/ from .*/, "");
  return plural(items.length, "file");
}

/**
 * A box's head, two lines: its workspace and name, the whole line theirs (a box is often as narrow as one card); under
 * them what it is, how many files it has and ``action`` (naming a new bucket), or ``says``, a warning. What happens to
 * its files is its tooltip.
 */
export function BoxHead({ place, items, big, says, action }: { place: Place; items: Dropped[]; big?: boolean; says?: ReactNode; action?: ReactNode }) {
  const Icon = BOX_ICON[place.kind];
  const color = BOX_COLOR[place.kind];
  const bytes = items.reduce((s, d) => s + d.size, 0);
  return (
    <div className="flex min-w-0 items-center gap-2.5" title={BOX_SAYS[place.kind]}>
      <span className={cn("grid shrink-0 place-content-center rounded-md", big ? "size-12" : "size-8")} style={{ background: `${color}22`, boxShadow: `inset 0 0 0 1px ${color}55` }}>
        <Icon className={big ? "size-7" : "size-4"} style={{ color }} aria-hidden="true" />
      </span>
      <div className="grid min-w-0 flex-1 leading-tight">
        <div className="flex min-w-0 items-center gap-1.5">
          <WorkspaceTag name={place.workspace} big={big} />
          <span className={cn("min-w-0 truncate font-semibold tracking-tight", big ? "text-2xl" : "text-sm")} title={placeLabel(place)}>
            {place.name}
          </span>
        </div>
        <span className={cn("flex min-w-0 items-center gap-1 text-white/55", big ? "text-base" : "text-[11px]")}>
          <span className="truncate">
            {!big && says ? says : KIND_WORD[place.kind]}
            {items.length > 0 && !(says && !big) && (
              <span className="text-white/75 tabular-nums" title={fmtBytes(bytes)}>
                {" "}
                · {amount(place, items)}
              </span>
            )}
          </span>
          {action}
        </span>
      </div>
    </div>
  );
}

/** What a file "can be" once uploaded, by the task's label. */
const CAN_BE: Record<string, string> = { Transcribe: "transcribed", Describe: "described", Embed: "searched by meaning", "Read and embed its text": "read and searched by meaning" };
export const canBe = (label: string) => CAN_BE[label] ?? label.toLowerCase();

/** "Transcribe 3 · whisper-tiny": what could run on a box's files, counted by task. */
export function nextLines(routes: Route[]) {
  const m = new Map<string, { label: string; model?: string; n: number }>();
  for (const r of routes) {
    if (!r.next) continue;
    const k = `${r.next.label}|${r.next.model ?? ""}`;
    const e = m.get(k) ?? { label: r.next.label, model: r.next.model, n: 0 };
    e.n++;
    m.set(k, e);
  }
  return [...m.values()];
}

// --- The panel a click opens -----------------------------------------------------------------------------------------

/** What a click opened: a file, a box, or the files of one kind in a box. */
export type Picked = { file: string } | { place: string } | { group: { place: string; kind: GroupKey } };

/** The list's value that opens the New bucket dialog, after the places. */
export const NEW_CHOICE = "new";

/** Where files could go, a group per workspace, each named in full ("crm / photos"); then New bucket…. */
export function PlaceOptions({ places }: { places: Place[] }) {
  const by = new Map<string, Place[]>();
  for (const p of places) by.set(p.workspace, [...(by.get(p.workspace) ?? []), p]);
  return (
    <>
      {[...by].map(([workspace, ps]) => (
        <optgroup key={workspace} label={`Workspace ${workspace}`} className="bg-slate-900">
          {ps.map((p) => (
            <option key={p.id} value={p.id} className="bg-slate-900">
              {placeLabel(p)} ({KIND_WORD[p.kind].toLowerCase()})
            </option>
          ))}
        </optgroup>
      ))}
      <option value={NEW_CHOICE} className="bg-slate-900">
        New bucket…
      </option>
    </>
  );
}

/** A file's panel's tabs: the file at a glance (where it goes, what to look at), how small it is sent (images, videos,
 * recordings), and what it is. */
type Tab = "overview" | "size" | "details";
const TABS: Record<Tab, string> = { overview: "Overview", size: "Size", details: "Details" };

/**
 * The panel a click opens, at the board's right, its left edge dragged to make it wider. A file's has its name and tabs
 * pinned at the top, the tab's content scrolling under them; a box's and a group's scroll whole.
 */
export function Inspector({ picked, onPick }: { picked: Picked; onPick(p: Picked | null): void }) {
  const { session, plan, places } = useUpload();
  // The tab stays as it was from one file to the next.
  const [tab, setTab] = useState<Tab>("overview");
  const items = session.files;
  const d = "file" in picked ? items.find((i) => i.id === picked.file) : undefined;
  const place = "place" in picked ? places.find((p) => p.id === picked.place) : undefined;
  const group = "group" in picked ? picked.group : undefined;
  const groupFiles = group ? items.filter((i) => i.group === group.kind && plan.routes.get(i.id)?.place === group.place) : [];
  const panel = usePanelWidth();
  if (!d && !place && !groupFiles.length) return null;
  return (
    <aside
      style={{ width: panel.width, maxWidth: `calc(100% - ${BOARD_LEFT}px)` }}
      className="absolute top-4 right-4 bottom-28 z-20 flex flex-col overflow-hidden rounded-xl bg-[#0a0f1f]/95 text-sm text-white shadow-[0_20px_60px_rgba(0,0,0,0.6)] ring-1 ring-white/12 animate-in fade-in slide-in-from-right-4"
    >
      <PanelEdge {...panel} />
      <button type="button" aria-label="Close" className="absolute top-3 right-3 z-10 rounded-full bg-black/55 p-1 text-white/70 hover:bg-white/15 hover:text-white" onClick={() => onPick(null)}>
        <X className="size-4" />
      </button>
      {d ? (
        <FilePanel d={d} tab={tab} onTab={setTab} />
      ) : (
        <div className="grid min-h-0 flex-1 content-start gap-3 overflow-y-auto p-4">
          {place && <PlacePanel place={place} items={items.filter((i) => plan.routes.get(i.id)?.place === place.id)} onPick={onPick} />}
          {group && groupFiles.length > 0 && <GroupPanel kind={group.kind} place={places.find((p) => p.id === group.place)} items={groupFiles} onPick={onPick} />}
        </div>
      )}
    </aside>
  );
}

/** A file: its name, what it is and its tabs, always at the top; under them the tab, scrolling. */
function FilePanel({ d, tab, onTab }: { d: Dropped; tab: Tab; onTab(t: Tab): void }) {
  const kind = squeezable(d);
  const tabs: Tab[] = kind ? ["overview", "size", "details"] : ["overview", "details"];
  const open = tabs.includes(tab) ? tab : "overview";
  const shape = d.media?.width && d.media.height ? ` · ${d.media.width.toLocaleString("en-US")} × ${d.media.height.toLocaleString("en-US")}` : "";
  return (
    <>
      <header className="grid shrink-0 gap-0.5 px-4 pt-4">
        <h3 className="flex min-w-0 items-start gap-1.5">
          <GroupIcon group={d.group} color={GROUP[d.group].color} className="mt-1" />
          <NameField key={d.id} d={d} />
        </h3>
        <p className="truncate text-xs text-white/55">
          {d.kind} · {fmtBytes(d.size)}
          {shape}
        </p>
        <div className="mt-2 flex gap-1 border-b border-white/10" role="tablist" aria-label="About this file">
          {tabs.map((t) => (
            <button
              key={t}
              type="button"
              role="tab"
              aria-selected={open === t}
              className={cn("-mb-px border-b-2 px-2.5 py-1.5 text-[13px]", open === t ? "border-sky-300 text-white" : "border-transparent text-white/55 hover:text-white")}
              onClick={() => onTab(t)}
            >
              {TABS[t]}
            </button>
          ))}
        </div>
      </header>
      <div className="grid min-h-0 flex-1 content-start gap-3 overflow-y-auto px-4 pt-3 pb-4" role="tabpanel">
        {open === "overview" && <OverviewTab d={d} />}
        {open === "size" && kind && <SizeTab d={d} kind={kind} />}
        {open === "details" && <DetailsTab d={d} />}
      </div>
    </>
  );
}

/**
 * The file at a glance: itself, how its send went, what to look at, where it goes and why, what could run on it there,
 * and taking it off the upload.
 */
function OverviewTab({ d }: { d: Dropped }) {
  const { plan, dispatch, session, sending } = useUpload();
  const route = plan.routes.get(d.id);
  const warn = concerns(d, route);
  const sent = session.sent.get(d.id);
  const kind = plan.places.find((p) => p.id === route?.place)?.kind;
  const toBucket = kind === "bucket" || kind === "new-bucket";
  return (
    <>
      {d.preview ? <Picture file={d.file} /> : (d.group === "video" || d.group === "audio") && <Player d={d} />}
      {sent && sent.state !== "waiting" && (
        <p className={cn("rounded-md px-2 py-1 text-xs", sent.state === "failed" ? "bg-red-400/12 text-red-200" : sent.state === "done" ? "bg-emerald-400/12 text-emerald-200" : "bg-sky-400/12 text-sky-100")}>
          {sent.state === "failed" ? `Not sent: ${sent.why}` : sent.state === "done" ? sent.note : (sent.note ?? `Sending… ${Math.round((sent.sent / Math.max(1, sent.total)) * 100)}%`)}
        </p>
      )}
      {warn.length > 0 && (
        <ul className="grid gap-1">
          {warn.map((w) => (
            <li key={w} className="rounded-md bg-amber-400/12 px-2 py-1 text-xs text-amber-200">
              {w}
            </li>
          ))}
        </ul>
      )}
      <Where d={d} route={route} />
      {toBucket && <FieldsFor items={[d]} />}
      <LeaveOutWhere items={[d]} />
      {!sending && (
        <button type="button" className="justify-self-start rounded-md bg-white/8 px-2.5 py-1 text-xs hover:bg-red-500/70" onClick={() => dispatch({ type: "remove", id: d.id })}>
          Remove it from the upload
        </button>
      )}
    </>
  );
}

/** Where the file goes: the place, why, what could run on it there; another place, or a new bucket. */
function Where({ d, route }: { d: Dropped; route?: Route }) {
  const { known, dispatch, ask, sending } = useUpload();
  const choose = (place: string | null) => dispatch({ type: "choose", ids: [d.id], place });
  if (!route) return null;
  return (
    <section className="grid gap-2">
      <span className="text-[11px] font-medium tracking-wide text-white/50 uppercase">Goes to</span>
      <select className={FIELD} value={route.place} disabled={sending} onChange={(e) => (e.target.value === NEW_CHOICE ? ask({ ids: [d.id] }) : choose(e.target.value))}>
        <PlaceOptions places={choices(d, known)} />
      </select>
      <p className="flex gap-1.5 text-xs text-white/65">
        <Sparkles className="mt-0.5 size-3 shrink-0 text-sky-300/80" aria-hidden="true" />
        {route.why}
      </p>
      {route.next && (
        <p className="text-xs text-white/65">
          Then it can be {canBe(route.next.label)}
          {route.next.model ? (
            <>
              {" "}
              with <span className="font-mono text-white/85">{route.next.model}</span>
            </>
          ) : (
            <span className="text-amber-300"> once a {route.next.task} model is added</span>
          )}
        </p>
      )}
      {route.chosen && !sending && (
        <button type="button" className="justify-self-start text-xs text-sky-300 hover:underline" onClick={() => choose(null)}>
          Put it back where it was suggested
        </button>
      )}
    </section>
  );
}

/** What the file is: how it was told, its facts, its columns or entries, its hash. */
function DetailsTab({ d }: { d: Dropped }) {
  if (!d.ready) return <p className="text-xs text-white/50">Reading it…</p>;
  const told = d.told === "signature" ? "its contents" : d.told === "extension" ? "its name" : d.told === "browser" ? "the browser's type" : "a guess from its text";
  return (
    <section className="grid gap-2.5">
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs tabular-nums">
        <dt className="text-white/45">Known by</dt>
        <dd className="text-white/90">{told}</dd>
        {d.folder && (
          <>
            <dt className="text-white/45">Folder</dt>
            <dd className="font-mono text-white/90">{d.folder}</dd>
          </>
        )}
        <dt className="text-white/45">Size</dt>
        <dd className="text-white/90">
          {fmtBytes(d.size)} ({d.size.toLocaleString("en-US")} bytes)
        </dd>
        {d.facts.map(([k, v]) => (
          <div key={k} className="contents">
            <dt className="text-white/45">{k}</dt>
            <dd className="text-white/90">{v}</dd>
          </div>
        ))}
      </dl>
      {d.list && (
        <div className="grid gap-1">
          <span className="text-[11px] text-white/45">{d.list.label}</span>
          <div className="flex flex-wrap gap-1">
            {d.list.items.slice(0, 40).map((it, i) => (
              <span key={`${it}${i}`} className="rounded bg-white/8 px-1.5 py-0.5 font-mono text-[11px] text-white/80">
                {it}
              </span>
            ))}
          </div>
        </div>
      )}
      {d.sha256 && (
        <p className="grid gap-0.5">
          <span className="text-[11px] text-white/45">SHA-256</span>
          <span className="font-mono text-[10.5px] break-all text-white/60">{d.sha256}</span>
        </p>
      )}
    </section>
  );
}

/** A video or a recording, in the panel, with the browser's own controls. */
function Player({ d }: { d: Dropped }) {
  const url = useFileUrl(d.file);
  if (!url) return null;
  return d.group === "video" ? (
    <video src={url} controls playsInline preload="metadata" className="max-h-56 w-full rounded-md bg-black ring-1 ring-white/10" />
  ) : (
    <audio src={url} controls preload="metadata" className="w-full" />
  );
}

/** An image itself, in the panel: the card's picture is a small one. */
function Picture({ file }: { file: Blob }) {
  const url = useFileUrl(file);
  return url ? <img src={url} alt="" className="max-h-44 w-full rounded-lg bg-black/40 object-contain ring-1 ring-white/10" /> : null;
}

function PlacePanel({ place, items, onPick }: { place: Place; items: Dropped[]; onPick(p: Picked | null): void }) {
  const { plan, ask, sending } = useUpload();
  const routes = items.map((d) => plan.routes.get(d.id)!);
  return (
    <>
      <div className="pr-6">
        <BoxHead place={place} items={items} />
      </div>
      <p className="text-xs text-white/65">
        {BOX_SAYS[place.kind]}. Its full name is {placeLabel(place)}: the bucket {place.name} in the workspace {place.workspace}.
      </p>
      {place.kind === "new-bucket" && !sending && (
        <button
          type="button"
          className="flex items-center gap-1.5 justify-self-start rounded-lg bg-white/8 px-2.5 py-1 text-xs hover:bg-white/15"
          onClick={() => ask({ ids: items.map((d) => d.id), from: place })}
        >
          <Pencil className="size-3" aria-hidden="true" /> Name it, or choose its workspace
        </button>
      )}
      {nextLines(routes).map((n) => (
        <p key={`${n.label}${n.model}`} className="text-xs text-white/65">
          Then {plural(n.n, "file")} can be {canBe(n.label)}
          {n.model ? (
            <>
              {" "}
              with <span className="font-mono">{n.model}</span>
            </>
          ) : (
            " once a model for it is added"
          )}
        </p>
      ))}
      {items.length ? (
        <ul className="grid gap-1">
          {items.map((d, i) => (
            <li key={d.id}>
              <button type="button" className="flex w-full items-center gap-2 rounded-lg px-2 py-1 text-left hover:bg-white/8" onClick={() => onPick({ file: d.id })}>
                <GroupIcon group={d.group} color={GROUP[d.group].color} />
                <span className="min-w-0 flex-1 truncate text-[13px]">{d.name}</span>
                <span className="max-w-[45%] truncate text-[11px] text-white/45">{routes[i]?.why}</span>
              </button>
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-xs text-white/50">Empty. Drag files here to put them in this box.</p>
      )}
      {(place.kind === "bucket" || place.kind === "new-bucket") && items.length > 1 && <RenameMany items={items} />}
      {(place.kind === "bucket" || place.kind === "new-bucket") && items.length > 0 && <FieldsFor items={items} />}
      {(place.kind === "bucket" || place.kind === "new-bucket") && <AfterUpload place={place} />}
    </>
  );
}

function GroupPanel({ kind, place, items, onPick }: { kind: GroupKey; place?: Place; items: Dropped[]; onPick(p: Picked | null): void }) {
  const { known, plan, dispatch, ask, defaults, setDefaults, session, sending } = useUpload();
  const g = GROUP[kind];
  // The boxes every one of them could go to.
  const common = choices(items[0], known).filter((p) => items.every((d) => choices(d, known).some((c) => c.id === p.id)));
  // A size is chosen for every file of the kind that is sent, wherever it goes.
  const ofKind = session.files.filter((i) => i.group === kind);
  const first = ofKind.find((d) => squeezable(d));
  const squeeze = first ? squeezable(first) : null;
  return (
    <>
      <header className="grid gap-0.5 pr-6">
        <h3 className="flex items-center gap-2 text-base font-semibold">
          <GroupIcon group={kind} color={g.color} />
          {g.label}
          {place && <span className="font-normal text-white/55">in {placeLabel(place)}</span>}
        </h3>
        <p className="text-xs text-white/55">
          {plural(items.length, "file")} · {fmtBytes(items.reduce((s, d) => s + d.size, 0))}. Drag the group to move them all.
        </p>
      </header>
      <section className="grid gap-1.5 rounded-lg bg-white/5 p-3 ring-1 ring-white/8">
        <h4 className="text-[11px] font-medium tracking-wide text-white/50 uppercase">Move them all to</h4>
        <select
          className={FIELD}
          value={place?.id ?? ""}
          disabled={sending}
          onChange={(e) => {
            const ids = items.map((d) => d.id);
            if (e.target.value === NEW_CHOICE) ask({ ids });
            else dispatch({ type: "choose", ids, place: e.target.value });
          }}
        >
          <PlaceOptions places={common} />
        </select>
      </section>
      {items.length > 1 && (place?.kind === "bucket" || place?.kind === "new-bucket") && <RenameMany items={items} />}
      {(place?.kind === "bucket" || place?.kind === "new-bucket") && <FieldsFor items={items} />}
      {squeeze && <SizeChoices kind={squeeze} items={ofKind} value={defaults[squeeze] ?? ORIGINAL} onChange={(s) => setDefaults({ ...defaults, [squeeze]: s ?? ORIGINAL })} />}
      {squeeze && (defaults[squeeze]?.level ?? "original") !== "original" && <KeepOriginal checked={Boolean(defaults.keep)} onChange={(keep) => setDefaults({ ...defaults, keep })} />}
      <LeaveOutWhere items={items} />
      {!sending && (
        <button type="button" className="justify-self-start rounded-lg bg-white/8 px-2.5 py-1 text-xs hover:bg-red-500/70" onClick={() => items.forEach((d) => dispatch({ type: "remove", id: d.id }))}>
          Remove {items.length === 1 ? "it" : `all ${items.length}`} from the upload
        </button>
      )}
      <ul className="grid gap-1">
        {items.map((d) => (
          <li key={d.id}>
            <button type="button" className="flex w-full items-center gap-2 rounded-lg px-2 py-1 text-left hover:bg-white/8" onClick={() => onPick({ file: d.id })}>
              <GroupIcon group={d.group} color={g.color} />
              <span className="min-w-0 flex-1 truncate text-[13px]">{d.name}</span>
              <span className="max-w-[45%] truncate text-[11px] text-white/45">{plan.routes.get(d.id)?.why}</span>
            </button>
          </li>
        ))}
      </ul>
    </>
  );
}
