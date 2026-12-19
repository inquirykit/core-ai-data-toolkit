// The rows on a text's card (steps/rows.ts): their first ones on the card, and all of them in a dialog, where each value
// can be corrected beside the text and the picture it was taken from before a table gets them.
import { useEffect, useMemo, useRef, useState } from "react";
import { Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { cn } from "@/lib/utils";
import { fmtInt, plural } from "../../../shared/format";
import { DataGrid, type GridColumn } from "../../../shared/grid";
import { useActs, useDesk } from "../context";
import { FIELD } from "../parts";
import { cardsOf, goingUp, type TextCard } from "../session";
import { columnsOf, fieldsIn, kindOf, readRows, sourceOf, typedAs, writeRows, type Field, type Row, type Value } from "../steps/rows";
import { useFileText, useFileUrl } from "./media";

/** As many as fit on the card. */
const COLUMNS = 3;
const ROWS = 3;

const shown = (v: Value | undefined) => (v === null || v === undefined ? "" : typeof v === "boolean" ? (v ? "yes" : "no") : String(v));

export function RowsFace({ t }: { t: TextCard }) {
  const { checkRows } = useActs();
  const rows = useMemo(() => readRows(t.text), [t.text]);
  const all = columnsOf(rows);
  const columns = all.slice(0, COLUMNS);
  return (
    <div className="flex h-28 flex-col text-[11px]">
      <div className="grid min-h-0 flex-1 content-start gap-x-2 overflow-hidden" style={{ gridTemplateColumns: `repeat(${Math.max(1, columns.length)}, minmax(0, 1fr))` }}>
        {columns.map((c) => (
          <span key={c} className="truncate border-b py-0.5 font-medium">
            {c}
          </span>
        ))}
        {rows.slice(0, ROWS).flatMap((r, i) =>
          columns.map((c) => (
            <span key={`${i} ${c}`} className="truncate border-b py-0.5 text-muted-foreground" title={shown(r[c])}>
              {shown(r[c]) || "–"}
            </span>
          )),
        )}
      </div>
      <button type="button" className="nodrag justify-self-start text-left text-primary hover:underline" onClick={() => checkRows(t.id)}>
        Check {rows.length === 1 ? "the row" : `the ${plural(rows.length, "row")}`}
        {all.length > columns.length && `, ${plural(all.length, "field")}`}
      </button>
    </div>
  );
}

export function RowsDialog({ id, onClose }: { id: string | null; onClose(): void }) {
  const { session } = useDesk();
  const t = session.texts.find((x) => x.id === id);
  return (
    <Dialog open={Boolean(t)} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="flex max-h-[85vh] flex-col sm:max-w-5xl">
        <DialogHeader>
          <DialogTitle>{t?.name}</DialogTitle>
          <DialogDescription>Correct what was read wrong: it is kept as you type. A source's name shows what its row was taken from.</DialogDescription>
        </DialogHeader>
        {t && <Rows t={t} />}
      </DialogContent>
    </Dialog>
  );
}

function Rows({ t }: { t: TextCard }) {
  const { session, dispatch } = useDesk();
  const [open, setOpen] = useState<string | null>(null);
  const rows = readRows(t.text);
  const fixed = goingUp(session.sent.get(t.id)) || session.runs.get(t.id)?.state === "running";
  const making = session.making.get(t.id);
  const fields = new Map(fieldsIn(making?.step.prompt ?? "").fields.map((f) => [f.name, f]));
  const names = new Map(cardsOf(session).map((c) => [c.id, c.name]));
  const from = new Set(rows.map(sourceOf));
  const without = (making?.sources ?? []).filter((id) => !from.has(id)).map((id) => names.get(id));
  const nameOf = (r: Row) => names.get(sourceOf(r)) ?? "a card taken off the desk";
  const keep = (next: Row[]) => dispatch({ type: "text", id: t.id, text: writeRows(next) });
  const columns: GridColumn<Row>[] = [
    {
      key: "from",
      label: "Taken from",
      render: (r) => (
        <button type="button" aria-expanded={open === r.id} className="max-w-52 truncate text-primary hover:underline" onClick={() => setOpen(open === r.id ? null : String(r.id))}>
          {nameOf(r)}
        </button>
      ),
    },
    // A field's name may be "from" too.
    ...columnsOf(rows).map((c) => ({
      key: `field ${c}`,
      label: c,
      render: (r: Row) => <Cell label={`${c} of ${nameOf(r)}`} value={r[c]} field={fields.get(c)} fixed={fixed} onChange={(v) => keep(rows.map((x) => (x === r ? { ...x, [c]: v } : x)))} />,
    })),
    {
      key: "remove",
      label: "",
      render: (r) => (
        <Button type="button" variant="ghost" size="icon-sm" aria-label={`Leave out the row of ${nameOf(r)}`} title="Leave this row out" disabled={fixed} onClick={() => keep(rows.filter((x) => x !== r))}>
          <Trash2 aria-hidden="true" />
        </Button>
      ),
    },
  ];
  return (
    <div className="min-h-0 space-y-3 overflow-auto">
      {without.length > 0 && (
        <p className="text-xs text-muted-foreground">
          No row here from {fmtInt(without.length)} of {fmtInt(making!.sources.length)} cards: {without.join(", ")}
        </p>
      )}
      <DataGrid
        aria-label="The rows"
        columns={columns}
        rows={rows}
        rowKey={(r, i) => String(r.id ?? i)}
        empty="No row is left: run the step again to have them back."
        headerClassName="bg-muted/50"
        detail={(r) => open !== null && r.id === open && <Source id={sourceOf(r)} />}
      />
    </div>
  );
}

/** One value, kept as it is typed when it is of its field's kind; said, and not kept, when it is not. */
function Cell({ label, value, field, fixed, onChange }: { label: string; value: Value | undefined; field?: Field; fixed: boolean; onChange(v: Value): void }) {
  const [typed, setTyped] = useState(shown(value));
  // Of the value it opened with: one emptied would be a text from then on.
  const [was] = useState(() => kindOf(value));
  const kind = field?.kind ?? was;
  // What the card has of it: a value that came from elsewhere (its step ran again) is shown.
  const told = useRef(value);
  useEffect(() => {
    if (value === told.current) return;
    told.current = before.current = value;
    setTyped(shown(value));
  }, [value]);
  // What it was when the typing began: put back while what is typed is not of its kind, as its start may have been ("1,2"
  // of "1,200").
  const before = useRef(value);
  const keep = (v: Value) => {
    if (v === told.current) return;
    told.current = v;
    onChange(v);
  };
  const wrong = typedAs(kind, typed) === undefined;
  return (
    <input
      aria-label={label}
      aria-invalid={wrong}
      title={wrong ? `Not kept: this is no ${[kind.words[0], kind.how].filter(Boolean).join(", ")}` : undefined}
      placeholder="empty"
      disabled={fixed}
      className={cn(FIELD, "min-w-28", wrong && "border-critical")}
      value={typed}
      onFocus={() => (before.current = value)}
      onChange={(e) => {
        setTyped(e.target.value);
        const v = typedAs(kind, e.target.value);
        keep(v === undefined ? (before.current ?? null) : v);
      }}
    />
  );
}

/** As much of a text file as is shown beside its row: more than a model reads of it. */
const SHOWN = 200_000;

/** What a row was taken from: the words, and the picture they were read from; a PDF opens in a tab of its own. */
function Source({ id }: { id: string }) {
  const { session } = useDesk();
  const card = session.texts.find((t) => t.id === id);
  const from = session.making.get(id)?.sources ?? [];
  const file = session.files.find((d) => d.id === id && !d.away);
  const picture = session.files.find((d) => from.includes(d.id) && d.group === "image" && !d.away);
  const words = useFileText(file?.group === "text" ? file.file : null, SHOWN);
  // A PDF alone: a page (HTML) opened so would run as one of this service's.
  const pdf = file?.kind === "PDF document" ? file : undefined;
  const url = useFileUrl(picture?.file ?? pdf?.file);
  const text = card?.text ?? words;
  if (pdf && url)
    return (
      <a href={url} target="_blank" rel="noreferrer" className="text-xs text-primary hover:underline">
        Open {pdf.name} in a tab
      </a>
    );
  if (text === undefined) return <p className="text-xs text-muted-foreground">It cannot be shown here: look at its card on the desk.</p>;
  return (
    <div className="flex max-h-96 gap-4 overflow-auto">
      {picture && url && <img src={url} alt={picture.name} className="max-w-[50%] self-start" />}
      <pre className="min-w-0 flex-1 font-sans text-xs whitespace-pre-wrap">{text}</pre>
    </div>
  );
}
