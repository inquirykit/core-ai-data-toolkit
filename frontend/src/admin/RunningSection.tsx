// /admin#/running: the models in memory and used in the window, with a form
// that loads one (ModelsCard), the memory limits (LimitsCard), the
// background work of every kind on the one queue (QueueCard), and every
// kind's schedules (SchedulesCard).
import { useEffect, useState, type FormEvent } from "react";
import { Boxes, Gauge, Pin, PinOff, X } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Card, CardAction, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { useAction } from "../shared/action";
import { useApi } from "../shared/api";
import { useTaskLabels } from "../shared/categories";
import { ConfirmButton, Field, Notice, SelectField, StatusLabel, SubmitButton, StatusBadge } from "../shared/components";
import { fmtAgo, fmtClock, fmtGB, fmtInt, fmtMs } from "../shared/format";
import { DataGrid, type GridColumn } from "../shared/grid";
import { LOADING_CHANGES } from "../shared/model-browser/catalog";
import { errorText, poll } from "../shared/query";
import type { LoadedModel, ModelStats, Schedule, Stats, Status, Task } from "../shared/types";
import { MODEL_IDS_LIST, type CatalogInfo } from "./catalog";
import { LoadedCard } from "./layout";
import { describeCadence, fmtUntil, isActive, pollInterval, POLL_IDLE_MS } from "../shared/tasks";
import { key } from "../shared/api";
import { QUEUE } from "../shared/keys";

export function RunningSection(props: { stats: Stats | null; catalog: CatalogInfo }) {
  const { stats, catalog } = props;
  if (!stats) return null;
  return (
    <>
      <ModelsCard stats={stats} catalog={catalog} />
      <LimitsCard stats={stats} />
      <QueueCard />
      <SchedulesCard />
    </>
  );
}

// ------------------------------------------------------------------ queue
const ACTIVE_LIMIT = 100;
const ENDED_LIMIT = 10;

/** Merges the work not done yet with the newest tasks, which may hold some of it: each task once, unfinished first. */
export function queueRows(active: Task[], newest: Task[]): Task[] {
  const seen = new Set(active.map((t) => t.id));
  return [...active, ...newest.filter((t) => !seen.has(t.id) && !isActive(t))];
}

/**
 * The tasks of every kind on the one queue (GET /queue): every one queued or running, polled fast while there is
 * one, then the newest that ended. So a long run stays in view whatever came after it.
 */
function QueueCard() {
  const client = useApi();
  const active = client.useQuery("get", "/queue", { params: { query: { status: ["queued", "running"], limit: ACTIVE_LIMIT } } }, {
    select: (d) => d.tasks,
    ...poll((d?: { tasks: Task[] }) => pollInterval(d?.tasks ?? null)),
  });
  const newest = client.useQuery("get", "/queue", { params: { query: { limit: ENDED_LIMIT } } }, { select: (d) => d.tasks, ...poll(pollInterval(active.data ?? null)) });
  const cancel = useAction(
    async (t: Task) => {
      await client.post("/queue/{id}/cancel", { params: { path: { id: t.id } } });
    },
    { failed: (t) => `Could not cancel the ${t.kind} task ${t.id}`, invalidates: [QUEUE] },
  );
  const columns: GridColumn<Task>[] = [
    { key: "kind", label: "Kind", render: (t) => t.kind },
    { key: "on", label: "On", className: "max-w-64 truncate font-mono text-xs", render: (t) => t.job ?? t.ref ?? "" },
    { key: "status", label: "Status", render: (t) => <StatusBadge status={t.status} /> },
    { key: "doing", label: "Doing", className: "max-w-80 truncate text-xs text-muted-foreground", render: (t) => t.error ?? t.message ?? "" },
    { key: "queued", label: "Queued", className: "text-xs whitespace-nowrap", render: (t) => fmtAgo(t.created) },
    {
      key: "actions",
      headClassName: "w-0",
      render: (t) =>
        isActive(t) && (
          <SubmitButton
            type="button"
            variant="outline"
            size="sm"
            className="text-destructive hover:text-destructive"
            busy={cancel.running?.[0].id === t.id}
            icon={<X aria-hidden="true" />}
            onClick={() => cancel.run(t)}
          >
            Cancel
          </SubmitButton>
        ),
    },
  ];
  return (
    <LoadedCard
      title="Background work"
      description="Jobs, eval runs, webhook deliveries, bucket copies and workflow runs: what is queued or running, then the newest that ended"
      data={active.data && newest.data ? queueRows(active.data, newest.data) : null}
      error={errorText(active.error) || errorText(newest.error)}
      onRefresh={() => void Promise.all([active.refetch(), newest.refetch()])}
    >
      {(tasks) => <DataGrid columns={columns} rows={tasks} rowKey={(t) => t.id} empty="Nothing has been queued yet" />}
    </LoadedCard>
  );
}

