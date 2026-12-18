// A workspace's Overview in the Data section: its label, which can be changed; its tables, its buckets, its
// relationships (with the tables each joins); its views and dashboards; and how a client writes a row. "Relationship"
// is the dashboard's word for the API's edge type. A table is a graph table, which relationships can join, unless it
// was made plain: those are marked, and so are kept tables, which a part of the service keeps (read-only here).
import { useState, type FormEvent, type ReactNode } from "react";
import { ChevronRight, Files, LayoutDashboard, Lock, Pencil, Spline } from "lucide-react";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardAction, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { CodeBlock, ConfirmButton, CopyButton, Notice, SubmitButton } from "../../shared/components";
import { fmtAgo, fmtBytes, fmtInt, plural } from "../../shared/format";
import { DataGrid, type GridColumn } from "../../shared/grid";
import { DEFAULT_WORKSPACE, dataHash, isOwn, vectorField, WORKSPACE_CHANGED, type TableInfo, type Workspace } from "./data";
import { joinLabel } from "./graph/edges";
import { useEdgeTypes } from "./graph/DataEdgeType";
import { PinToggle, type Pins } from "./DataPins";
import { useWorkspaceViews } from "./views/DataViews";
import { ViewIcon } from "./views/ViewDisplay";
import { describeView, type DashboardInfo, type ViewInfo } from "./views/views";
import { WORKSPACES } from "../../shared/keys";

export function WorkspaceCard({ workspace, pins }: { workspace: Workspace; pins: Pins }) {
  const client = useApi();
  const rows = workspace.tables.reduce((sum, t) => sum + t.count, 0);
  const edges = workspace.edges.reduce((sum, e) => sum + e.count, 0);
  const own = isOwn(workspace);
  // Tables a part of the service keeps here: while it holds one, the workspace cannot be deleted.
  const kept = workspace.tables.filter((t) => t.kept).length;
  // A bucket's size is its rows': its files' bytes are kept apart, in DATA_DIR/files.
  const buckets = workspace.tables.filter((t) => t.bucket).length;
  const example = `curl -X PUT ${location.origin}/db/${workspace.name}/todos/1 \\
  -H 'X-API-Key: <API_KEY>' -H 'Content-Type: application/json' \\
  -d '{"title": "Hello", "tags": ["first"]}'`;

  const drop = useAction(
    async () => {
      await client.delete("/db/{workspace}", { params: { path: { workspace: workspace.name } } });
      location.hash = dataHash({});
    },
    // The list only: the workspace's own load is gone with it.
    { success: `Deleted ${workspace.name}.`, failed: `Could not delete ${workspace.name}`, invalidates: [WORKSPACES] },
  );

  return (
    <Card className="gap-4">
      <CardHeader>
        <CardTitle className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-2">
          <span className="max-w-full truncate font-mono text-lg" title={workspace.name}>
            {workspace.name}
          </span>
          <LabelEditor workspace={workspace} />
        </CardTitle>
        <CardDescription>
          {plural(workspace.tables.length - buckets, "table")}
          {buckets > 0 && ` · ${plural(buckets, "bucket")}`} · {fmtInt(rows)} rows
          {workspace.edges.length > 0 && ` · ${plural(edges, "relationship")}`} · {fmtBytes(workspace.size_bytes)} on disk
          {buckets > 0 && ", besides the buckets' files"}
          {workspace.name === DEFAULT_WORKSPACE && " · always there"}
          {kept > 0 && ` · ${plural(kept, "table")} kept by the service`}
        </CardDescription>
        <CardAction className="flex flex-wrap justify-end gap-2">
          {!own && !kept && workspace.name !== DEFAULT_WORKSPACE && (
            <ConfirmButton
              label="Delete workspace"
              title={`Delete ${workspace.name}?`}
              body={`Its ${workspace.tables.length} tables and ${fmtInt(rows)} rows are deleted with it. This cannot be undone.`}
              busy={drop.busy}
              onConfirm={drop.run}
            />
          )}
        </CardAction>
      </CardHeader>
      <CardContent className="grid gap-5">
        {own && <Notice notice={{ text: `Read-only here: kept by the service (${workspace.managed}).` }} />}
        <Group title="Tables">
          <TableList workspace={workspace.name} tables={workspace.tables.filter((t) => !t.bucket)} markPlain={!own} pins={pins} />
        </Group>
        {buckets > 0 && (
          <Group title="Buckets">
            <TableList workspace={workspace.name} tables={workspace.tables.filter((t) => t.bucket)} markPlain={false} pins={pins} buckets />
          </Group>
        )}
        {workspace.edges.length > 0 && (
          <Group title="Relationships">
            <EdgeTypes workspace={workspace} />
          </Group>
        )}
        <ViewsList workspace={workspace.name} />
        {/* Folded away once the workspace has tables: it is what an empty one needs first. */}
        <Collapsible defaultOpen={!workspace.tables.length} className="grid gap-2">
          <CollapsibleTrigger className="group flex w-fit items-center gap-1.5 text-sm font-medium outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50">
            <ChevronRight className="size-3.5 transition-transform duration-200 group-data-[state=open]:rotate-90" aria-hidden="true" />
            Use from a client
          </CollapsibleTrigger>
          <CollapsibleContent className="grid gap-2">
            <p className="text-sm text-muted-foreground">
              {workspace.tables.length ? "Clients write rows like this (a missing table is made on the first write):" : "No tables yet. Create one with the + beside Tables (a sample comes with rows to try), or let a client's first write make it:"}
            </p>
            <CodeBlock>{example}</CodeBlock>
            <div>
              <CopyButton value={example} />
            </div>
          </CollapsibleContent>
        </Collapsible>
      </CardContent>
    </Card>
  );
}

