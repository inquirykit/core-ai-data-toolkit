// A dataset in the Evals section: its examples (added here, imported as
// JSON Lines, or saved from traces) and its runs, with the forms that start
// a run and pick two runs to compare.

import { useEffect, useState, type ChangeEvent, type FormEvent, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { CalendarClock, Download, GitCompare, LoaderCircle, Play, Plus, Trash2, Upload } from "lucide-react";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button, buttonVariants } from "@/components/ui/button";
import { Card, CardAction, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Progress } from "@/components/ui/progress";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { useTaskLabels } from "../../shared/categories";
import { downloadResponse } from "../../shared/browser";
import { CodeEditor } from "../../shared/code-editor";
import { errorText, poll, useReloadOn } from "../../shared/query";
import { cadenceBody, cadenceForm, describeCadence, POLL_ACTIVE_MS, taskStatus, type CadenceForm } from "../../shared/tasks";
import { Pager, useCursorPages } from "../layout";
import { CadenceFields, ConfirmButton, Field, Notice, Pane, SelectField, StatusBadge, StatusLabel, SubmitButton } from "../../shared/components";
import type { Status } from "../../shared/types";
import { fmtAgo, fmtClock, fmtInt, plural } from "../../shared/format";
import { DataGrid, type GridColumn } from "../../shared/grid";
import type { Dataset, Example, Priority, Run, Schedule, Threshold } from "../../shared/types";
import {
  compareHref,
  DATASET,
  DATASETS,
  evalsHref,
  EXAMPLES,
  inputPreview,
  outputPreview,
  parseObject,
  parseReference,
  referencePreview,
  runProgress,
  RUN_SPLITS,
  splitText,
  LOWER_IS_BETTER,
  THRESHOLD_METRICS,
  thresholdBody,
  thresholdText,
} from "./evals";
import { MODEL_IDS_LIST, type CatalogInfo } from "../catalog";
import { LabelTab } from "./EvalsLabel";
import { Verdict } from "./EvalsRun";
import { TrainDialog } from "./EvalsTrain";
import { PRIORITY_OPTIONS } from "../../shared/tasks";

// Examples a page of the examples tab shows.
const EXAMPLES_PAGE = 100;
// Runs a page of the runs tab shows.
const RUNS_PAGE = 50;

/** What an example added, imported, deleted or given another reference changes: the examples, and the counts the header and the list show. */
const EXAMPLES_CHANGED = [EXAMPLES, DATASET, DATASETS];