/** Keeps ``task`` one of ``tasks``, preferring text-generation. */
function useValidTask(tasks: string[]): [string, (task: string) => void] {
  const [task, setTask] = useState("text-generation");
  useEffect(() => {
    if (tasks.length && !tasks.includes(task)) setTask(tasks.includes("text-generation") ? "text-generation" : tasks[0]);
  }, [tasks, task]);
  return [task, setTask];
}

function TaskSelect(props: { tasks: string[]; label(task: string): string; value: string; onChange(task: string): void }) {
  return (
    <SelectField
      label="Task"
      className="w-52"
      value={props.value}
      onChange={props.onChange}
      options={props.tasks.map((t) => ({ value: t, label: props.label(t) }))}
    />
  );
}

// -------------------------------------------------------------- schedules
/** Each kind of schedule's name, and where one is changed: the section it was made in. */
const SCHEDULE_KINDS: Record<string, { label: string; href(job: string): string }> = {
  job: { label: "Job", href: () => "#/jobs" },
  run: { label: "Eval run", href: (dataset) => `#/evals/${encodeURIComponent(dataset)}` },
  workflow: { label: "Workflow", href: (workflow) => `#/workflows/${encodeURIComponent(workflow)}` },
  backup: { label: "Backup", href: () => "#/backups" },
};

/** Where a schedule is changed; null for a kind this build does not know. */
export function scheduleHref(s: Pick<Schedule, "kind" | "job">): string | null {
  return SCHEDULE_KINDS[s.kind]?.href(s.job) ?? null;
}

/** The soonest next run first; those paused or with none after, by name. */
export function sortByNextRun(schedules: Schedule[]): Schedule[] {
  const next = (s: Schedule) => (s.enabled && s.next_run != null ? s.next_run : Infinity);
  return [...schedules].sort((a, b) => next(a) - next(b) || a.name.localeCompare(b.name) || a.id.localeCompare(b.id));
}

/** Every schedule of every kind (GET /queue/schedules): what runs by itself, and when. Each is changed where it was made. */
function SchedulesCard() {
  const client = useApi();
  const query = client.useQuery("get", "/queue/schedules", {}, { select: (d) => sortByNextRun(d.schedules), ...poll(POLL_IDLE_MS) });
  const columns: GridColumn<Schedule>[] = [
    {
      key: "name",
      label: "Name",
      className: "font-medium [overflow-wrap:anywhere]",
      render: (s) => {
        const href = scheduleHref(s);
        return href ? (
          <a href={href} className="hover:underline">
            {s.name}
          </a>
        ) : (
          s.name
        );
      },
    },
    { key: "kind", label: "Kind", render: (s) => SCHEDULE_KINDS[s.kind]?.label ?? s.kind },
    { key: "cadence", label: "Cadence", className: "font-mono text-xs whitespace-nowrap", render: (s) => describeCadence(s) },
    {
      key: "next",
      label: "Next run",
      className: "whitespace-nowrap",
      render: (s) =>
        !s.enabled ? (
          <span className="text-muted-foreground">paused</span>
        ) : s.next_run ? (
          <>
            <span className="tabular-nums">{fmtClock(s.next_run, true)}</span>
            <div className="text-xs text-muted-foreground">{fmtUntil(s.next_run)}</div>
          </>
        ) : (
          <span className="text-muted-foreground">–</span>
        ),
    },
    {
      key: "last",
      label: "Last run",
      className: "whitespace-nowrap",
      render: (s) =>
        s.last_run ? (
          <span className="flex items-center gap-2">
            <span className="text-muted-foreground">{fmtAgo(s.last_run)}</span>
            {s.last_status && <StatusBadge status={s.last_status} />}
          </span>
        ) : (
          <span className="text-muted-foreground">never</span>
        ),
    },
  ];
  return (
    <LoadedCard
      title="Schedules"
      description="What runs by itself: jobs, eval runs, workflow triggers and the backup, the soonest first. Each is changed where it was made"
      data={query.data ?? null}
      error={errorText(query.error)}
      onRefresh={() => void query.refetch()}
    >
      {(schedules) => <DataGrid columns={columns} rows={schedules} rowKey={(s) => s.id} empty="Nothing is scheduled" />}
    </LoadedCard>
  );
}