/**
 * The workspace's label beside its name, and, unless the service keeps it, a button that edits it in place: saved
 * on Enter, cleared when saved empty (PATCH /db/{workspace}).
 */
function LabelEditor({ workspace }: { workspace: Workspace }) {
  const client = useApi();
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState("");
  const save = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      await client.patch("/db/{workspace}", { params: { path: { workspace: workspace.name } }, body: { label: text.trim() || null } });
      setEditing(false);
    },
    { notice: true, invalidates: WORKSPACE_CHANGED },
  );
  if (editing) {
    return (
      <form className="flex flex-wrap items-center gap-2 font-sans text-sm font-normal" onSubmit={save.run}>
        <Input
          aria-label="Label"
          placeholder="What it holds, in words"
          maxLength={200}
          autoFocus
          autoComplete="off"
          className="h-8 w-72"
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => e.key === "Escape" && setEditing(false)}
        />
        <SubmitButton size="sm" busy={save.busy}>
          Save
        </SubmitButton>
        <Button type="button" variant="ghost" size="sm" onClick={() => setEditing(false)}>
          Cancel
        </Button>
        <Notice notice={save.notice} />
      </form>
    );
  }
  if (isOwn(workspace)) return workspace.label ? <span className="font-sans text-sm font-normal text-muted-foreground">{workspace.label}</span> : null;
  return (
    <span className="flex items-center gap-1 font-sans text-sm font-normal text-muted-foreground">
      {workspace.label ?? <span className="italic">No label</span>}
      <Button
        type="button"
        variant="ghost"
        size="icon"
        className="size-7"
        aria-label="Edit the label"
        title="Edit the label: what the workspace holds, in words"
        onClick={() => {
          setText(workspace.label ?? "");
          save.clear();
          setEditing(true);
        }}
      >
        <Pencil aria-hidden="true" />
      </Button>
    </span>
  );
}

/** A part of the workspace's page under its heading: its tables, relationships or views. */
function Group({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="grid gap-2" aria-label={title}>
      <h3 className="text-sm font-medium">{title}</h3>
      {children}
    </section>
  );
}

/**
 * The tables: each opens its page, and can be pinned. A kept one names what keeps it; with ``markPlain``, a plain
 * one says relationships cannot join it. With ``buckets``, the columns name a bucket and its files.
 */
