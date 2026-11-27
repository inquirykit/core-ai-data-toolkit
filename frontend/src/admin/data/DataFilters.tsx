// The filters of a page the server filters: a table's rows (TableBrowser.tsx) and an edge type's edges
// (DataGraphRows.tsx). Each is a field, what it compares (= unless another of FILTER_OPERATORS) and a value, sent as
// typed (``price:gte=10``), which the list routes read; the chips under the form show them, each taken out on its own.
import { useId, useState, type FormEvent } from "react";
import { ListFilter, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { FILTER_OPERATORS, filterKey, filterLabel, type FilterOperator, type ListQuery } from "./data";

/** A filter to add: a field, what it compares (= by default) and a value; ``onAdd`` gets its key (``price:gte``). */
export function FilterForm({ columns, onAdd }: { columns: string[]; onAdd(key: string, value: string): void }) {
  const [field, setField] = useState("");
  const [op, setOp] = useState<FilterOperator>("");
  const [value, setValue] = useState("");
  const listId = useId();
  const submit = (event: FormEvent) => {
    event.preventDefault();
    onAdd(filterKey(field.trim(), op), value);
    setField("");
    setOp("");
    setValue("");
  };
  return (
    <form className="flex flex-wrap items-center gap-2" onSubmit={submit}>
      <ListFilter className="size-4 text-muted-foreground" aria-hidden="true" />
      <Input
        aria-label="Field"
        placeholder="field"
        list={listId}
        required
        pattern="[A-Za-z_][A-Za-z0-9_]*"
        autoComplete="off"
        className="h-8 w-36 font-mono text-xs"
        value={field}
        onChange={(e) => setField(e.target.value)}
      />
      {/* "" is equality: a Select item cannot have an empty value, so it is "=" there. */}
      <Select value={op || "="} onValueChange={(v) => setOp(v === "=" ? "" : (v as FilterOperator))}>
        <SelectTrigger size="sm" className="w-16 font-mono" aria-label="Compare" title="≠ keeps the rows without the field too; > ≥ < ≤ compare numbers, or texts (2026-01-01 before 2026-02-01)">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {FILTER_OPERATORS.map(([o, sign]) => (
            <SelectItem key={sign} value={o || "="}>
              {sign}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <Input
        aria-label="Value"
        placeholder='value, 30, true, null, "30"'
        title='Numbers, true, false and null match as such; quote to match text: "30". A list field matches when it holds the value.'
        autoComplete="off"
        className="h-8 w-52 font-mono text-xs"
        value={value}
        onChange={(e) => setValue(e.target.value)}
      />
      <Button type="submit" variant="secondary" size="sm">
        Filter
      </Button>
      <datalist id={listId}>
        {columns.map((c) => (
          <option key={c} value={c} />
        ))}
      </datalist>
    </form>
  );
}

/** The filters applied, a chip each that takes it out, and Clear for all of them; nothing while there are none. */
export function FilterChips(props: { filters: ListQuery["filters"]; onChange(filters: ListQuery["filters"]): void }) {
  const { filters, onChange } = props;
  if (!filters.length) return null;
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      {filters.map(([field, value], i) => (
        <Badge key={i} variant="secondary" className="gap-1 pr-1 font-mono">
          {filterLabel(field)} {value}
          <button
            type="button"
            aria-label={`Remove filter ${field}`}
            className="grid size-4 place-items-center rounded-sm hover:bg-background"
            onClick={() => onChange(filters.filter((_, j) => j !== i))}
          >
            <X className="size-3" />
          </button>
        </Badge>
      ))}
      <Button type="button" variant="ghost" size="sm" className="h-6 px-2 text-xs" onClick={() => onChange([])}>
        Clear
      </Button>
    </div>
  );
}