// ----------------------------------------------------------------- limits
/** The PUT /admin/config body from the form's field, or what is wrong with it. */
export function limitsBody(memory: string): { values: { MAX_MEMORY_GB: number } } | string {
  const gb = Number(memory);
  if (!memory.trim() || !Number.isFinite(gb) || gb < 0) return "The memory budget must be 0 GB or more.";
  return { values: { MAX_MEMORY_GB: gb } };
}

/** What the device holds, to size the budget against. */
function deviceMemory(stats: Stats): string | null {
  const gpu = stats.process.gpus[0];
  if (gpu) return `GPU ${gpu.index}: ${fmtGB(gpu.total_gb)}`;
  const host = stats.process.host_memory;
  return host ? `${stats.process.device === "mps" ? "unified" : "host"} memory: ${fmtGB(host.total_gb)}` : null;
}

function LimitsCard(props: { stats: Stats }) {
  const client = useApi();
  const cache = props.stats.cache;
  const [memory, setMemory] = useState(String(cache.max_memory_gb));
  // The field follows the server's value until someone edits it.
  const [edited, setEdited] = useState(false);

  useEffect(() => {
    if (!edited) setMemory(String(cache.max_memory_gb));
  }, [edited, cache.max_memory_gb]);

  const save = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      const body = limitsBody(memory);
      if (typeof body === "string") throw new Error(body);
      const result = await client.put("/admin/config", { body });
      toast.success(`Applied and saved to ${result.env_file}.`, {
        description: result.evicted.length ? `Unloaded ${result.evicted.join(", ")} to fit.` : undefined,
      });
      setEdited(false);
    },
    // The stats hold the limits, models may have been unloaded to fit them, and Settings shows the value.
    { notice: true, invalidates: [...LOADING_CHANGES, key("/admin/config")] },
  );

  const device = deviceMemory(props.stats);
  return (
    <Card>
      <CardHeader>
        <CardTitle>Memory limits</CardTitle>
        <CardDescription>
          {cache.ram_used_gb != null
            ? `${fmtGB(cache.memory_used_gb)} on the GPU and ${fmtGB(cache.ram_used_gb)} in RAM`
            : fmtGB(cache.memory_used_gb)}
          {` budgeted by ${cache.cache_size} loaded`}
          {device ? ` · ${device}` : ""}
        </CardDescription>
      </CardHeader>
      <CardContent className="grid gap-3">
        <form className="flex flex-wrap items-end gap-3" onSubmit={save.run}>
          <Field label="Memory budget (GB)">
            <Input
              type="number"
              min={0}
              step={0.5}
              required
              className="w-[140px] tabular-nums"
              value={memory}
              onChange={(e) => {
                setMemory(e.target.value);
                setEdited(true);
              }}
            />
          </Field>
          <SubmitButton busy={save.busy} icon={<Gauge aria-hidden="true" />} disabled={!edited}>
            Apply
          </SubmitButton>
        </form>
        <p className="max-w-prose text-xs leading-relaxed text-muted-foreground">
          Models are budgeted by their estimated size; 0 GB means no budget, only the memory free. A lower budget unloads
          idle models at once. Saved to the settings file, so it lasts across restarts.
        </p>
        <Notice notice={save.notice} />
      </CardContent>
    </Card>
  );
}

// ----------------------------------------------------------------- models
interface ModelRow {
  key: string;
  model_id: string;
  task: string;
  loaded?: LoadedModel;
  /** The loaded model this one is another name for (a model server entry's same) */
  on?: string;
  stats?: ModelStats;
}

/** Loaded models and models used in the window, loaded first, then by requests. */
function modelRows(stats: Stats): ModelRow[] {
  const rows = new Map<string, ModelRow>();
  // A name's requests (a model server entry that is another name for a model) show beside the model it runs on.
  const named = new Map<string, LoadedModel>();
  for (const [key, info] of Object.entries(stats.cache.model_details)) {
    rows.set(key, { key, model_id: info.model_id, task: info.task, loaded: info });
    for (const name of info.names ?? []) named.set(`${name}:${info.task}`, info);
  }
  for (const m of stats.models) {
    const on = named.get(m.model_key);
    const row = rows.get(m.model_key) ?? { key: m.model_key, model_id: m.model_id, task: m.task, ...(on ? { loaded: on, on: on.model_id } : {}) };
    rows.set(m.model_key, { ...row, stats: m });
  }
  return [...rows.values()].sort(
    (a, b) => Number(Boolean(b.loaded)) - Number(Boolean(a.loaded)) || (b.stats?.requests ?? 0) - (a.stats?.requests ?? 0),
  );
}