export function DatasetView(props: { dataset: Dataset; catalog: CatalogInfo }) {
  const client = useApi();
  const { dataset } = props;
  const [tab, setTab] = useState(dataset.examples && !dataset.runs ? "examples" : dataset.runs ? "runs" : "examples");

  // A page of the runs, newest first, polled on every tab while one of them has an activity: more will happen to it
  // (queued, running or being judged).
  const runPages = useCursorPages(dataset.id);
  const runPage = useQuery({
    queryKey: [...DATASET, dataset.id, "page", runPages.cursor],
    queryFn: ({ signal }) => client.get("/admin/runs", { params: { query: { dataset_id: dataset.id, limit: RUNS_PAGE, cursor: runPages.cursor } }, signal }),
    ...poll((d?: { runs: Run[] }) => (d?.runs.some((r) => !!r.activity) ? POLL_ACTIVE_MS : 0)),
  });
  const shownRuns = runPage.data?.runs ?? null;
  const nextRuns = runPage.data?.next ?? undefined;
  // Polled with the page, for its counts: runs are made and deleted meanwhile (by a schedule, its keep_last, a client).
  const query = useQuery({
    queryKey: [...DATASET, dataset.id],
    queryFn: ({ signal }) => client.get("/admin/datasets/{dataset_id}", { params: { path: { dataset_id: dataset.id } }, signal }),
    ...poll(shownRuns?.some((r) => !!r.activity) ? POLL_ACTIVE_MS : 0),
  });
  // The newest runs, as many as one page takes, to pick from (a finished run to compare or take suggestions from, a
  // schedule's newest run): read as a tab opens and as a run of the page starts, moves on (queued, running, judged)
  // or ends, not with each poll.
  const picks = useQuery({
    queryKey: [...DATASET, dataset.id, "runs"],
    queryFn: ({ signal }) => client.get("/admin/runs", { params: { query: { dataset_id: dataset.id, limit: 500 } }, signal }),
  });
  useReloadOn(shownRuns?.flatMap((r) => (r.activity ? [`${r.id}:${r.activity.kind}`] : [])).join(" ") ?? "", picks.refetch);
  const runs = picks.data?.runs ?? null;
  // The examples change only by what is done here (or by traces saved to the dataset): a page loaded once, not with
  // each poll.
  const pages = useCursorPages(dataset.id);
  const loadedExamples = client.useQuery("get", "/admin/datasets/{dataset_id}/examples", {
    params: { path: { dataset_id: dataset.id }, query: { limit: EXAMPLES_PAGE, cursor: pages.cursor } },
  });
  const { data } = query;
  const error = errorText(query.error) || errorText(loadedExamples.error) || errorText(runPage.error) || errorText(picks.error);
  const detail = data ?? null;
  const examples = loadedExamples.data?.examples ?? null;
  const pager = (
    <Pager
      start={pages.index * EXAMPLES_PAGE}
      shown={examples?.length ?? 0}
      count={detail?.examples ?? dataset.examples ?? null}
      hasPrevious={pages.hasPrevious}
      hasNext={!!loadedExamples.data?.next}
      loading={loadedExamples.isFetching}
      onPrevious={pages.previous}
      onNext={() => pages.next(loadedExamples.data?.next ?? undefined)}
    />
  );
  const runsPager = (runPages.hasPrevious || nextRuns) && (
    <div className="border-t px-4 py-2">
      <Pager
        start={runPages.index * RUNS_PAGE}
        shown={shownRuns?.length ?? 0}
        count={null}
        hasPrevious={runPages.hasPrevious}
        hasNext={!!nextRuns}
        // Not while a poll reads the same page again: only while another page loads.
        loading={runPage.isPlaceholderData}
        onPrevious={runPages.previous}
        onNext={() => runPages.next(nextRuns)}
      />
    </div>
  );
  useEffect(() => {
    if (error) toast.error("Could not load the dataset", { description: error });
  }, [error]);

  const exportJsonl = useAction(
    async () => downloadResponse(await client.raw("get", "/admin/datasets/{dataset_id}/export", { params: { path: { dataset_id: dataset.id } } }), `${dataset.name}.jsonl`),
    { failed: "Could not export" },
  );

  const remove = useAction(
    async () => {
      await client.delete("/admin/datasets/{dataset_id}", { params: { path: { dataset_id: dataset.id } } });
      location.hash = evalsHref();
    },
    { failed: "Could not delete the dataset", invalidates: [DATASETS] },
  );

  return (
    <Card className="gap-0 overflow-hidden py-0">
      <CardHeader className="border-b py-4">
        <CardTitle>{dataset.name}</CardTitle>
        <CardDescription>
          {dataset.description || "No description"} · {fmtInt(detail?.examples ?? dataset.examples)} examples
          {splitText(detail ?? dataset) && `, ${splitText(detail ?? dataset)}`} · {fmtInt(detail?.runs ?? dataset.runs)} runs
        </CardDescription>
        <CardAction className="flex gap-2">
          <TrainDialog dataset={dataset} />
          <SubmitButton type="button" variant="outline" size="sm" busy={exportJsonl.busy} icon={<Download aria-hidden="true" />} onClick={exportJsonl.run}>
            Export JSONL
          </SubmitButton>
          <ConfirmButton
            title={`Delete ${dataset.name}?`}
            body="Its examples, every run over it and their scores go with it. Export first if you want to keep them."
            cancel="Keep"
            busy={remove.busy}
            onConfirm={remove.run}
          />
        </CardAction>
      </CardHeader>
      {/* Labeling changes the examples: they load again when their tab opens. */}
      <Tabs value={tab} onValueChange={(t) => (setTab(t), t === "examples" ? loadedExamples.refetch() : picks.refetch())} className="gap-0">
        <div className="border-b px-4 py-3">
          <TabsList>
            <TabsTrigger value="examples">Examples</TabsTrigger>
            <TabsTrigger value="label">Label</TabsTrigger>
            <TabsTrigger value="runs">Runs</TabsTrigger>
          </TabsList>
        </div>
        <TabsContent value="examples">
          <ExamplesTab dataset={dataset} examples={examples} pager={pager} />
        </TabsContent>
        <TabsContent value="label">
          <LabelTab dataset={dataset} runs={runs ?? []} />
        </TabsContent>
        <TabsContent value="runs">
          <RunsTab dataset={dataset} shown={shownRuns} pager={runsPager} runs={runs} catalog={props.catalog} />
        </TabsContent>
      </Tabs>
    </Card>
  );
}

