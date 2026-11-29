// Naming files before they are sent (send/names.ts): a file's name, typed at the top of its panel, its extension kept;
// a group's or a box's files at once by a pattern, shown on the first few before it is used.
import { useRef, useState } from "react";
import { Pencil, RotateCcw } from "lucide-react";
import { cn } from "@/lib/utils";
import type { Dropped } from "../read/sniff";
import { extOf, named, nameProblem, patterned, stemOf, TOKENS } from "../send/names";
import { useUpload } from "./context";
import { FIELD } from "./parts";

/** A file's name, at the top of its panel: clicked, typed anew; Enter keeps it, Escape leaves it as it was. */
export function NameField({ d }: { d: Dropped }) {
  const { dispatch, session, sending } = useUpload();
  const [typing, setTyping] = useState<string | null>(null);
  // Escape leaves it as it was, though the field, gone, may still tell of its blur.
  const dropped = useRef(false);
  const fixed = sending || session.sent.get(d.id)?.state === "done";
  const ext = extOf(d.file.name);
  const problem = typing === null ? null : nameProblem(named(d, typing));
  const keep = () => {
    if (typing === null || problem || dropped.current) return;
    const name = named(d, typing);
    if (name !== d.name) dispatch({ type: "rename", names: [[d.id, name === d.file.name ? null : name]] });
    setTyping(null);
  };
  if (typing !== null) {
    return (
      <div className="grid gap-1 pr-8">
        <div className="flex items-center gap-1">
          <input
            autoFocus
            aria-label="The file's name"
            className={cn(FIELD, "min-w-0 flex-1 py-0.5 text-[15px] font-semibold", problem && "ring-red-400/70")}
            value={typing}
            onChange={(e) => setTyping(e.target.value)}
            onFocus={(e) => e.target.select()}
            onBlur={keep}
            onKeyDown={(e) => {
              if (e.key === "Enter") keep();
              if (e.key === "Escape") {
                // Handled: the board, which closes on Escape, leaves it be.
                e.preventDefault();
                dropped.current = true;
                setTyping(null);
              }
            }}
          />
          {ext && <span className="shrink-0 text-[15px] font-semibold text-white/55">{ext}</span>}
        </div>
        {problem && <span className="text-xs text-red-300">{problem}</span>}
      </div>
    );
  }
  return (
    <div className="grid min-w-0 gap-0.5 pr-8">
      <button
        type="button"
        disabled={fixed}
        title={fixed ? d.name : "Rename it"}
        className="group flex min-w-0 items-center gap-1.5 text-left text-base font-semibold disabled:cursor-default"
        onClick={() => {
          dropped.current = false;
          setTyping(stemOf(d.name));
        }}
      >
        <span className="truncate">{d.name}</span>
        {!fixed && <Pencil className="size-3 shrink-0 text-white/40 group-hover:text-white" aria-hidden="true" />}
      </button>
      {d.name !== d.file.name && (
        <span className="flex min-w-0 items-center gap-1.5 text-[11px] text-white/45">
          <span className="truncate">Dropped as {d.file.name}</span>
          {!fixed && (
            <button type="button" className="shrink-0 text-sky-300 hover:underline" onClick={() => dispatch({ type: "rename", names: [[d.id, null]] })}>
              Back to it
            </button>
          )}
        </span>
      )}
    </div>
  );
}

/** How many names a pattern's preview shows. */
const SHOWN = 3;

/** Every one of ``items`` named by one pattern, its extension kept; shown on the first few, then used. */
export function RenameMany({ items }: { items: Dropped[] }) {
  const { dispatch, session, sending } = useUpload();
  const open = items.filter((d) => session.sent.get(d.id)?.state !== "done");
  const [pattern, setPattern] = useState("");
  if (!open.length) return null;
  const names = pattern ? open.map((d, i) => patterned(pattern, d, i, open.length)) : [];
  const problem = names.map(nameProblem).find(Boolean) ?? null;
  const twice = names.length - new Set(names).size;
  const renamed = open.filter((d) => d.name !== d.file.name);
  return (
    <section className="grid gap-1.5 rounded-lg bg-white/5 p-3 ring-1 ring-white/8">
      <h4 className="text-[11px] font-medium tracking-wide text-white/50 uppercase">Rename them</h4>
      <input
        aria-label="A pattern for their names"
        className={FIELD}
        placeholder="{date} trip {n}"
        value={pattern}
        disabled={sending}
        onChange={(e) => setPattern(e.target.value)}
      />
      <div className="flex flex-wrap gap-1">
        {TOKENS.map(([token, says]) => (
          <button
            key={token}
            type="button"
            title={says}
            disabled={sending}
            className="rounded bg-white/8 px-1.5 py-0.5 font-mono text-[11px] text-white/75 hover:bg-white/15"
            onClick={() => setPattern((p) => p + token)}
          >
            {token}
          </button>
        ))}
        {open.some((d) => d.folder) && (
          <button type="button" disabled={sending} className="rounded bg-sky-400/15 px-1.5 py-0.5 text-[11px] text-sky-200 hover:bg-sky-400/25" onClick={() => setPattern("{folder}/{name}")}>
            Keep their folders
          </button>
        )}
        <span className="self-center text-[11px] text-white/40">each keeps its extension</span>
      </div>
      {names.length > 0 && (
        <ul className="grid gap-0.5 font-mono text-[11px] text-white/70">
          {names.slice(0, SHOWN).map((n, i) => (
            <li key={open[i].id} className="truncate">
              <span className="text-white/40">{open[i].name} →</span> {n}
            </li>
          ))}
          {names.length > SHOWN && <li className="text-white/40">and {names.length - SHOWN} more</li>}
        </ul>
      )}
      {problem && <p className="text-xs text-red-300">{problem}</p>}
      {!problem && twice > 0 && <p className="text-xs text-amber-300">Some get the same name: add {"{n}"} to number them</p>}
      <div className="flex items-center gap-3">
        <button
          type="button"
          disabled={sending || !names.length || Boolean(problem)}
          className="shrink-0 rounded-md bg-sky-400 px-2.5 py-1 text-xs font-medium whitespace-nowrap text-slate-950 hover:bg-sky-300 disabled:opacity-40"
          onClick={() => {
            dispatch({ type: "rename", names: open.map((d, i) => [d.id, names[i] === d.file.name ? null : names[i]]) });
            setPattern("");
          }}
        >
          Rename {open.length === 1 ? "it" : `all ${open.length}`}
        </button>
        {renamed.length > 0 && !sending && (
          <button type="button" className="flex items-center gap-1 text-xs whitespace-nowrap text-sky-300 hover:underline" onClick={() => dispatch({ type: "rename", names: renamed.map((d) => [d.id, null]) })}>
            <RotateCcw className="size-3" aria-hidden="true" /> Back to their own names
          </button>
        )}
      </div>
    </section>
  );
}