function TableList({ workspace, tables, markPlain, pins, buckets }: { workspace: string; tables: TableInfo[]; markPlain: boolean; pins: Pins; buckets?: boolean }) {
  const columns: GridColumn<TableInfo>[] = [
    {
      key: "table",
      label: buckets ? "Bucket" : "Table",
      headClassName: "pl-4",
      className: "pl-4",
      render: (t) => (
        <>
          <a className="font-mono text-[13px] font-medium hover:underline" href={dataHash({ workspace, table: t.name })}>
            {t.name}
          </a>
          {t.kept && <KeptBadge keeper={t.kept} className="ml-2" />}
          {markPlain && !t.graph && !t.kept && !t.bucket && <NoRelationships className="ml-2" />}
        </>
      ),
    },
    {
      key: "schema",
      label: "Schema",
      className: "font-mono text-xs text-muted-foreground",
      render: (t) => {
        if (t.bucket) return "files: name, size, sha256, type, time";
        const vector = vectorField(t.fields);
        return t.fields.length ? `${plural(t.fields.length, "field")}${t.strict ? ", strict" : ""}${vector ? `, vector of ${vector.dimensions}` : ""}` : "none";
      },
    },
    { key: "rows", label: buckets ? "Files" : "Rows", align: "right", render: (t) => fmtInt(t.count) },
    {
      key: "size",
      label: "Size",
      align: "right",
      headTitle:
        "On disk in the database: the table's rows, its indexes and its rows' lists of relationships, in files that grow a page at a time and never shrink. A bucket's files are kept apart and not counted",
      className: "text-muted-foreground",
      title: (t) => (t.bucket ? "Its rows only: the files' bytes are kept apart, in DATA_DIR/files" : undefined),
      render: (t) => fmtBytes(t.size_bytes),
    },
    {
      key: "pin",
      label: <span className="sr-only">Pinned</span>,
      headClassName: "w-0 pr-2",
      className: "pr-2 text-right",
      render: (t) => <PinToggle pins={pins} workspace={workspace} table={t.name} />,
    },
  ];
  return (
    <div className="overflow-hidden rounded-lg border">
      <DataGrid columns={columns} rows={tables} rowKey={(t) => t.name} headerClassName="bg-muted/50" rowHref={(t) => dataHash({ workspace, table: t.name })} empty="No tables" />
    </div>
  );
}

/** A view or a dashboard, as the workspace's list of them shows it. */
type ViewEntry = { kind: "view"; view: ViewInfo } | { kind: "dashboard"; dashboard: DashboardInfo };

/**
 * The workspace's dashboards and views (saved reads with params and a display, which a client key runs), each opening
 * its page; none while it has neither (the + beside Views in the sidebar makes them).
 */
function ViewsList({ workspace }: { workspace: string }) {
  const { views, dashboards, more, error } = useWorkspaceViews(workspace);
  const entries: ViewEntry[] = [
    ...(dashboards ?? []).map((dashboard) => ({ kind: "dashboard" as const, dashboard })),
    ...(views ?? []).map((view) => ({ kind: "view" as const, view })),
  ];
  const hrefOf = (e: ViewEntry) => (e.kind === "view" ? dataHash({ workspace, viewName: e.view.name }) : dataHash({ workspace, dashboard: e.dashboard.name }));
  const columns: GridColumn<ViewEntry>[] = [
    {
      key: "name",
      label: "View or dashboard",
      headClassName: "pl-4",
      className: "pl-4",
      render: (e) => (
        <a className="inline-flex items-center gap-1.5 font-mono text-[13px] font-medium hover:underline" href={hrefOf(e)}>
          {e.kind === "view" ? <ViewIcon type={e.view.display.type} className="size-3.5 text-muted-foreground" /> : <LayoutDashboard className="size-3.5 text-muted-foreground" aria-hidden="true" />}
          {e.kind === "view" ? e.view.name : e.dashboard.name}
        </a>
      ),
    },
    {
      key: "what",
      label: "What it shows",
      className: "text-muted-foreground",
      render: (e) =>
        e.kind === "view"
          ? `${e.view.label ? `${e.view.label}: ` : ""}${describeView(e.view).toLowerCase()}`
          : `${e.dashboard.title}: ${plural(e.dashboard.items.length, "view")}`,
    },
    { key: "updated", label: "Changed", align: "right", headClassName: "pr-4", className: "pr-4 text-muted-foreground", render: (e) => fmtAgo(e.kind === "view" ? e.view.updated : e.dashboard.updated) },
  ];
  if (!entries.length && !error) return null;
  return (
    <Group title="Views">
      {error && <p className="text-sm text-critical-text">{error}</p>}
      {entries.length > 0 && (
        <div className="overflow-hidden rounded-lg border">
          <DataGrid
            columns={columns}
            rows={entries}
            rowKey={(e) => `${e.kind}/${e.kind === "view" ? e.view.name : e.dashboard.name}`}
            headerClassName="bg-muted/50"
            rowHref={hrefOf}
            empty="No views"
          />
        </div>
      )}
      {more && <p className="text-xs text-muted-foreground">The first 500 of each.</p>}
    </Group>
  );
}