function ExamplesTab(props: { dataset: Dataset; examples: Example[] | null; pager: ReactNode }) {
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

/** The runs' columns; with ``split``, for a dataset that holds examples out, each says which it answered. */
const runColumns = (split: boolean): GridColumn<Run>[] => [
  {
    key: "run",
    label: "Run",
    className: "whitespace-normal",
    render: (r) => (
      <>
        <span className="font-medium">{r.name}</span>
        <div className="font-mono text-xs text-muted-foreground [overflow-wrap:anywhere]">
          {r.model_id}
          {r.task ? ` · ${r.task}` : ""}
          {split && r.split ? ` · ${RUN_SPLITS[r.split].toLowerCase()}` : ""}
          {Object.keys(r.params ?? {}).length ? ` · ${JSON.stringify(r.params)}` : ""}
        </div>
      </>
    ),
  },
  {
    key: "status",
    label: "Status",
    render: (r) => (
      <>
        <RunStatus run={r} />
        <Verdict run={r} />
      </>
    ),
  },
  { key: "done", label: "Done", align: "right", render: (r) => `${fmtInt(r.done)}/${fmtInt(r.total)}` },
  { key: "failed", label: "Failed", align: "right", className: (r) => (r.failed > 0 ? "text-critical-text" : undefined), render: (r) => fmtInt(r.failed) },
  { key: "started", label: "Started", className: "text-muted-foreground tabular-nums", render: (r) => (r.started ? fmtAgo(r.started) : "–") },
];

/** The runs tab: ``shown``, a page of the runs with its ``pager``, and ``runs``, the newest, to pick from. */
function RunsTab(props: { dataset: Dataset; shown: Run[] | null; pager: ReactNode; runs: Run[] | null; catalog: CatalogInfo }) {
  const client = useApi();
  const { dataset, shown, runs } = props;
  const taskLabel = useTaskLabels();
  const [model, setModel] = useState("");
  const [task, setTask] = useState("");
  const [params, setParams] = useState("{}");
  const [name, setName] = useState("");
  const [priority, setPriority] = useState<Priority>("normal");
  const [split, setSplit] = useState<keyof typeof RUN_SPLITS>("test");
  const held = dataset.test_share > 0;
  const [passMetric, setPassMetric] = useState("");
  const [passValue, setPassValue] = useState("");
  const [repeat, setRepeat] = useState<CadenceForm>(() => cadenceForm(null));
  const [pair, setPair] = useState<[string, string]>(["", ""]);
  const done = runs?.filter((r) => r.status === "succeeded") ?? [];

  const start = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      const parsed = parseObject(params || "{}", "Params");
      if (!parsed.ok) throw new Error(parsed.error);
      const threshold = thresholdBody(passMetric, passValue);
      if (typeof threshold === "string") throw new Error(threshold);
      const cadence = cadenceBody(repeat);
      if (typeof cadence === "string") throw new Error(cadence);
      const body = { dataset_id: dataset.id, model_id: model.trim(), task: task || null, params: parsed.value, name: name.trim(), priority, threshold, split };
      if (repeat.kind !== "none") return client.post("/admin/evals/schedules", { body: { ...body, ...cadence } });
      const run = await client.post("/admin/runs", { body });
      setName("");
      location.hash = evalsHref(dataset.id, run.id);
    },
    {
      notice: true,
      success: (made) => (made ? `Scheduled ${made.name}: ${describeCadence(made)}` : undefined),
      invalidates: [DATASET, DATASETS, SCHEDULES],
    },
  );

  return (
    <>
      <DataGrid columns={runColumns(held)} rows={shown ?? []} rowKey={(r) => r.id} loading={shown === null} rowHref={(r) => evalsHref(dataset.id, r.id)} empty="No runs yet" />
      {props.pager}
      <Schedules dataset={dataset} runs={runs ?? []} />
      <div className="grid gap-5 border-t p-4 lg:grid-cols-2">
        <form className="grid gap-3" onSubmit={start.run}>
          <h3 className="text-sm font-semibold">New run</h3>
          <Field label="Model" hint="Any model this service can load">
            <Input value={model} onChange={(e) => setModel(e.target.value)} list={MODEL_IDS_LIST} placeholder="org/model" required className="font-mono text-sm" />
          </Field>
          <div className="grid gap-3 sm:grid-cols-2">
            <SelectField
              label="Task"
              hint="Unset: each example's, else text-generation"
              value={task}
              onChange={setTask}
              none="The examples' own"
              options={props.catalog.tasks.map((t) => ({ value: t, label: taskLabel(t) }))}
            />
            <Field label="Name" hint="Unset: the model ID">
              <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. 7B, temperature 0" />
            </Field>
          </div>
          <Field label="Params (JSON, added to every input)" hint='e.g. {"temperature": 0.2, "max_length": 256}'>
            <CodeEditor aria-label="Params" language="json" minHeight="3.5rem" value={params} onChange={setParams} />
          </Field>
          <div className="grid gap-3 sm:grid-cols-2">
            <SelectField
              label="Pass if"
              hint="Checked when the run ends; a failed example fails it"
              value={passMetric}
              onChange={setPassMetric}
              none="No threshold"
              options={Object.entries(THRESHOLD_METRICS).map(([value, label]) => ({ value, label }))}
            />
            <Field label={LOWER_IS_BETTER.includes(passMetric) ? "At most" : "At least"} hint="0 to 1, such as 0.9">
              <Input type="number" step="any" value={passValue} onChange={(e) => setPassValue(e.target.value)} disabled={!passMetric} className="tabular-nums" />
            </Field>
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <SelectField
              label="Priority"
              hint="Queued runs start the most urgent first, then one whose model is loaded; live requests are high"
              value={priority}
              onChange={(v) => setPriority(v as Priority)}
              options={PRIORITY_OPTIONS}
            />
            {held && (
              <SelectField
                label="Examples"
                hint={splitText(dataset)}
                value={split}
                onChange={(v) => setSplit(v as keyof typeof RUN_SPLITS)}
                options={Object.entries(RUN_SPLITS).map(([value, label]) => ({ value, label }))}
              />
            )}
          </div>
          <div className="flex flex-wrap items-end gap-3">
            <CadenceFields label="Repeat" none="Once" form={repeat} onChange={setRepeat} />
          </div>
          <div className="flex items-center gap-3">
            <Button type="submit" size="sm" disabled={!model.trim() || !dataset.examples}>
              {repeat.kind === "none" ? <Play aria-hidden="true" /> : <CalendarClock aria-hidden="true" />}
              {repeat.kind === "none" ? "Start run" : "Schedule runs"}
            </Button>
            {!dataset.examples && <span className="text-xs text-muted-foreground">Add examples first</span>}
            <Notice notice={start.notice} />
          </div>
        </form>
        <div className="grid content-start gap-3">
          <h3 className="text-sm font-semibold">Compare two runs</h3>
          {[0, 1].map((i) => (
            <SelectField
              key={i}
              label={i ? "B" : "A"}
              value={pair[i]}
              onChange={(v) => setPair((p) => (i ? [p[0], v] : [v, p[1]]))}
              none="Pick a finished run…"
              options={done.map((r) => ({ value: r.id, label: r.name }))}
            />
          ))}
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={!pair[0] || !pair[1] || pair[0] === pair[1]}
            onClick={() => (location.hash = compareHref(dataset.id, pair[0], pair[1]))}
          >
            <GitCompare aria-hidden="true" />
            Compare
          </Button>
        </div>
      </div>
    </>
  );
}

