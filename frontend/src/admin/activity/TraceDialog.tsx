// A request's input and output (its trace), opened from the requests table
// of Activity & logs at #/activity/<id>: its feedback, which the admin can
// give too, and from which it becomes an example of a dataset.

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { BookmarkPlus, MessageSquareText } from "lucide-react";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useAction } from "../../shared/action";
import { useApi, ApiError } from "../../shared/api";
import { errorText } from "../../shared/query";
import { Field, Pane, Segmented, SelectField, StatusLabel, SubmitButton } from "../../shared/components";
import { fmtMs, plural, statusOf } from "../../shared/format";
import type { Trace, TraceCapture } from "./activity";
import { evalsHref } from "../evals/evals";
import { GOOD_FEEDBACK } from "./activity";
import { STATUS_STYLE } from "./RequestsTable";
import { DATASETS } from "../../shared/keys";

/** What a missing trace means, given how tracing is set up. */
function missingText(capture: TraceCapture | null): string {
  if (capture && !capture.enabled) return "This request's input and output were not kept: traces are off (TRACE_RETENTION_DAYS or MONITORING_RETENTION_DAYS is 0).";
  if (capture) {
    return `This request's input and output are gone: traces are kept ${plural(capture.retention_days, "day")}, or it was recorded before tracing was on.`;
  }
  return "This request's input and output were not kept.";
}

export function TraceDialog({ id, capture, onClose }: { id: string | null; capture: TraceCapture | null; onClose(): void }) {
  const client = useApi();
  const [target, setTarget] = useState("");
  const [newName, setNewName] = useState("");

  // The trace, or { trace: null } when it was not kept (404); nothing while no request is open.
  const loaded = useQuery({
    queryKey: ["admin", "trace", id],
    queryFn: async ({ signal }) => {
      try {
        return { trace: await client.get("/admin/traces/{trace_id}", { params: { path: { trace_id: id! } }, signal }) };
      } catch (e) {
        if (e instanceof ApiError && e.status === 404) return { trace: null };
        throw e;
      }
    },
    enabled: Boolean(id),
    // While a request's trace loads, what was loaded (or failed) for the one before is not shown.
    placeholderData: undefined,
  });
  const shown = loaded.isFetching ? null : loaded.data;
  const trace = shown?.trace ?? null;
  const missing = shown?.trace === null;
  const error = loaded.isFetching ? "" : errorText(loaded.error);
  const datasets = client.useQuery("get", "/admin/datasets", undefined, { select: (d) => d.datasets, enabled: Boolean(id) }).data ?? [];

  const save = useAction(
    async () => {
      if (!trace) return;
      let datasetId = target;
      if (target === "new") {
        const created = await client.post("/admin/datasets", { body: { name: newName.trim() } });
        datasetId = created.id;
      }
      await client.post("/admin/datasets/{dataset_id}/examples", { params: { path: { dataset_id: datasetId } }, body: { trace_ids: [trace.id] } });
      const name = target === "new" ? newName.trim() : datasets.find((d) => d.id === datasetId)?.name;
      toast.success(`Saved to ${name}`, {
        action: { label: "Open dataset", onClick: () => (location.hash = evalsHref(datasetId)) },
      });
      setTarget("");
      setNewName("");
    },
    // The dataset has one more example, or is new: the lists of datasets (here and in Evals) load again.
    { failed: "Could not save the example", invalidates: [DATASETS] },
  );

  const canSave = Boolean(trace) && (target === "new" ? newName.trim().length > 0 : Boolean(target));

  return (
    <Dialog open={Boolean(id)} onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="max-h-[90svh] overflow-y-auto sm:max-w-4xl">
        <DialogHeader>
          <DialogTitle className="font-mono text-base [overflow-wrap:anywhere]">{trace?.model_id ?? "Request"}</DialogTitle>
          <DialogDescription asChild>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
              {trace ? (
                <>
                  <span>{trace.task}</span>
                  <StatusLabel status={statusOf(STATUS_STYLE, trace.status)} className="gap-1.5" />
                  <span className="tabular-nums">{fmtMs(trace.duration_ms)}</span>
                  {trace.cold && <span>cold start</span>}
                  {trace.backend && <span className="font-mono text-xs">via {trace.backend}</span>}
                  <span className="tabular-nums">{new Date(trace.ts * 1000).toLocaleString()}</span>
                  {trace.session && <span>session {trace.session}</span>}
                  {trace.tags.map((t) => (
                    <Badge key={t} variant="secondary">
                      {t}
                    </Badge>
                  ))}
                </>
              ) : (
                <span>{missing ? "No input or output kept" : error ? "Could not load" : "Loading…"}</span>
              )}
            </div>
          </DialogDescription>
        </DialogHeader>
        {error && <p className="text-sm text-critical-text">{error}</p>}
        {missing && <p className="rounded-md border border-dashed px-3 py-6 text-center text-sm text-muted-foreground">{missingText(capture)}</p>}
        {trace && (
          <>
            {trace.error && <p className="rounded-md bg-critical/10 px-3 py-2 font-mono text-xs text-critical-text [overflow-wrap:anywhere]">{trace.error}</p>}
            <div className="grid gap-4 lg:grid-cols-2">
              <Pane title="Input" value={trace.input} />
              <Pane title="Output" value={trace.output} empty="No output: the request failed" />
            </div>
            <FeedbackForm key={`${trace.id}|${trace.feedback?.ts ?? ""}`} trace={trace} />
            <div className="flex flex-wrap items-end gap-2 border-t pt-4">
              <SelectField
                label="Save as an example of"
                className="w-56"
                value={target}
                onChange={setTarget}
                none="Pick a dataset…"
                options={[
                  ...datasets.map((d) => ({
                    value: d.id,
                    label: (
                      <>
                        {d.name} <span className="text-muted-foreground">· {d.examples}</span>
                      </>
                    ),
                  })),
                  { value: "new", label: "New dataset…" },
                ]}
              />
              {target === "new" && (
                <Field label="Name" className="w-48">
                  <Input value={newName} onChange={(e) => setNewName(e.target.value)} placeholder="e.g. support-questions" />
                </Field>
              )}
              <SubmitButton type="button" onClick={save.run} busy={save.busy} icon={<BookmarkPlus aria-hidden="true" />} disabled={!canSave}>
                Save example
              </SubmitButton>
              <span className="text-xs text-muted-foreground">
                The input is copied; its output becomes the example's baseline. Its feedback labels it: a correction, or the output when it was good.
              </span>
            </div>
          </>
        )}
      </DialogContent>
    </Dialog>
  );
}


