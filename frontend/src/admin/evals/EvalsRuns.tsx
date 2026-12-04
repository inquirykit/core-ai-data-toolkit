// A dataset's Runs tab: a page of its runs, the form that starts one, the
// pick of two to compare, and the dataset's schedules, each making a run on
// its cadence.

import { useState, type FormEvent, type ReactNode } from "react";
import { CalendarClock, GitCompare, LoaderCircle, Play, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Progress } from "@/components/ui/progress";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { useTaskLabels } from "../../shared/categories";
import { CodeEditor } from "../../shared/code-editor";
import { errorText } from "../../shared/query";
import { cadenceBody, cadenceForm, describeCadence, taskStatus, type CadenceForm } from "../../shared/tasks";
import { CadenceFields, Field, Notice, SelectField, StatusBadge, StatusLabel } from "../../shared/components";
import type { Priority, Schedule, Status } from "../../shared/types";
import { fmtAgo, fmtClock, fmtInt } from "../../shared/format";
import { DataGrid, type GridColumn } from "../../shared/grid";
import type { Dataset, Run, Threshold } from "./evals";
import {
  compareHref,
  DATASET,
  evalsHref,
  parseObject,
  runProgress,
  RUN_SPLITS,
  splitText,
  LOWER_IS_BETTER,
  THRESHOLD_METRICS,
  thresholdBody,
  thresholdText,
} from "./evals";
import { MODEL_IDS_LIST, type CatalogInfo } from "../catalog";
import { Verdict } from "./EvalsRun";
import { PRIORITY_OPTIONS } from "../../shared/tasks";
import { key } from "../../shared/api";
import { DATASETS } from "../../shared/keys";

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
export function RunsTab(props: { dataset: Dataset; shown: Run[] | null; pager: ReactNode; runs: Run[] | null; catalog: CatalogInfo }) {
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
const SCHEDULES = key("/admin/evals/schedules");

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
