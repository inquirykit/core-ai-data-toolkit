// /admin#/backups, a tab of Settings: the backups of the database and the data
// folder (GET /admin/backups), taken now or on a schedule, downloaded or
// deleted, and how to restore one (with the service stopped). Logic in
// backups.ts.
import { useState, type FormEvent } from "react";
import { DatabaseBackup, Download } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Progress } from "@/components/ui/progress";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { downloadResponse } from "../../shared/browser";
import { CodeBlock, ConfirmButton, Field, Notice, Segmented, SelectInput, StatusBadge, SubmitButton } from "../../shared/components";
import { fmtAgo, fmtBytes, fmtClock, plural } from "../../shared/format";
import { DataGrid, type GridColumn } from "../../shared/grid";
import { errorText, poll } from "../../shared/query";
import { describeCadence, INTERVAL_UNITS, isActive, POLL_ACTIVE_MS, POLL_IDLE_MS, progressValue, type IntervalUnit } from "../../shared/tasks";
import type { Schemas } from "../../shared/api";
import type { Schedule, Task } from "../../shared/types";
import { LoadedCard } from "../layout";
import { BACKUPS, cadenceForm, scheduleBody, type CadenceForm, type CadenceKind } from "./backups";

type Backup = Schemas["Backup"];
type Listing = Schemas["Backups"];

export function BackupsSection() {
  const client = useApi();
  // Polled fast while a backup is queued or running.
  const query = client.useQuery("get", "/admin/backups", undefined, poll((d?: Listing) => (d?.task && isActive(d.task) ? POLL_ACTIVE_MS : POLL_IDLE_MS)));
  const data = query.data ?? null;
  return (
    <section className="grid min-w-0 gap-5">
      <BackupsCard data={data} error={errorText(query.error)} onRefresh={query.refetch} />
      {data && <ScheduleCard key={data.schedule?.id ?? "none"} schedule={data.schedule} />}
      <RestoreCard folder={data?.folder ?? "DATA_DIR/backups"} />
    </section>
  );
}

function BackupsCard(props: { data: Listing | null; error: string; onRefresh(): void }) {
  const client = useApi();
  const start = useAction(() => client.post("/admin/backups"), { failed: "Could not start a backup", invalidates: [BACKUPS] });
  const remove = useAction((b: Backup) => client.delete("/admin/backups/{name}", { params: { path: { name: b.name } } }), {
    failed: (b) => `Could not delete ${b.name}`,
    invalidates: [BACKUPS],
  });
  const download = useAction(
    async (b: Backup) => downloadResponse(await client.raw("get", "/admin/backups/{name}", { params: { path: { name: b.name } } }), b.name),
    { failed: (b) => `Could not download ${b.name}` },
  );
  const task = props.data?.task ?? null;
  const columns: GridColumn<Backup>[] = [
    { key: "created", label: "Made", className: "whitespace-nowrap tabular-nums", title: (b) => fmtClock(b.created, true), render: (b) => fmtAgo(b.created) },
    { key: "name", label: "Archive", className: "font-mono text-[13px]", render: (b) => b.name },
    { key: "size", label: "Size", align: "right", render: (b) => fmtBytes(b.size) },
    {
      key: "actions",
      className: "w-px whitespace-nowrap text-right",
      render: (b) => (
        <span className="inline-flex gap-2">
          <Button type="button" variant="outline" size="sm" onClick={() => void download.run(b)} disabled={download.busy}>
            <Download aria-hidden="true" />
            Download
          </Button>
          <ConfirmButton iconOnly title={`Delete ${b.name}?`} body="The archive is deleted from the backups' folder." onConfirm={() => void remove.run(b)} />
        </span>
      ),
    },
  ];
  return (
    <LoadedCard<Listing>
      title="Backups"
      description={(d) => (
        <>
          {plural(d.backups.length, "backup")} in <span className="[overflow-wrap:anywhere]">{d.folder}</span> · {d.keep ? `the newest ${d.keep} kept` : "every one kept"}
        </>
      )}
      data={props.data}
      error={props.error}
      onRefresh={props.onRefresh}
      actions={
        <SubmitButton type="button" busy={start.busy || Boolean(task && isActive(task))} icon={<DatabaseBackup aria-hidden="true" />} onClick={() => void start.run()}>
          Back up now
        </SubmitButton>
      }
      top={task && <LastTask task={task} />}
    >
      {(d) => <DataGrid columns={columns} rows={d.backups} rowKey={(b) => b.name} empty="No backups yet: take one now, or schedule them below" />}
    </LoadedCard>
  );
}

interface BackupResult {
  name?: string;
  files?: number;
  seconds?: number;
  skipped?: unknown[];
}