/**
 * The workspace's relationships (edge types): each joins rows of its tables (PUT /db/{ws}/_edges)
 * and opens its page. ``joins`` (GET /db/{ws}/_edges, a read of every edge) comes after the list. An admin
 * can drop one unless the service keeps the workspace.
 */
function EdgeTypes({ workspace }: { workspace: Workspace }) {
  const client = useApi();
  const details = useEdgeTypes(workspace.name).data;
  const drop = useAction(
    async (name: string) => {
      await client.delete("/db/{workspace}/_edges/{edge_type}", { params: { path: { workspace: workspace.name, edge_type: name } } });
    },
    { success: (_, name) => `Dropped the relationship ${name}.`, failed: (name) => `Could not drop ${name}`, invalidates: WORKSPACE_CHANGED },
  );

  const columns: GridColumn<Workspace["edges"][number]>[] = [
    {
      key: "name",
      label: "Relationship",
      headClassName: "pl-4",
      className: "pl-4 font-mono text-[13px] font-medium",
      render: (e) => (
        <a className="inline-flex items-center gap-1.5 hover:underline" href={dataHash({ workspace: workspace.name, edge: e.name })}>
          <Spline className="size-3.5 text-muted-foreground" aria-hidden="true" />
          {e.name}
        </a>
      ),
    },
    {
      key: "joins",
      label: "Joins",
      headTitle: "The tables it goes from and to",
      className: "font-mono text-xs text-muted-foreground",
      render: (e) => details?.find((d) => d.name === e.name)?.joins.map((j) => joinLabel(j)).join(", ") ?? "…",
    },
    { key: "count", label: "Count", align: "right", render: (e) => fmtInt(e.count) },
    {
      key: "size",
      label: "Size",
      align: "right",
      headClassName: "pr-4",
      headTitle: "On disk: its bucket files, which grow a page at a time and never shrink",
      className: "pr-4 text-muted-foreground",
      render: (e) => fmtBytes(e.size_bytes),
    },
    {
      key: "drop",
      headClassName: "w-0 pr-2",
      className: "pr-2 text-right",
      render: (e) =>
        !workspace.managed && (
          <ConfirmButton
            label="Drop"
            title={`Drop the relationship ${e.name}?`}
            body={`All ${fmtInt(e.count)} ${e.name} relationships are deleted; the rows they join stay. This cannot be undone.`}
            busy={drop.running?.[0] === e.name}
            onConfirm={() => drop.run(e.name)}
          />
        ),
    },
  ];
  return (
    <div className="overflow-hidden rounded-lg border">
      <DataGrid columns={columns} rows={workspace.edges} rowKey={(e) => e.name} headerClassName="bg-muted/50" empty="No relationships" />
    </div>
  );
}

/** The mark of a plain table (made with ``graph: false``, or before tables were graph tables): relationships cannot join its rows. */
export function NoRelationships({ className }: { className?: string }) {
  return (
    <Badge
      variant="outline"
      className={cn("font-normal text-muted-foreground", className)}
      title="Made as a plain table: relationships cannot join its rows. To link them, create a new table and copy the rows over."
    >
      no relationships
    </Badge>
  );
}

/** The mark of a bucket: a table of files, which only its file routes write. */
export function BucketBadge({ className }: { className?: string }) {
  return (
    <Badge
      variant="outline"
      className={cn("font-normal text-muted-foreground", className)}
      title="A bucket: each row is a file, its bytes on disk. Files are uploaded and deleted here or through /db/<workspace>/<bucket>/_files, never as rows."
    >
      <Files aria-hidden="true" />
      bucket of files
    </Badge>
  );
}

/** The mark of a kept table: a part of the service (``keeper``) keeps it, so it is read-only here. */
export function KeptBadge({ keeper, className }: { keeper: string; className?: string }) {
  return (
    <Badge variant="outline" className={cn("max-w-64 font-normal text-muted-foreground", className)} title={`Read-only here: kept by the service (${keeper}).`}>
      <Lock aria-hidden="true" />
      <span className="truncate">{keeper}</span>
    </Badge>
  );
}
