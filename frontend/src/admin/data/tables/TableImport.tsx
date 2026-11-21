// A table's imports: a file of rows (CSV, TSV, JSON Lines, a JSON array) sent to POST .../_import, and the newest
// imports of the table as the queue has them (GET /queue?kind=import&ref=), polled while one runs. The rows are
// loaded again when one ends.
import { useEffect, useRef, type ChangeEvent } from "react";
import { FileUp } from "lucide-react";
import { Progress } from "@/components/ui/progress";
import { useAction } from "../../../shared/action";
import { useApi } from "../../../shared/api";
import { Disclosure, StatusDot, SubmitButton } from "../../../shared/components";
import { fmtAgo, fmtBytes } from "../../../shared/format";
import { poll } from "../../../shared/query";
import { isActive, pollInterval, progressValue, taskStatus } from "../../../shared/tasks";
import type { Task } from "../../../shared/types";
import { importFormat, importResult, importSummary } from "./imports";

// The newest imports of the table shown.
const SHOWN = 3;
const QUEUE: ["get", "/queue"] = ["get", "/queue"];

/** The Import button: a file picked is sent whole, its format by its name. */
export function ImportButton(props: { workspace: string; table: string }) {
  const client = useApi();
  const picker = useRef<HTMLInputElement>(null);
  const send = useAction(
    async (file: File) => {
      const format = importFormat(file.name);
      if (!format) throw new Error(`${file.name}: import a .csv, .tsv, .jsonl or .json file`);
      await client.post("/db/{workspace}/{table}/_import", {
        params: { path: { workspace: props.workspace, table: props.table }, query: { _format: format } },
        // The schema says a binary string; the File goes as it is, its bytes streamed by the browser.
        body: file as unknown as string,
        bodySerializer: (body: unknown) => body as BodyInit,
        headers: { "Content-Type": file.type || "application/octet-stream" },
      });
    },
    { success: (_, file) => `Importing ${file.name}…`, failed: (file) => `Could not import ${file.name}`, invalidates: [QUEUE] },
  );
  const pick = (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (file) void send.run(file);
  };
  return (
    <>
      <input ref={picker} type="file" accept=".csv,.tsv,.tab,.jsonl,.ndjson,.json" className="hidden" aria-label="File of rows to import" onChange={pick} />
      <SubmitButton
        type="button"
        variant="outline"
        size="sm"
        busy={send.busy}
        icon={<FileUp aria-hidden="true" />}
        title="Rows from a CSV (its first line names the columns), TSV, JSON Lines or JSON array file"
        onClick={() => picker.current?.click()}
      >
        Import
      </SubmitButton>
    </>
  );
}

/** The newest imports of the table, if it has any; ``onEnded`` when one that was running ends. */
export function TableImports(props: { workspace: string; table: string; onEnded(): void }) {
  const client = useApi();
  const imports = client.useQuery(
    "get",
    "/queue",
    { params: { query: { kind: "import", ref: `${props.workspace}/${props.table}`, limit: SHOWN } } },
    { select: (d) => d.tasks, ...poll<{ tasks: Task[] }>((d) => pollInterval(d?.tasks ?? null)) },
  );
  const running = (imports.data ?? []).filter(isActive).length;
  const was = useRef(running);
  const { onEnded } = props;
  useEffect(() => {
    if (running < was.current) onEnded();
    was.current = running;
  }, [running, onEnded]);
  if (!imports.data?.length) return null;
  return (
    <ul className="grid gap-1.5 text-sm" aria-label="Imports">
      {imports.data.map((task) => (
        <ImportLine key={task.id} task={task} />
      ))}
    </ul>
  );
}

function ImportLine({ task }: { task: Task }) {
  const status = taskStatus(task.status);
  const live = isActive(task);
  const value = progressValue(task);
  const errors = importResult(task)?.errors ?? [];
  const bytes = (task.params as { bytes?: number }).bytes;
  return (
    <li className="grid gap-1 rounded-md border px-3 py-2">
      <div className="flex flex-wrap items-center gap-2">
        <StatusDot color={status.color} live={live} />
        <span className="font-medium">Import {status.label.toLowerCase()}</span>
        <span className="text-muted-foreground">
          {bytes != null && `${fmtBytes(bytes)} · `}
          {fmtAgo(task.created)}
        </span>
        <span className="min-w-0 [overflow-wrap:anywhere]">{importSummary(task)}</span>
      </div>
      {live && value !== null && <Progress value={value * 100} aria-label={`${Math.round(value * 100)}% read`} />}
      {errors.length > 0 && (
        <Disclosure size="xs" label={`The first ${errors.length} rows skipped`}>
          <ul className="grid gap-0.5 font-mono text-xs text-muted-foreground">
            {errors.map((e) => (
              <li key={e} className="[overflow-wrap:anywhere]">
                {e}
              </li>
            ))}
          </ul>
        </Disclosure>
      )}
    </li>
  );
}
