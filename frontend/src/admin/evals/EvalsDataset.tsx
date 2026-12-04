// A dataset in the Evals section: its header, with the training dialog, the
// export and the delete, and its tabs: the examples (EvalsExamples.tsx), the
// labeling (EvalsLabel.tsx) and the runs with their schedules (EvalsRuns.tsx).
// The runs' page and the newest runs are read here, since every tab polls them.

import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Download } from "lucide-react";
import { toast } from "sonner";
import { Card, CardAction, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { downloadResponse } from "../../shared/browser";
import { errorText, poll, useReloadOn } from "../../shared/query";
import { POLL_ACTIVE_MS } from "../../shared/tasks";
import { Pager, useCursorPages } from "../layout";
import { ConfirmButton, SubmitButton } from "../../shared/components";
import { fmtInt } from "../../shared/format";
import type { Dataset, Run } from "./evals";
import { DATASET, evalsHref, splitText } from "./evals";
import type { CatalogInfo } from "../catalog";
import { LabelTab } from "./EvalsLabel";
import { TrainDialog } from "./EvalsTrain";
import { ExamplesTab } from "./EvalsExamples";
import { RunsTab } from "./EvalsRuns";
import { DATASETS } from "../../shared/keys";

// Examples a page of the examples tab shows.
const EXAMPLES_PAGE = 100;
// Runs a page of the runs tab shows.
const RUNS_PAGE = 50;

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
