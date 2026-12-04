// A dataset's Examples tab: its examples, a page at a time, each with its
// reference to edit, and the forms that add one or import JSON Lines.

import { useState, type ChangeEvent, type FormEvent, type ReactNode } from "react";
import { Plus, Trash2, Upload } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button, buttonVariants } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { CodeEditor } from "../../shared/code-editor";
import { Field, Notice, Pane, SubmitButton } from "../../shared/components";
import { plural } from "../../shared/format";
import { DataGrid, type GridColumn } from "../../shared/grid";
import type { Dataset, Example } from "./evals";
import {
  DATASET,
  EXAMPLES,
  inputPreview,
  outputPreview,
  parseObject,
  parseReference,
  referencePreview,
} from "./evals";
import { DATASETS } from "../../shared/keys";

/** What an example added, imported, deleted or given another reference changes: the examples, and the counts the header and the list show. */
const EXAMPLES_CHANGED = [EXAMPLES, DATASET, DATASETS];

export function ExamplesTab(props: { dataset: Dataset; examples: Example[] | null; pager: ReactNode }) {
  const client = useApi();
  const { dataset, examples } = props;
  const [input, setInput] = useState('{"text": ""}');
  const [reference, setReference] = useState("");
  const [task, setTask] = useState("");
  const [jsonl, setJsonl] = useState("");
  const [open, setOpen] = useState<string | null>(null);

  const add = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      const parsed = parseObject(input);
      if (!parsed.ok) throw new Error(parsed.error);
      await client.post("/admin/datasets/{dataset_id}/examples", {
        params: { path: { dataset_id: dataset.id } },
        body: { examples: [{ input: parsed.value, reference: parseReference(reference), task: task || null }] },
      });
      setReference("");
    },
    { notice: true, success: () => ({ text: "Example added", kind: "ok" }), invalidates: EXAMPLES_CHANGED },
  );

  const importLines = useAction(
    async () => {
      const r = await client.post("/admin/datasets/{dataset_id}/examples", { params: { path: { dataset_id: dataset.id } }, body: { jsonl } });
      setJsonl("");
      return r;
    },
    { success: (r) => `Imported ${plural(r.added, "example")}`, failed: "Could not import", invalidates: EXAMPLES_CHANGED },
  );

  const pickFile = (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (file) file.text().then(setJsonl);
    event.target.value = "";
  };

  const remove = useAction(
    async (id: string) => {
      await client.delete("/admin/datasets/{dataset_id}/examples/{example_id}", { params: { path: { dataset_id: dataset.id, example_id: id } } });
    },
    { failed: "Could not delete the example", invalidates: EXAMPLES_CHANGED },
  );

  // The opened example shows whole, the others cut to two lines.
  const columns: GridColumn<Example>[] = [
    {
      key: "input",
      label: "Input",
      className: "max-w-md whitespace-normal",
      render: (e) => (
        <>
          <span className={cn("[overflow-wrap:anywhere]", open !== e.id && "line-clamp-2")}>{inputPreview(e.input, 2000)}</span>
          {open === e.id && <Pane title="Input" value={e.input} className="mt-2" />}
          <div className="mt-1 text-xs text-muted-foreground">
            {e.task ?? "task of the run"}
            {e.split && (
              <Badge variant="outline" className="ml-1.5 px-1.5 py-0 text-[11px]">
                {e.split}
              </Badge>
            )}
            {e.tags.map((t) => (
              <Badge key={t} variant="secondary" className="ml-1.5 px-1.5 py-0 text-[11px]">
                {t}
              </Badge>
            ))}
          </div>
        </>
      ),
    },
    {
      key: "reference",
      label: "Reference",
      className: "max-w-xs whitespace-normal",
      render: (e) =>
        open === e.id ? (
          <ReferenceEditor key={e.id} dataset={dataset} example={e} />
        ) : (
          <span className="line-clamp-2 [overflow-wrap:anywhere]">{referencePreview(e.reference, 2000) || <span className="text-muted-foreground">none</span>}</span>
        ),
    },
    {
      key: "from",
      label: "From",
      className: "max-w-xs whitespace-normal text-xs text-muted-foreground",
      render: (e) =>
        e.source_model_id ? (
          <>
            <span className="font-mono [overflow-wrap:anywhere]">{e.source_model_id}</span>
            {e.source_output && (
              <div className={cn("mt-0.5 [overflow-wrap:anywhere]", open !== e.id && "line-clamp-2")}>answered: {outputPreview(e.source_output, 2000)}</div>
            )}
          </>
        ) : (
          "added by hand"
        ),
    },
    {
      key: "remove",
      headClassName: "w-10",
      render: (e) => (
        <SubmitButton
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label="Delete example"
          busy={remove.running?.[0] === e.id}
          icon={<Trash2 aria-hidden="true" />}
          onClick={(ev) => (ev.stopPropagation(), remove.run(e.id))}
        />
      ),
    },
  ];

  return (
    <>
      <div className="max-h-[560px] overflow-y-auto">
        <DataGrid
          columns={columns}
          rows={examples ?? []}
          rowKey={(e) => e.id}
          loading={examples === null}
          rowProps={() => ({ className: "align-top" })}
          onRow={(e) => setOpen(open === e.id ? null : e.id)}
          empty="No examples yet: add some below, or save traces to this dataset"
        />
      </div>
      <div className="border-t px-4 py-2">{props.pager}</div>
      <div className="grid gap-5 border-t p-4 lg:grid-cols-2">
        <form className="grid gap-3" onSubmit={add.run}>
          <h3 className="text-sm font-semibold">Add an example</h3>
          <Field label="Input (JSON, as POST /inference takes it)">
            <CodeEditor aria-label="Input" language="json" minHeight="6rem" value={input} onChange={setInput} />
          </Field>
          <Field label="Reference answer" hint="Text, or JSON for a structured result. Optional">
            <Textarea value={reference} onChange={(e) => setReference(e.target.value)} rows={2} />
          </Field>
          <Field label="Task" hint="Unset: the run's task">
            <Input value={task} onChange={(e) => setTask(e.target.value)} placeholder="text-generation" />
          </Field>
          <div className="flex items-center gap-3">
            <Button type="submit" size="sm">
              <Plus aria-hidden="true" />
              Add
            </Button>
            <Notice notice={add.notice} />
          </div>
        </form>
        <div className="grid content-start gap-3">
          <h3 className="text-sm font-semibold">Import JSON Lines</h3>
          <Field label="One example per line" hint='{"input": {...}, "reference": "...", "task": "...", "tags": [...]}, as the export writes'>
            <CodeEditor aria-label="Examples, one per line" language="jsonl" lineNumbers minHeight="9rem" value={jsonl} onChange={setJsonl} />
          </Field>
          <div className="flex items-center gap-2">
            <SubmitButton type="button" size="sm" busy={importLines.busy} icon={<Upload aria-hidden="true" />} onClick={importLines.run} disabled={!jsonl.trim()}>
              Import
            </SubmitButton>
            <label className={cn(buttonVariants({ variant: "outline", size: "sm" }), "cursor-pointer")}>
              Choose a file…
              <input type="file" accept=".jsonl,.json,.txt" className="sr-only" onChange={pickFile} />
            </label>
          </div>
        </div>
      </div>
    </>
  );
}

