// A run in the Evals section: a summary per metric (MetricChip, also on
// EvalsCompare.tsx), its items with their outputs and scores a page at a time,
// and the dialogs that score the outputs with metrics or start the LLM judge.

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronRight, CircleStop, FlaskConical, Gavel, LoaderCircle, RotateCcw } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Card, CardAction, CardDescription, CardFooter, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Progress } from "@/components/ui/progress";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { errorText, poll, useReloadOn } from "../../shared/query";
import { POLL_ACTIVE_MS, taskStatus } from "../../shared/tasks";
import { ConfirmButton, EmptyCard, Field, Pane, SelectField, StatusLabel, SubmitButton } from "../../shared/components";
import { fmtInt, fmtMs } from "../../shared/format";
import { DataGrid, type GridColumn } from "../../shared/grid";
import type { Dataset, MetricsInfo, Run, RunItem, RunSummary } from "./evals";
import {
  DATASET,
  RUN,
  TONE_CLASS,
  evalsHref,
  fmtMean,
  fmtScore,
  inputPreview,
  metricLabel,
  outputPreview,
  referencePreview,
  runProgress,
  scoreTone,
  thresholdText,
} from "./evals";
import { MODEL_IDS_LIST } from "../catalog";
import { DetailSkeleton, Pager, useCursorPages } from "../layout";
import { ClassificationReportView, EntityReportView } from "./EvalsReport";
import { DATASETS } from "../../shared/keys";

const ITEMS_PAGE = 100;