type Verdict = "" | "good" | "bad";

/**
 * The feedback on a trace, as its client gave it (POST /traces/{id}/feedback, by the X-Trace-Id of its reply), and the
 * admin's own: good or bad, the output it should have had (as text), and why. Saving replaces what was there.
 */
function FeedbackForm({ trace }: { trace: Trace }) {
  const client = useApi();
  const given = trace.feedback ?? null;
  const was = {
    verdict: (given?.score == null ? "" : given.score >= GOOD_FEEDBACK ? "good" : "bad") as Verdict,
    correction: typeof given?.correction === "string" ? given.correction : "",
    comment: given?.comment ?? "",
  };
  const [verdict, setVerdict] = useState<Verdict>(was.verdict);
  const [correction, setCorrection] = useState(was.correction);
  const [comment, setComment] = useState(was.comment);
  const keptCorrection = given?.correction != null && typeof given.correction !== "string";

  const save = useAction(
    async () => {
      await client.post("/traces/{trace_id}/feedback", {
        params: { path: { trace_id: trace.id } },
        body: {
          // A score the client gave (0.7) is kept as it was while the verdict it reads as is not changed.
          score: verdict === was.verdict && given?.score != null ? given.score : verdict === "" ? null : verdict === "good" ? 1 : 0,
          // A correction that is not text (a result object) is kept as it was, unless text replaces it.
          correction: correction.trim() || (keptCorrection ? given!.correction : null),
          comment: comment.trim() || null,
        },
      });
      toast.success("Feedback saved");
    },
    { failed: "Could not save the feedback", invalidates: [["admin", "trace", trace.id], ["admin", "activity"]] },
  );
  const changed = verdict !== was.verdict || correction !== was.correction || comment !== was.comment;
  const anything = verdict !== "" || correction.trim() !== "" || comment.trim() !== "" || keptCorrection;

  return (
    <div className="space-y-2 border-t pt-4">
      <h3 className="text-xs font-medium text-muted-foreground">
        Feedback
        {given && (
          <span className="ml-1.5 font-normal">
            · {given.key_id ? `from key ${given.key_id}` : "from the admin"}, {new Date(given.ts * 1000).toLocaleString()}
            {given.score != null && ` · score ${given.score}`} · saving replaces it with yours
          </span>
        )}
      </h3>
      {keptCorrection && <Pane title="Correction" value={given!.correction} />}
      <div className="flex flex-wrap items-end gap-2">
        <Segmented<Verdict>
          label="The answer was"
          size="sm"
          options={[
            ["good", "Good"],
            ["bad", "Bad"],
            ["", "Not said"],
          ]}
          value={verdict}
          onChange={setVerdict}
        />
        <Field label="It should have been" className="w-64">
          <Input value={correction} onChange={(e) => setCorrection(e.target.value)} placeholder={keptCorrection ? "(kept as shown)" : "the right label or text"} />
        </Field>
        <Field label="Comment" className="w-64">
          <Input value={comment} maxLength={2000} onChange={(e) => setComment(e.target.value)} />
        </Field>
        <SubmitButton type="button" onClick={save.run} busy={save.busy} icon={<MessageSquareText aria-hidden="true" />} disabled={!changed || !anything}>
          Save feedback
        </SubmitButton>
      </div>
    </div>
  );
}
