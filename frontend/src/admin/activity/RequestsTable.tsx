// The Activity & logs section's requests of the range, as a table; a
// request's outcome's label and colour (STATUS_STYLE) is also the trace
// dialog's.
import type { KeyboardEvent } from "react";
import { ThumbsDown, ThumbsUp } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { StatusLabel } from "../../shared/components";
import { fmtMs, fmtTime, statusOf } from "../../shared/format";
import { DataGrid, type GridColumn } from "../../shared/grid";
import type { Status } from "../../shared/types";
import type { RequestRow } from "./activity";
import { GOOD_FEEDBACK, type RequestItem } from "./activity";

/** A request's outcome: its label and colour, here and in the trace dialog. */
export const STATUS_STYLE: Record<RequestRow["status"], Status> = {
  ok: { label: "OK", color: "var(--good)" },
  client_error: { label: "Client error", color: "var(--serious)" },
  error: { label: "Server error", color: "var(--critical)" },
};

/** The feedback a request's first input got: thumbs up or down by its score, and whether it was corrected. */
export function FeedbackMark({ score, corrected }: { score: number | null; corrected: boolean }) {
  if (score == null && !corrected) return null;
  const Thumb = score != null && score >= GOOD_FEEDBACK ? ThumbsUp : ThumbsDown;
  return (
    <div className="mt-0.5 flex items-center gap-1 text-xs text-muted-foreground" title="The client's feedback on its answer">
      {score != null && <Thumb className="size-3" aria-label={`feedback ${score}`} />}
      {corrected && <span>corrected</span>}
    </div>
  );
}

/**
 * The requests of Activity & logs, each with the first words of its input and output while they are kept. A row
 * opens them (onOpen with its trace id).
 */
export function RecentRequests({ requests, filtered, onOpen }: { requests: RequestItem[]; filtered: boolean; onOpen(traceId: string): void }) {
  const columns: GridColumn<RequestItem>[] = [
    { key: "time", label: "Time", className: "text-muted-foreground tabular-nums", title: (r) => new Date(r.ts * 1000).toLocaleString(), render: (r) => fmtTime(r.ts) },
    {
      key: "model",
      label: "Model",
      className: "whitespace-normal",
      render: (r) => (
        <>
          <span className="font-mono text-[13px] [overflow-wrap:anywhere]">{r.model_id}</span>
          <div className="text-xs text-muted-foreground">
            {r.task}
            {r.inputs != null && r.inputs > 1 && ` · ${r.inputs} inputs`}
            {r.key_id && (
              <span className="ml-1.5 font-mono" title="The client key that sent it (API keys)">
                key {r.key_id}
              </span>
            )}
            {r.tags.map((tag) => (
              <Badge key={tag} variant="secondary" className="ml-1.5 px-1.5 py-0 text-[11px]">
                {tag}
              </Badge>
            ))}
          </div>
        </>
      ),
    },
    {
      key: "status",
      label: "Status",
      className: "whitespace-normal",
      render: (r) => (
        <>
          <StatusLabel status={statusOf(STATUS_STYLE, r.status)} className="whitespace-nowrap" />
          {r.error && <div className="mt-0.5 max-w-64 text-xs text-muted-foreground [overflow-wrap:anywhere]">{r.error}</div>}
          <FeedbackMark score={r.feedback_score} corrected={r.corrected} />
        </>
      ),
    },
    {
      key: "duration",
      label: "Duration",
      align: "right",
      render: (r) => (
        <>
          {fmtMs(r.duration_ms)}
          {r.cold && <div className="text-xs text-muted-foreground">cold start</div>}
        </>
      ),
    },
  ];
  columns.push({
    key: "request",
    label: "Request",
    className: "max-w-md whitespace-normal",
    render: (r) => <span className="line-clamp-2 text-sm [overflow-wrap:anywhere]">{r.preview == null ? <span className="text-muted-foreground">not kept</span> : r.preview || <span className="text-muted-foreground">(no text)</span>}</span>,
  });
  // A row opens its trace by click or Enter; one without a trace says why not.
  const rowProps = (r: RequestItem) => {
    const open = r.trace_id ? () => onOpen(r.trace_id!) : undefined;
    return {
      className: open && "cursor-pointer",
      tabIndex: open ? 0 : undefined,
      onClick: open,
      onKeyDown: open && ((e: KeyboardEvent) => e.key === "Enter" && open()),
      title: open ? "Input and output" : "Its input and output were not kept (traces off, gone, or an eval run's or workflow's request)",
    };
  };
  return <DataGrid columns={columns} rows={requests} rowKey={(r) => r.key} rowProps={rowProps} empty={filtered ? "No requests match" : "No requests yet"} />;
}
