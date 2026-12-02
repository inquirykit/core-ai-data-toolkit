// A saved workflow's runs, newest first: status, rows and pages, error and
// times, and a Cancel for one queued or running. Clicking one shows its counts
// on the canvas and, under the list, what it ran (the spec as it was saved when
// it started, and the weights its models answered with); clicking it again
// hides them.

import { X } from "lucide-react";
import { cn } from "@/lib/utils";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { CodeBlock, Disclosure, Facts, StatusLabel, SubmitButton, type Fact } from "../../shared/components";
import { fmtAgo, fmtClock, fmtInt } from "../../shared/format";
import { DataGrid } from "../../shared/grid";
import { errorText } from "../../shared/query";
import type { WorkflowRun, WorkflowSpec } from "../../shared/types";
import { LoadedCard } from "../layout";
import { isActive, taskStatus } from "../../shared/tasks";
import { modelsRan, sameAsSaved, WORKFLOW_RUNS } from "./workflows";

export function WorkflowRuns(props: {
  runs: WorkflowRun[] | null;
  error: unknown;
  onRefresh(): void;
  /** The workflow as it is saved now */
  saved: WorkflowSpec;
  /** The run whose counts the canvas shows */
  chosen: string | null;
  onChoose(id: string | null): void;
}) {
  const client = useApi();
  const { runs, chosen, onChoose } = props;
  const chosenRun = runs?.find((r) => r.id === chosen) ?? null;
  const cancel = useAction(
    async (run: WorkflowRun) => {
      await client.post("/workflows/runs/{run_id}/cancel", { params: { path: { run_id: run.id } } });
    },
    { failed: "Not cancelled", invalidates: [WORKFLOW_RUNS] },
  );
  return (
    <LoadedCard
      title="Runs"
      description="Newest first. Click one to see its rows along each edge on the canvas."
      data={runs}
      error={errorText(props.error)}
      onRefresh={props.onRefresh}
      after={chosenRun && <RunProvenance key={chosenRun.id} run={chosenRun} saved={props.saved} />}
    >
      {(rows) => (
        <DataGrid<WorkflowRun>
          aria-label="Runs"
          rows={rows}
          rowKey={(r) => r.id}
          empty="No runs yet: Run starts one."
          onRow={(r) => onChoose(r.id === chosen ? null : r.id)}
          rowProps={(r) => ({ className: cn(r.id === chosen && "bg-muted"), "aria-selected": r.id === chosen })}
          columns={[
            {
              key: "status",
              label: "Status",
              render: (r) => (
                <>
                  <StatusLabel status={taskStatus(r.status)} live={r.status === "running"} />
                  <div className="font-mono text-xs text-muted-foreground">{r.schedule_id ? "on its trigger" : "by hand"}</div>
                </>
              ),
            },
            { key: "rows", label: "Rows", align: "right", render: (r) => fmtInt(r.rows) },
            { key: "pages", label: "Pages", align: "right", render: (r) => fmtInt(r.pages) },
            {
              key: "error",
              label: "Error",
              className: "max-w-sm whitespace-normal text-xs text-critical-text",
              render: (r) => r.error ?? "",
            },
            { key: "created", label: "Queued", title: (r) => fmtClock(r.created, true), render: (r) => fmtAgo(r.created) },
            { key: "finished", label: "Finished", title: (r) => (r.finished ? fmtClock(r.finished, true) : undefined), render: (r) => fmtAgo(r.finished) },
            {
              key: "cancel",
              render: (r) =>
                isActive(r) && (
                  <SubmitButton
                    type="button"
                    variant="outline"
                    size="sm"
                    busy={cancel.running?.[0].id === r.id}
                    icon={<X aria-hidden="true" />}
                    onClick={(e) => {
                      e.stopPropagation();
                      void cancel.run(r);
                    }}
                  >
                    Cancel
                  </SubmitButton>
                ),
            },
          ]}
        />
      )}
    </LoadedCard>
  );
}

/**
 * What a run ran: the spec as the workflow was saved when it started (GET /workflows/runs/{run_id}), and each Task
 * node's model with the Hub commits of the weights that answered (from the polled list, so they grow as it goes).
 */
function RunProvenance({ run, saved }: { run: WorkflowRun; saved: WorkflowSpec }) {
  const client = useApi();
  const detail = client.useQuery("get", "/workflows/runs/{run_id}", { params: { path: { run_id: run.id } } }, { enabled: run.started != null });
  const ran = detail.data?.spec ?? null;
  const facts: Fact[] = [["Stamp", <code className="font-mono" title="On the rows its Table write nodes wrote, unless they stamp none">_run = {run.id}</code>]];
  if (run.started == null) facts.push(["Spec", "Taken when it starts"]);
  else if (!ran) facts.push(["Spec", detail.error ? errorText(detail.error) : "Loading…"]);
  else {
    facts.push(["Spec", sameAsSaved(ran, saved) ? "As the workflow is saved now" : "An earlier version of the workflow"]);
    for (const m of modelsRan(ran, run)) {
      const weights = m.revisions.length ? m.revisions.map((r) => r.slice(0, 12)).join(", ") : "no Hub commit yet";
      facts.push([m.id, <span className="font-mono">{`${m.model} · ${weights}`}</span>]);
    }
  }
  return (
    <div className="grid gap-2 border-t pt-3">
      <Facts size="xs" rows={facts} />
      {ran && !sameAsSaved(ran, saved) && (
        <Disclosure size="xs" label="The spec it ran">
          <CodeBlock>{JSON.stringify(ran, null, 2)}</CodeBlock>
        </Disclosure>
      )}
    </div>
  );
}