const DTYPES = ["auto", "float16", "bfloat16", "float32"];

const failedOf = (s?: ModelStats): number => (s?.errors ?? 0) + (s?.client_errors ?? 0);
const LOADED: Status = { label: "Loaded", color: "var(--good)" };
const NOT_LOADED: Status = { label: "Not loaded", color: "var(--axis)" };

function ModelsCard(props: { stats: Stats; catalog: CatalogInfo }) {
  const client = useApi();
  const { catalog } = props;
  const [modelId, setModelId] = useState("");
  const [task, setTask] = useValidTask(catalog.tasks);
  const taskLabel = useTaskLabels();
  const [dtype, setDtype] = useState("auto");

  // ``from`` names the button that asked (the form, or a row's key), to disable it alone.
  const load = useAction(
    async (id: string, forTask: string, torchDtype: string, _from: string) => {
      // One toast from start to finish, turning into the outcome: a load can take minutes.
      const toastId = toast.loading(`Loading ${id} for ${forTask}…`, { description: "Large models can take minutes." });
      const started = performance.now();
      try {
        await client.post("/models/load", { body: { model_id: id, task: forTask, torch_dtype: torchDtype } });
        toast.success(`Loaded ${id} in ${fmtMs(performance.now() - started)}.`, { id: toastId, description: undefined });
      } catch (e) {
        toast.dismiss(toastId);
        throw e;
      }
    },
    { failed: (id) => `Could not load ${id}`, invalidates: LOADING_CHANGES },
  );

  const unload = useAction(
    (row: ModelRow) => client.delete("/models/{model_id}/{task}", { params: { path: { model_id: row.model_id, task: row.task } } }),
    { success: (_, row) => `Unloaded ${row.model_id}.`, failed: (row) => `Could not unload ${row.model_id}`, invalidates: LOADING_CHANGES },
  );

  const pin = useAction(
    (row: ModelRow, pinned: boolean) =>
      client.put("/models/{model_id}/{task}/pin", { params: { path: { model_id: row.model_id, task: row.task } }, body: { pinned } }),
    { failed: (row, pinned) => `Could not ${pinned ? "pin" : "unpin"} ${row.model_id}`, invalidates: LOADING_CHANGES },
  );

  // Asked to confirm first, by the dialog around the "Unload all" button.
  const clearAll = useAction(() => client.delete("/models/clear"), { success: "Unloaded all models.", failed: "Could not unload", invalidates: LOADING_CHANGES });

  // The row (or form) whose request is running, to disable its button.
  const busy = load.running?.[3] ?? unload.running?.[0].key ?? pin.running?.[0].key ?? (clearAll.busy ? "all" : null);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    load.run(modelId.trim(), task, dtype, "form");
  };
  const rows = modelRows(props.stats);

  const columns: GridColumn<ModelRow>[] = [
    {
      key: "model",
      label: "Model",
      headClassName: "pl-4",
      className: "pl-4 font-mono text-[13px] font-medium",
      render: (r) => (
        <>
          {r.model_id}
          {r.on && <div className="mt-0.5 text-xs font-normal text-muted-foreground">{`runs on ${r.on}`}</div>}
        </>
      ),
    },
    { key: "task", label: "Task", className: "text-muted-foreground", render: (r) => r.task },
    {
      key: "state",
      label: "State",
      render: (r) =>
        r.loaded ? (
          <>
            <StatusLabel status={LOADED} live />
            <div className="mt-0.5 pl-4 text-xs text-muted-foreground">
              {`${r.loaded.kind === "server" ? "server" : r.loaded.torch_dtype} · ${r.loaded.memory_usage != null ? `${fmtGB(r.loaded.memory_usage)} · ` : ""}${fmtAgo(r.loaded.loaded_at)}${r.loaded.pinned ? " · pinned" : ""}`}
            </div>
          </>
        ) : (
          <StatusLabel status={NOT_LOADED} className="text-muted-foreground" />
        ),
    },
    {
      key: "waiting",
      label: "Waiting",
      align: "right",
      className: (r) => (r.loaded?.waiting ? "" : "text-muted-foreground"),
      render: (r) =>
        r.loaded?.waiting ? (
          <>
            {fmtInt(r.loaded.waiting)}
            {r.loaded.estimated_wait_ms != null && <div className="mt-0.5 text-xs text-muted-foreground">{`~${fmtMs(r.loaded.estimated_wait_ms)}`}</div>}
          </>
        ) : (
          "–"
        ),
    },
    { key: "requests", label: "Requests", align: "right", render: (r) => fmtInt(r.stats?.requests ?? 0) },
    {
      key: "failed",
      label: "Failed",
      align: "right",
      className: (r) => (failedOf(r.stats) ? "text-critical-text" : "text-muted-foreground"),
      render: (r) => (failedOf(r.stats) ? fmtInt(failedOf(r.stats)) : "–"),
    },
    { key: "p50", label: "p50", align: "right", render: (r) => fmtMs(r.stats?.p50_ms) },
    { key: "p95", label: "p95", align: "right", render: (r) => fmtMs(r.stats?.p95_ms) },
    { key: "cold", label: "Cold starts", align: "right", render: (r) => fmtInt(r.stats?.cold_starts ?? 0) },
    {
      key: "last",
      label: "Last used",
      className: "text-muted-foreground",
      render: (r) => fmtAgo(Math.max(r.loaded?.last_used ?? 0, r.stats?.last_request ?? 0)),
    },
    {
      key: "actions",
      headClassName: "pr-4",
      className: "pr-4 text-right",
      render: (r) => {
        // Offer a load only for models known to work: listed, or answered at least once.
        const loadable = (r.stats?.requests ?? 0) > failedOf(r.stats) || catalog.taskOf[r.model_id] === r.task;
        if (r.loaded) {
          const pinned = r.loaded.pinned;
          return (
            <span className="inline-flex gap-2">
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={busy === r.key}
                aria-pressed={pinned}
                title={pinned ? "Pinned: never unloaded to make room or when idle. Click to unpin." : "Keep it loaded: never unloaded to make room or when idle"}
                onClick={() => pin.run(r, !pinned)}
              >
                {pinned ? <PinOff aria-hidden="true" /> : <Pin aria-hidden="true" />}
                {pinned ? "Unpin" : "Pin"}
              </Button>
              <Button type="button" variant="outline" size="sm" disabled={busy === r.key} onClick={() => unload.run(r)}>
                Unload
              </Button>
            </span>
          );
        }
        return loadable ? (
          <Button type="button" variant="outline" size="sm" disabled={busy === r.key} onClick={() => load.run(r.model_id, r.task, "auto", r.key)}>
            Load
          </Button>
        ) : null;
      },
    },
  ];

  return (
    <Card>
      <CardHeader>
        <CardTitle>Loaded and recently used</CardTitle>
        <CardDescription>Models in memory, and models that answered requests in this window</CardDescription>
        <CardAction className="flex flex-wrap justify-end gap-2">
          <Button asChild variant="outline" size="sm">
            <a href="#/models">
              <Boxes aria-hidden="true" />
              Browse models
            </a>
          </Button>
          <ConfirmButton
            label="Unload all"
            title="Unload every model from memory?"
            body="Requests will reload them as needed."
            disabled={busy === "all"}
            onConfirm={clearAll.run}
          />
        </CardAction>
      </CardHeader>
      <CardContent className="grid gap-5">
        <form className="flex flex-wrap items-end gap-3" onSubmit={submit}>
          <Field label="Model ID" className="min-w-56 flex-1">
            <Input
              list={MODEL_IDS_LIST}
              placeholder="Qwen/Qwen2.5-0.5B-Instruct, org/model, vega-4b…"
              required
              autoComplete="off"
              value={modelId}
              onChange={(e) => {
                setModelId(e.target.value);
                const known = catalog.taskOf[e.target.value.trim()];
                if (known) setTask(known);
              }}
            />
          </Field>
          <TaskSelect tasks={catalog.tasks} label={taskLabel} value={task} onChange={setTask} />
          <SelectField label="Dtype" className="w-32" value={dtype} onChange={setDtype} options={DTYPES.map((d) => ({ value: d, label: d }))} />
          <SubmitButton busy={busy === "form"}>Load</SubmitButton>
        </form>
        <div className="overflow-hidden rounded-lg border">
          <DataGrid columns={columns} rows={rows} rowKey={(r) => r.key} headerClassName="bg-muted/50" empty="No models loaded or used in this window" />
        </div>
      </CardContent>
    </Card>
  );
}
