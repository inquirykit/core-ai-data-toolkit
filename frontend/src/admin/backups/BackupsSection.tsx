// /admin#/backups, a tab of Settings: the backups of the database and the data
// folder (GET /admin/backups), each sealed or plain, taken now or on a
// schedule, downloaded or deleted, and how to restore one (with the service
// stopped). Logic in backups.ts.
import { useState, type FormEvent } from "react";
import { DatabaseBackup, Download, Lock } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { downloadResponse } from "../../shared/browser";
import { CadenceFields, CodeBlock, ConfirmButton, Notice, StatusBadge, SubmitButton, TaskProgress } from "../../shared/components";
import { fmtAgo, fmtBytes, fmtClock, plural } from "../../shared/format";
import { DataGrid, type GridColumn } from "../../shared/grid";
import { errorText, poll } from "../../shared/query";
import { cadenceBody, cadenceForm, describeCadence, isActive, POLL_ACTIVE_MS, POLL_IDLE_MS, type CadenceForm } from "../../shared/tasks";
import type { Schemas } from "../../shared/api";
import type { Schedule, Task } from "../../shared/types";
import { LoadedCard } from "../layout";
import { BACKUPS } from "./backups";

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
      <RestoreCard folder={data?.folder ?? "DATA_DIR/backups"} sealed={Boolean(data?.recipients.length)} />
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
    {
      key: "sealed",
      label: "",
      render: (b) =>
        b.sealed ? (
          <Badge variant="secondary" title="Sealed with age: only an identity of its recipients opens it">
            <Lock aria-hidden="true" />
            Sealed
          </Badge>
        ) : (
          <Badge variant="outline" title={b.name.endsWith(".tar") ? "Plain, of the format before: this version does not restore it" : "Plain: whoever has the file can read it"}>
            {b.name.endsWith(".tar") ? "Plain, old" : "Plain"}
          </Badge>
        ),
    },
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
          <br />
          {d.recipients.length ? (
            <>
              Sealed to {plural(d.recipients.length, "recipient")}, <span className="font-mono [overflow-wrap:anywhere]">{d.recipients.join(", ")}</span>: every restore needs one of their identities.
            </>
          ) : (
            "Archives are plain."
          )}{" "}
          BACKUP_RECIPIENTS sets them, in .env or the environment only.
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
      {isActive(task) && <TaskProgress task={task} />}
      {task.error && <p className="text-sm text-critical-text [overflow-wrap:anywhere]">{task.error}</p>}
    </div>
  );
}

function ScheduleCard({ schedule }: { schedule: Schedule | null }) {
  const client = useApi();
  const [form, setForm] = useState<CadenceForm>(() => cadenceForm(schedule));
  const save = useAction(
    async (body: { cron?: string; interval_s?: number }) => client.put("/admin/backups/schedule", { body }),
    { notice: true, success: (r) => (r.schedule ? `Saved: ${describeCadence(r.schedule)}` : "Backups are taken by hand only"), invalidates: [BACKUPS] },
  );
  const body = cadenceBody(form);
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
          <CadenceFields label="Take backups" none="By hand" form={form} onChange={setForm} />
          <SubmitButton busy={save.busy} disabled={typeof body === "string"} title={typeof body === "string" ? body : undefined}>
            Save
          </SubmitButton>
          <Notice notice={save.notice} />
        </form>
      </CardContent>
    </Card>
  );
}

function RestoreCard({ folder, sealed }: { folder: string; sealed: boolean }) {
  const name = `backup-YYYYMMDD-HHMMSS.tar.zst${sealed ? ".age" : ""}`;
  const identity = sealed ? " IDENTITY=key.txt" : "";
  const commands = [
    `make restore FILE=${folder}/${name}${identity}`,
    "# in the container, stopped (make down):",
    `docker compose run --rm${sealed ? " -T" : ""} core-ai-data-toolkit python main.py restore ${name}${sealed ? " --identity - < key.txt" : ""}`,
    "# check one now and then, changing nothing (the service may run):",
    `uv run main.py restore --check ${folder}/${name}${sealed ? " --identity key.txt" : ""}`,
    "# in the container, running:",
    `docker compose exec${sealed ? " -T" : ""} core-ai-data-toolkit python main.py restore --check ${name}${sealed ? " --identity - < key.txt" : ""}`,
    "# by hand, without the service:",
    sealed ? `age -d -i key.txt ${name} | zstd -d | tar -xf - --exclude backup-keys.json` : `tar --zstd -xf ${name}`,
  ];
  return (
    <Card className="gap-4">
      <CardHeader>
        <CardTitle>Restoring one</CardTitle>
        <CardDescription>
          With the service stopped. The archive is checked first; what the data folder held is moved into before-restore-&lt;time&gt; inside it, never deleted. The .env file, model_servers.toml and the master key of
          the saved API keys are not in a backup. A sealed archive opens only with the identity (AGE-SECRET-KEY-1...) of a recipient it was sealed to, on every restore, here too: keep it off this machine. By hand,
          delete what the manifest's skipped names.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <CodeBlock wrap className="text-xs">{commands.join("\n")}</CodeBlock>
      </CardContent>
    </Card>
  );
}