export function RunView(props: { dataset: Dataset; runId: string }) {
  const client = useApi();
  const { dataset, runId } = props;
  const [open, setOpen] = useState<string | null>(null);

  // The run with its summary, polled while it is queued, running or being judged: the database counts it, so no item
  // is sent or read for it however many the run has.
  const query = useQuery({
    queryKey: [...RUN, runId],
    queryFn: ({ signal }) => client.get("/admin/runs/{run_id}", { params: { path: { run_id: runId } }, signal }),
    ...poll((run?: RunSummary) => (run?.activity ? POLL_ACTIVE_MS : 0)),
  });
  const run = query.data ?? null;
  // Queued, running or being judged: more will happen to it (its activity says what).
  const live = !!run?.activity;
  // A page of its items, polled with it (outputs arrive, scores replace each other), and read once more as it ends.
  const pages = useCursorPages(runId);
  const itemsQuery = useQuery({
    queryKey: [...RUN, runId, "items", pages.cursor],
    queryFn: ({ signal }) =>
      client.get("/admin/runs/{run_id}/items", { params: { path: { run_id: runId }, query: { limit: ITEMS_PAGE, cursor: pages.cursor } }, signal }),
    ...poll(live ? POLL_ACTIVE_MS : 0),
  });
  useReloadOn(live, itemsQuery.refetch);
  // The dataset's runs to judge against, as many as one page takes: they change when this page acts, not as it runs.
  const siblingsQuery = useQuery({
    queryKey: [...RUN, "siblings", dataset.id],
    queryFn: ({ signal }) => client.get("/admin/runs", { params: { query: { dataset_id: dataset.id, limit: 500 } }, signal }),
  });
  const error = errorText(query.error) || errorText(itemsQuery.error);
  const items = itemsQuery.data?.items ?? [];
  const siblings = siblingsQuery.data?.runs ?? [];
  const { data: metrics } = client.useQuery("get", "/admin/evals/metrics");

  const cancel = useAction(
    async () => {
      await client.post("/admin/runs/{run_id}/cancel", { params: { path: { run_id: runId } } });
    },
    { failed: "Could not cancel", invalidates: [RUN] },
  );
  const resume = useAction(
    async () => {
      await client.post("/admin/runs/{run_id}/resume", { params: { path: { run_id: runId } } });
    },
    { failed: "Could not resume", invalidates: [RUN] },
  );
  const remove = useAction(
    async () => {
      await client.delete("/admin/runs/{run_id}", { params: { path: { run_id: runId } } });
      location.hash = evalsHref(dataset.id);
    },
    { failed: "Could not delete the run", invalidates: [DATASET, DATASETS] },
  );

  if (error) return <EmptyCard icon={FlaskConical} title="Could not load the run" body={error} />;
  if (!run) return <DetailSkeleton />;
  const metricNames = Object.keys(run.summary).sort();
  const status = taskStatus(run.status);
  return (
    <Card className="gap-0 overflow-hidden py-0">
      <CardHeader className="border-b py-4">
        <CardTitle className="flex flex-wrap items-center gap-2">
          <a href={evalsHref(dataset.id)} className="text-muted-foreground hover:text-foreground">
            {dataset.name}
          </a>
          <ChevronRight className="size-4 text-muted-foreground" aria-hidden="true" />
          {run.name}
        </CardTitle>
        <CardDescription>
          <span className="flex flex-wrap items-center gap-x-3 gap-y-1">
            <span className="font-mono [overflow-wrap:anywhere]">{run.model_id}</span>
            {run.task && <span>{run.task}</span>}
            {run.split && run.split !== "all" && <span>the {run.split} side</span>}
            {Object.keys(run.params ?? {}).length > 0 && <span className="font-mono text-xs">{JSON.stringify(run.params)}</span>}
            <StatusLabel status={{ label: runProgress(run), color: status.color }} className="gap-1.5" />
            <span className="tabular-nums">
              {fmtInt(run.done)}/{fmtInt(run.total)} done{run.failed ? `, ${fmtInt(run.failed)} failed` : ""}
            </span>
            {run.started && run.finished && <span className="tabular-nums">took {fmtMs((run.finished - run.started) * 1000)}</span>}
            <Verdict run={run} />
          </span>
        </CardDescription>
        <CardAction className="flex flex-wrap gap-2">
          {live && (
            <SubmitButton type="button" variant="outline" size="sm" busy={cancel.busy} icon={<CircleStop aria-hidden="true" />} onClick={cancel.run}>
              Cancel
            </SubmitButton>
          )}
          {/* A queued run with an error waits for its retry: a resume starts it now. */}
          {(run.status === "failed" || run.status === "cancelled" || (run.status === "queued" && run.error)) && (
            <SubmitButton
              type="button"
              variant="outline"
              size="sm"
              busy={resume.busy}
              icon={<RotateCcw aria-hidden="true" />}
              onClick={resume.run}
              title="Goes on from where it stopped; the examples answered already are kept"
            >
              Resume
            </SubmitButton>
          )}
          {run.status === "succeeded" && metrics && <ScoreDialog run={run} metrics={metrics} />}
          {run.status === "succeeded" && metrics && <JudgeDialog run={run} metrics={metrics} others={siblings.filter((r) => r.id !== run.id && r.status === "succeeded")} />}
          <ConfirmButton
            iconOnly
            label="Delete run"
            action="Delete"
            title="Delete this run?"
            body="Its outputs and scores are removed. The dataset stays."
            cancel="Keep"
            busy={remove.busy}
            onConfirm={remove.run}
          />
        </CardAction>
      </CardHeader>

      {run.activity && (run.activity.kind === "judging" || run.activity.kind === "running") && (
        <div className="flex items-center gap-3 border-b px-6 py-2 text-sm">
          <LoaderCircle className="size-4 animate-spin text-muted-foreground" aria-hidden="true" />
          <span>{runProgress(run)}</span>
          {run.activity.total ? <Progress value={((run.activity.done ?? 0) / run.activity.total) * 100} className="h-1.5 max-w-xs flex-1" /> : null}
        </div>
      )}
      {!run.activity && (run.judge_error || run.judge_stopped) && (
        <div className={`border-b px-6 py-2 text-sm [overflow-wrap:anywhere] ${run.judge_error ? "text-critical-text" : "text-muted-foreground"}`}>
          {runProgress(run)}
        </div>
      )}

      {metricNames.length > 0 && (
        <div className="flex flex-wrap gap-2 border-b px-6 py-3" aria-label="Summary">
          {metricNames.map((m) => (
            <MetricChip key={m} metric={m} summary={run.summary[m]} runs={siblings} />
          ))}
        </div>
      )}
      {run.classification && <ClassificationReportView report={run.classification} />}
      {run.entities && <EntityReportView report={run.entities} />}

      <div className="max-h-[70svh] overflow-y-auto">
        <DataGrid
          columns={itemColumns(run.summary, siblings, pages.index * ITEMS_PAGE)}
          rows={items}
          rowKey={(item) => item.id}
          rowProps={() => ({ className: "align-top" })}
          onRow={(item) => setOpen(open === item.id ? null : item.id)}
          detail={(item) => open === item.id && <ItemDetail item={item} />}
          empty={run.status === "queued" ? "Waiting for earlier runs to finish" : "No outputs yet"}
        />
      </div>
      {(pages.hasPrevious || itemsQuery.data?.next) && (
        <div className="border-t px-6 py-2">
          <Pager
            start={pages.index * ITEMS_PAGE}
            shown={items.length}
            count={run.done}
            hasPrevious={pages.hasPrevious}
            hasNext={!!itemsQuery.data?.next}
            loading={itemsQuery.isFetching}
            onPrevious={pages.previous}
            onNext={() => pages.next(itemsQuery.data?.next ?? undefined)}
          />
        </div>
      )}
      <CardFooter className="border-t py-3 text-xs text-muted-foreground">
        Click a row for the full input, output and the judge's reasoning. Scores replace earlier ones of the same metric; an output the judge could not grade shows why, and judging again asks for it afresh.
      </CardFooter>
    </Card>
  );
}