/** An opened example's reference, to correct or take away (it is then one to label again). */
function ReferenceEditor(props: { dataset: Dataset; example: Example }) {
  const client = useApi();
  const start = typeof props.example.reference === "string" ? props.example.reference : props.example.reference == null ? "" : JSON.stringify(props.example.reference);
  const [text, setText] = useState(start);
  const save = useAction(
    async (reference: unknown) => {
      await client.patch("/admin/datasets/{dataset_id}/examples/{example_id}", {
        params: { path: { dataset_id: props.dataset.id, example_id: props.example.id } },
        body: { reference },
      });
    },
    { failed: "Could not change the reference", invalidates: EXAMPLES_CHANGED },
  );
  return (
    // A click here edits, not closes the row.
    <div className="grid gap-2" onClick={(e) => e.stopPropagation()}>
      <Textarea aria-label="Reference" value={text} onChange={(e) => setText(e.target.value)} rows={2} />
      <div className="flex gap-2">
        <SubmitButton type="button" size="sm" busy={save.busy} disabled={text === start} onClick={() => save.run(parseReference(text))}>
          Save
        </SubmitButton>
        {props.example.reference != null && (
          <Button type="button" size="sm" variant="ghost" disabled={save.busy} onClick={() => save.run(null)}>
            Take away
          </Button>
        )}
      </div>
    </div>
  );
}