/** What a backup made: its archive, and how many files in how long (not for one that found its archive made). */
function madeOf(r: BackupResult): string {
  let said = [r.files != null ? plural(r.files, "file") : "", r.seconds != null ? `in ${r.seconds} s` : ""].filter(Boolean).join(" ");
  if (r.skipped?.length) said += `, ${r.skipped.length} gone before they were read`;
  return said ? `${r.name}: ${said}` : (r.name ?? "");
}

/** The newest backup task: its progress while it runs, else how it ended. */
function LastTask({ task }: { task: Task }) {
  const value = progressValue(task);
  const result = task.result as BackupResult | null;
  return (
    <div className="grid gap-2 text-sm">
      <span className="flex flex-wrap items-center gap-2">
        <StatusBadge status={task.status} />
        <span className="text-muted-foreground">
          {isActive(task)
            ? (task.message ?? "Waiting for its turn")
            : task.status === "succeeded" && result
              ? madeOf(result)
              : `${fmtAgo(task.finished ?? task.created)}`}
        </span>
      </span>
      {isActive(task) &&
        (value === null ? (
          <div className="h-1.5 animate-pulse rounded-full bg-primary/40" role="progressbar" aria-label="Running" />
        ) : (
          <Progress value={value * 100} className="h-1.5" aria-label={`${Math.round(value * 100)}% done`} />
        ))}
      {task.error && <p className="text-sm text-critical-text [overflow-wrap:anywhere]">{task.error}</p>}
    </div>
  );
}

const KINDS: [CadenceKind, string][] = [
  ["none", "By hand"],
  ["cron", "Cron"],
  ["interval", "Every"],
];

function ScheduleCard({ schedule }: { schedule: Schedule | null }) {
  const client = useApi();
  const [form, setForm] = useState<CadenceForm>(() => cadenceForm(schedule));
  const set = (patch: Partial<CadenceForm>) => setForm((f) => ({ ...f, ...patch }));
  const save = useAction(
    async (body: { cron?: string; interval_s?: number }) => client.put("/admin/backups/schedule", { body }),
    { notice: true, success: (r) => (r.schedule ? `Saved: ${describeCadence(r.schedule)}` : "Backups are taken by hand only"), invalidates: [BACKUPS] },
  );
  const body = scheduleBody(form);
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (typeof body !== "string") void save.run(body);
  };
  return (
    <Card className="gap-4">
      <CardHeader>
        <CardTitle>Schedule</CardTitle>
        <CardDescription>
          {schedule ? `${describeCadence(schedule)}${schedule.next_run ? ` · next ${fmtClock(schedule.next_run, true)}` : ""}` : "Backups are taken by hand only"}
        </CardDescription>
      </CardHeader>
      <CardContent>
        <form className="flex flex-wrap items-end gap-3" onSubmit={submit}>
          <Field label="Take backups">
            <Segmented<CadenceKind> label="Take backups" size="sm" options={KINDS} value={form.kind} onChange={(kind) => set({ kind })} />
          </Field>
          {form.kind === "cron" && (
            <Field label="Cron" hint="minute hour day-of-month month day-of-week, server time">
              <Input className="h-8 w-48 font-mono" placeholder="0 3 * * *" value={form.cron} onChange={(e) => set({ cron: e.target.value })} />
            </Field>
          )}
          {form.kind === "interval" && (
            <Field label="Every">
              <span className="flex items-center gap-2">
                <Input type="number" min={1} className="h-8 w-20" aria-label="How many" value={form.amount} onChange={(e) => set({ amount: e.target.value })} />
                <SelectInput
                  size="sm"
                  aria-label="Unit"
                  value={form.unit}
                  onChange={(unit) => set({ unit: unit as IntervalUnit })}
                  options={INTERVAL_UNITS.map(([value, label]) => ({ value, label }))}
                />
              </span>
            </Field>
          )}
          <SubmitButton busy={save.busy} disabled={typeof body === "string"} title={typeof body === "string" ? body : undefined}>
            Save
          </SubmitButton>
          <Notice notice={save.notice} />
        </form>
      </CardContent>
    </Card>
  );
}

function RestoreCard({ folder }: { folder: string }) {
  return (
    <Card className="gap-4">
      <CardHeader>
        <CardTitle>Restoring one</CardTitle>
        <CardDescription>
          With the service stopped. The archive is checked first; what the data folder held is moved into before-restore-&lt;time&gt; inside it, never deleted. The .env file, model_servers.toml and the master key of
          the saved API keys are not in a backup.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <CodeBlock wrap className="text-xs">{`make restore FILE=${folder}/backup-YYYYMMDD-HHMMSS.tar\n# in the container, stopped (make down):\ndocker compose run --rm core-ai-data-toolkit python main.py restore backup-YYYYMMDD-HHMMSS.tar`}</CodeBlock>
      </CardContent>
    </Card>
  );
}