const PASSED = { label: "Passed", color: "var(--good)" };
const FAILED = { label: "Failed", color: "var(--critical)" };

/** Whether a run with a threshold passed it ("Passed · accuracy 93% ≥ 90%"); its goal while it has not ended. */
export function Verdict({ run }: { run: Run }) {
  if (!run.threshold) return null;
  const text = thresholdText(run);
  if (run.passed == null) return <span className="text-xs text-muted-foreground">pass if {text}</span>;
  return <StatusLabel status={run.passed ? PASSED : FAILED} className="gap-1.5 text-xs" title={text} />;
}

export function MetricChip({ metric, summary, runs }: { metric: string; summary: RunSummary["summary"][string]; runs: Run[] }) {
  const tone = scoreTone(summary.mean, summary.lower_is_better ?? false);
  return (
    <div className="rounded-md border px-2.5 py-1.5 text-sm">
      <span className="text-xs text-muted-foreground">{metricLabel(metric, runs)}</span>
      <div className={cn("font-semibold tabular-nums", tone && TONE_CLASS[tone])}>
        {fmtMean(summary, metric)}
        <span className="ml-1.5 text-xs font-normal text-muted-foreground">
          {summary.scored}/{summary.count}
        </span>
      </div>
    </div>
  );
}

/** An item's score of ``metric``: the newest, when there are several. */
const scoreOf = (item: RunItem, metric: string) => item.scores.filter((s) => s.metric === metric).pop();

/** The items' columns: the fixed ones, then one per metric scored (named after the other run, for a pairwise one);
 * ``start``: the number of the page's first item, less one. */
function itemColumns(summary: RunSummary["summary"], runs: Run[], start: number): GridColumn<RunItem>[] {
  const metrics = Object.keys(summary).sort();
  return [
    { key: "n", label: "#", headClassName: "w-8", className: "text-muted-foreground tabular-nums", render: (_, i) => start + i + 1 },
    {
      key: "input",
      label: "Input",
      className: "min-w-44 max-w-xs whitespace-normal",
      render: (item) => <span className="line-clamp-3 [overflow-wrap:anywhere]">{inputPreview(item.input)}</span>,
    },
    {
      key: "output",
      label: "Output",
      className: "min-w-52 max-w-sm whitespace-normal",
      render: (item) =>
        item.status === "ok" ? (
          <span className="line-clamp-3 [overflow-wrap:anywhere]">{outputPreview(item.output)}</span>
        ) : (
          <span className="text-critical-text [overflow-wrap:anywhere]">{item.error ?? "failed"}</span>
        ),
    },
    {
      key: "reference",
      label: "Reference",
      className: "min-w-36 max-w-xs whitespace-normal text-muted-foreground",
      render: (item) => <span className="line-clamp-3 [overflow-wrap:anywhere]">{referencePreview(item.reference) || "–"}</span>,
    },
    {
      key: "time",
      label: "Time",
      align: "right",
      render: (item) => (
        <>
          {fmtMs(item.duration_ms)}
          {item.cold && <div className="text-xs text-muted-foreground">cold</div>}
        </>
      ),
    },
    ...metrics.map(
      (m): GridColumn<RunItem> => ({
        key: m,
        label: metricLabel(m, runs),
        align: "right",
        headClassName: "whitespace-nowrap",
        className: (item) => {
          const tone = scoreTone(scoreOf(item, m)?.value, summary[m].lower_is_better ?? false);
          return tone ? TONE_CLASS[tone] : undefined;
        },
        title: (item) => scoreOf(item, m)?.rationale ?? undefined,
        render: (item) => {
          const score = scoreOf(item, m);
          return fmtScore(score?.value, m, score?.label);
        },
      }),
    ),
  ];
}

/** Under an opened item: its full input, output, reference and baseline, and the judge's reasoning. */
function ItemDetail({ item }: { item: RunItem }) {
  const rationales = item.scores.filter((s) => s.rationale);
  return (
    <>
      <div className="grid gap-4 py-2 lg:grid-cols-2">
        <Pane title="Input" value={item.input} />
        <Pane title="Output" value={item.output} empty={item.error ?? "No output"} />
        {item.reference != null && <Pane title="Reference" value={item.reference} />}
        {item.source_output && <Pane title={`Baseline (${item.source_model_id ?? "the traced model"})`} value={item.source_output} />}
      </div>
      {rationales.length > 0 && (
        <dl className="grid gap-2 py-2 text-sm">
          {rationales.map((s) => (
            <div key={s.id} className="grid gap-0.5">
              <dt className="text-xs font-medium text-muted-foreground">
                {metricLabel(s.metric)} · {fmtScore(s.value, s.metric, s.label)}
                {s.judge ? ` · judged by ${s.judge}` : ""}
              </dt>
              <dd className="[overflow-wrap:anywhere]">{s.rationale}</dd>
            </div>
          ))}
        </dl>
      )}
    </>
  );
}

