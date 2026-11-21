// What analysts added to a case after its captures were taken (with the browser extension): each capture's tags
// and notes, and the case's to-dos. Never part of a signed record; shown here, edited in the extension. And the
// case's export, which carries them beside the records.

import { CircleCheck, Circle, Download } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { downloadResponse } from "../../shared/browser";
import { SubmitButton } from "../../shared/components";
import { fmtIso, plural } from "../../shared/format";
import { errorText } from "../../shared/query";
import type { Annotation } from "../../shared/types";
import { LoadedCard } from "../layout";
import { workspaceQuery } from "./evidence";

/** The tags and notes of the case's captures, by capture ID; empty while they load. */
export function useAnnotations(workspace: string, caseId: string): Map<string, Annotation> {
  const client = useApi();
  const query = client.useQuery(
    "get",
    "/evidence/cases/{case_id}/annotations",
    { params: { path: { case_id: caseId }, query: workspaceQuery(workspace) } },
    { select: (d) => new Map(d.annotations.map((a) => [a.captureId, a])) },
  );
  return query.data ?? new Map();
}

export function Tags({ tags }: { tags: string[] }) {
  return (
    <span className="flex flex-wrap gap-1">
      {tags.map((t) => (
        <Badge key={t} variant="secondary" className="font-normal">
          {t}
        </Badge>
      ))}
    </span>
  );
}

/** A capture's tags and notes, each note with when it was written. */
export function CaptureNotes({ annotation }: { annotation: Annotation | undefined }) {
  if (!annotation?.tags.length && !annotation?.notes.length) {
    return <p className="text-sm text-muted-foreground">No tags or notes. Add them with the browser extension.</p>;
  }
  return (
    <div className="grid gap-2">
      {annotation.tags.length > 0 && <Tags tags={annotation.tags} />}
      {annotation.notes.map((n) => (
        <figure key={n.id} className="grid gap-0.5 rounded-md border px-3 py-2 text-sm">
          <blockquote className="whitespace-pre-wrap [overflow-wrap:anywhere]">{n.text}</blockquote>
          <figcaption className="text-xs text-muted-foreground tabular-nums">{fmtIso(n.updatedAt ?? n.createdAt)}</figcaption>
        </figure>
      ))}
    </div>
  );
}

/** The case's to-do list, in its order, the done ones checked. */
export function TodosCard({ workspace, caseId }: { workspace: string; caseId: string }) {
  const client = useApi();
  const query = client.useQuery("get", "/evidence/cases/{case_id}/todos", { params: { path: { case_id: caseId }, query: workspaceQuery(workspace) } });
  const todos = query.data?.todos ?? null;
  return (
    <LoadedCard
      title="To-dos"
      description={(list) => (list.length ? `${list.filter((t) => t.done).length} of ${plural(list.length, "to-do")} done` : "Kept with the browser extension")}
      data={todos}
      error={errorText(query.error)}
      onRefresh={() => void query.refetch()}
      skeleton="h-16"
      isEmpty={(list) => !list.length}
      empty="No to-dos for this case."
    >
      {(list) => (
        <ul className="grid gap-1.5 text-sm">
          {list.map((t) => (
            <li key={t.id} className="flex items-start gap-2">
              {t.done ? <CircleCheck className="mt-0.5 size-4 shrink-0 text-good-text" aria-label="Done" /> : <Circle className="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-label="Open" />}
              <span className={t.done ? "text-muted-foreground line-through" : undefined}>{t.text}</span>
            </li>
          ))}
        </ul>
      )}
    </LoadedCard>
  );
}

/** Downloads the case as a ZIP to check without this service (GET /evidence/cases/{id}/export). */
export function ExportButton({ workspace, caseId }: { workspace: string; caseId: string }) {
  const client = useApi();
  const download = useAction(
    async () =>
      downloadResponse(
        await client.raw("get", "/evidence/cases/{case_id}/export", { params: { path: { case_id: caseId }, query: workspaceQuery(workspace) } }),
        `evidence-${workspace}-${caseId}.zip`,
      ),
    { failed: "Could not export the case" },
  );
  return (
    <SubmitButton type="button" variant="outline" size="sm" busy={download.busy} icon={<Download aria-hidden="true" />} onClick={download.run} title="The records, signatures, time stamps and files, with notes, to-dos and how to check them">
      Export
    </SubmitButton>
  );
}