/** GET /admin/evals/schedules, which a schedule made or deleted invalidates. */
const SCHEDULES = ["get", "/admin/evals/schedules"] as const;

/** The dataset's schedules, each making a run from its template on its cadence, with its newest run among ``runs``;
 * nothing while it has none. */
function Schedules({ dataset, runs }: { dataset: Dataset; runs: Run[] }) {
  const client = useApi();
  const query = client.useQuery("get", "/admin/evals/schedules", { params: { query: { dataset_id: dataset.id } } }, { select: (d) => d.schedules });
  const remove = useAction((s: Schedule) => client.delete("/admin/evals/schedules/{schedule_id}", { params: { path: { schedule_id: s.id } } }), {
    success: (_, s) => `Deleted the schedule ${s.name}; its runs are kept.`,
    failed: (s) => `Could not delete the schedule ${s.name}`,
    invalidates: [SCHEDULES],
  });
  const columns: GridColumn<Schedule>[] = [
    {
      key: "name",
      label: "Schedule",
      className: "whitespace-normal",
      render: (s) => (
        <>
          <span className="font-medium">{s.name}</span>
          <div className="font-mono text-xs text-muted-foreground [overflow-wrap:anywhere]">
            {String(s.params.model_id ?? "")}
            {s.params.threshold ? ` · pass if ${thresholdText({ threshold: s.params.threshold as Threshold, measured: null, failed: 0, passed: null })}` : ""}
          </div>
        </>
      ),
    },
    { key: "cadence", label: "Cadence", className: "font-mono text-xs whitespace-nowrap", render: (s) => describeCadence(s) },
    { key: "next", label: "Next run", className: "whitespace-nowrap tabular-nums", render: (s) => (s.next_run ? fmtClock(s.next_run, true) : "–") },
    {
      key: "last",
      label: "Last run",
      render: (s) => {
        const last = runs.find((r) => r.schedule_id === s.id);
        return last ? (
          <a href={evalsHref(dataset.id, last.id)} className="grid gap-0.5">
            <StatusBadge status={last.status} />
            <Verdict run={last} />
          </a>
        ) : (
          <span className="text-muted-foreground">–</span>
        );
      },
    },
    {
      key: "actions",
      headClassName: "w-0",
      render: (s) => (
        <Button type="button" variant="ghost" size="sm" aria-label={`Delete the schedule ${s.name}`} disabled={remove.running?.[0].id === s.id} onClick={() => remove.run(s)}>
          <Trash2 aria-hidden="true" />
        </Button>
      ),
    },
  ];
  if (!query.data?.length) return errorText(query.error) ? <p className="border-t px-4 py-3 text-sm text-critical-text">{errorText(query.error)}</p> : null;
  return (
    <div className="border-t">
      <h3 className="px-4 pt-3 text-sm font-semibold">Schedules</h3>
      <DataGrid columns={columns} rows={query.data} rowKey={(s) => s.id} empty="No schedules" />
    </div>
  );
}

/** A run's row: what it is doing, with a spinner while it runs or is judged, a dot otherwise. */
function RunStatus({ run }: { run: Run }) {
  const a = run.activity;
  const busy = a?.kind === "running" || a?.kind === "judging";
  const status: Status = { label: runProgress(run), color: !a && run.judge_error ? "var(--critical)" : taskStatus(run.status).color };
  return (
    <div className="min-w-32">
      {busy ? (
        <span className="flex items-center gap-2 whitespace-nowrap text-sm">
          <LoaderCircle className="size-3.5 animate-spin text-muted-foreground" aria-hidden="true" />
          {status.label}
        </span>
      ) : (
        <StatusLabel status={status} className="whitespace-nowrap text-sm" />
      )}
      {busy && a?.total ? <Progress value={((a.done ?? 0) / a.total) * 100} className="mt-1.5 h-1" /> : null}
      {run.error && <div className="mt-0.5 text-xs text-critical-text [overflow-wrap:anywhere]">{run.error}</div>}
    </div>
  );
}