type MetricName = MetricsInfo["metrics"][number]["name"];

function ScoreDialog(props: { run: RunSummary; metrics: MetricsInfo }) {
  const client = useApi();
  const [open, setOpen] = useState(false);
  const [chosen, setChosen] = useState<MetricName[]>(["exact_match", "contains"]);
  const toggle = (name: MetricName, on: boolean) => setChosen((c) => (on ? [...new Set([...c, name])] : c.filter((m) => m !== name)));
  const score = useAction(
    async () => {
      await client.post("/admin/runs/{run_id}/score", { params: { path: { run_id: props.run.id } }, body: { metrics: chosen } });
      setOpen(false);
    },
    { failed: "Could not score", invalidates: [RUN] },
  );
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <Button type="button" variant="outline" size="sm" onClick={() => setOpen(true)}>
        <FlaskConical aria-hidden="true" />
        Score
      </Button>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Score with metrics</DialogTitle>
          <DialogDescription>These need no model. Metrics that compare with a reference score nothing on examples without one.</DialogDescription>
        </DialogHeader>
        <div className="grid gap-3">
          {props.metrics.metrics.map((m) => (
            <label key={m.name} className="flex items-start gap-3 text-sm">
              <Checkbox checked={chosen.includes(m.name)} onCheckedChange={(v) => toggle(m.name, v === true)} className="mt-0.5" />
              <span>
                <span className="font-medium">{metricLabel(m.name)}</span>
                <span className="block text-xs text-muted-foreground">{m.description}</span>
              </span>
            </label>
          ))}
        </div>
        <DialogFooter>
          <SubmitButton type="button" onClick={score.run} busy={score.busy} disabled={!chosen.length}>
            Score {fmtInt(props.run.done)} outputs
          </SubmitButton>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function JudgeDialog(props: { run: RunSummary; metrics: MetricsInfo; others: Run[] }) {
  const client = useApi();
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState<"rubric" | "pairwise">("rubric");
  const [against, setAgainst] = useState("");
  const [model, setModel] = useState(props.metrics.judge.model);
  const [rubric, setRubric] = useState(props.metrics.judge.rubric);

  const start = useAction(
    async () => {
      await client.post("/admin/runs/{run_id}/judge", {
        params: { path: { run_id: props.run.id } },
        body: {
          against: mode === "pairwise" ? against : null,
          model: model.trim(),
          rubric,
        },
      });
      setOpen(false);
      toast.success("Judging started", { description: "Scores appear when it finishes." });
    },
    { failed: "Could not start the judge", invalidates: [RUN] },
  );

  const ready = model.trim() && (mode === "rubric" || against);
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <Button type="button" variant="outline" size="sm" onClick={() => setOpen(true)}>
        <Gavel aria-hidden="true" />
        Judge
      </Button>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>Judge with a model</DialogTitle>
          <DialogDescription>
            A chat model scores each output against the rubric, or says which of two runs answered better (asked in both orders; disagreement is a tie).
          </DialogDescription>
        </DialogHeader>
        <div className="grid gap-4">
          <SelectField
            label="What to judge"
            value={mode}
            onChange={(v) => setMode(v as "rubric" | "pairwise")}
            options={[
              { value: "rubric", label: "Score each output against the rubric" },
              { value: "pairwise", label: "Compare with another run", disabled: !props.others.length },
            ]}
          />
          {mode === "pairwise" && (
            <SelectField label="Against" value={against} onChange={setAgainst} none="Pick a run…" options={props.others.map((r) => ({ value: r.id, label: r.name }))} />
          )}
          <Field label="Judge model" hint="A model this service serves; one on another server is a model server entry (Settings)">
            <Input value={model} onChange={(e) => setModel(e.target.value)} list={MODEL_IDS_LIST} placeholder="org/model" className="font-mono text-sm" />
          </Field>
          <Field label="Rubric">
            <Textarea value={rubric} onChange={(e) => setRubric(e.target.value)} rows={3} />
          </Field>
        </div>
        <DialogFooter>
          <SubmitButton type="button" onClick={start.run} busy={start.busy} disabled={!ready}>
            Start judging
          </SubmitButton>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
