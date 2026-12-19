// A file's own fields for its row in its bucket (a label, a source), set before it is sent: for one file, or a group's
// or a box's files at once, the value filled in for each (send/names.ts: "{parent}" is the folder it was in). Listed
// and filtered on in the bucket as its own fields are.
import { useState } from "react";
import { Tag, X } from "lucide-react";
import { cn } from "@/lib/utils";
import type { Schemas } from "../../../shared/api";
import type { Dropped } from "../read/sniff";
import { filled } from "../send/names";
import { useDesk } from "../context";
import { FIELD } from "../parts";
import { MOST_FIELDS } from "../session";

/** A bucket's own fields, which a file's fields cannot be: tsc holds this to the API's BucketFile. */
const OWN: Record<keyof Schemas["BucketFile"], true> = {
  id: true,
  name: true,
  size: true,
  sha256: true,
  content_type: true,
  created: true,
  copied: true,
  original_sha256: true,
  original_size: true,
};

/** Why the service would refuse a field of this name (buckets/files.py); null when it takes it. */
function fieldProblem(name: string): string | null {
  if (!/^[A-Za-z][A-Za-z0-9_]{0,127}$/.test(name)) return "A field's name is letters, digits and underscores, starting with a letter";
  if (name in OWN) return `${name} is the bucket's own`;
  return null;
}

/** Each of a file's values shown, at most. */
const SHOWN = 6;

/** The fields of ``items`` (each one's values, how many have each), with one set for them all or taken off. */
export function FieldsFor({ items }: { items: Dropped[] }) {
  const { dispatch, session, sending } = useDesk();
  const [name, setName] = useState("");
  const [value, setValue] = useState("");
  const open = items.filter((d) => session.sent.get(d.id)?.state !== "done");
  if (!open.length) return null;
  const have = new Map<string, Map<string, number>>();
  for (const d of open) {
    for (const [k, v] of Object.entries(d.fields ?? {})) {
      const m = have.get(k) ?? new Map<string, number>();
      m.set(v, (m.get(v) ?? 0) + 1);
      have.set(k, m);
    }
  }
  const full = open.some((d) => Object.keys(d.fields ?? {}).length >= MOST_FIELDS && !(name in (d.fields ?? {})));
  const problem = name ? (fieldProblem(name) ?? (full ? `A file has at most ${MOST_FIELDS} fields` : null)) : null;
  // A value left empty for a file (its folder, for one dropped alone) sets nothing on it.
  const set = (n: string, v: string) => dispatch({ type: "fields", fields: open.map((d, i) => [d.id, { [n]: filled(v, d, i, open.length) || null }]) });
  const many = open.length > 1;
  return (
    <section className="grid gap-1.5">
      <h4 className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
        <Tag className="size-3" aria-hidden="true" /> Fields
      </h4>
      <p className="text-xs text-muted-foreground">Kept on {many ? "each one's" : "its"} row in the bucket, to find {many ? "them" : "it"} by: a label, a source.</p>
      {[...have].map(([k, values]) => (
        <div key={k} className="flex flex-wrap items-center gap-1 text-xs">
          <span className="font-mono text-foreground">{k}</span>
          {[...values].slice(0, SHOWN).map(([v, n]) => (
            <span key={v} className="max-w-40 truncate rounded bg-muted px-1.5 py-0.5 text-foreground" title={v}>
              {v}
              {many && <span className="text-muted-foreground"> · {n}</span>}
            </span>
          ))}
          {values.size > SHOWN && <span className="text-muted-foreground">and {values.size - SHOWN} more</span>}
          {!sending && (
            <button type="button" aria-label={`Take ${k} off`} title={`Take ${k} off`} className="rounded p-0.5 text-muted-foreground hover:bg-muted hover:text-foreground" onClick={() => set(k, "")}>
              <X className="size-3" />
            </button>
          )}
        </div>
      ))}
      <form
        className="flex items-center gap-1"
        onSubmit={(e) => {
          e.preventDefault();
          if (!name || problem || !value) return;
          set(name, value);
          setName("");
          setValue("");
        }}
      >
        <input aria-label="A field's name" placeholder="label" className={cn(FIELD, "w-28 font-mono", problem && "ring-critical")} value={name} disabled={sending} onChange={(e) => setName(e.target.value.trim())} />
        <input aria-label="Its value" placeholder={many ? "{parent}" : "cat"} className={cn(FIELD, "min-w-0 flex-1")} value={value} disabled={sending} onChange={(e) => setValue(e.target.value)} />
        <button type="submit" disabled={sending || !name || Boolean(problem) || !value} className="rounded-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground hover:bg-primary/90 disabled:opacity-40">
          Set
        </button>
      </form>
      {problem && <p className="text-xs text-critical-text">{problem}</p>}
      {name && value && !problem && (
        <p className="truncate font-mono text-[11px] text-muted-foreground">
          {open[0].name}: {name} = {filled(value, open[0], 0, open.length) || "(none)"}
        </p>
      )}
      <p className="text-[11px] text-muted-foreground">{"{parent}, {folder}, {name}, {date} and {n} are filled in for each."}</p>
      {open.some((d) => d.folder) && !have.has("label") && !sending && (
        <button type="button" className="justify-self-start rounded bg-primary/10 px-2 py-0.5 text-xs text-primary hover:bg-primary/20" onClick={() => set("label", "{parent}")}>
          Label {many ? "them" : "it"} by {many ? "their" : "its"} folder
        </button>
      )}
    </section>
  );
}
