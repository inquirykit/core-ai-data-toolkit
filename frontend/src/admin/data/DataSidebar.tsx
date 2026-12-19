// The Data section's sidebar: one workspace at a time. Its name at the top opens the switcher, which finds a
// workspace or a table by name and lists the pinned tables and the service's own workspaces; the + beside it makes one.
// Under it, the open workspace's pages (Overview, Query, Diagram), then its tables, buckets, relationships and views.
import { useState, type ReactNode } from "react";
import { ChevronRight, ChevronsUpDown, Database, Files, LayoutDashboard, LayoutGrid, Pin, Plus, Radar, RotateCw, Search, Shapes, Spline, SquareTerminal, Table2, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { HoverCard, HoverCardContent, HoverCardTrigger } from "@/components/ui/hover-card";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { fmtBytes, fmtInt, plural } from "../../shared/format";
import {
  dataHash,
  isOwn,
  pageOf,
  pinnedTables,
  searchTree,
  type DataLocation,
  type TableEntry,
  type TreeEntry,
  type Workspace,
  type WorkspaceEntry,
} from "./data";
import { NewDialog, NewViewMenu, NewWorkspaceDialog } from "./DataNew";
import { type Pins } from "./DataPins";
import { useWorkspaceViews } from "./views/DataViews";
import { ViewIcon } from "./views/ViewDisplay";
import { ListCard, NavRow, NoRows } from "../layout";

export function DataSidebar(props: {
  /** The workspaces and the service's own, as GET /db?all=true lists them */
  all: WorkspaceEntry[] | null;
  /** Whether GET /db has more than the page listed */
  more: boolean;
  /** The open workspace, read whole (GET /db/{workspace}): its tables' counts and sizes */
  current: Workspace | null;
  loc: DataLocation;
  pins: Pins;
  error: string;
  reload(): Promise<unknown>;
}) {
  const open = props.all?.find((w) => w.name === props.loc.workspace) ?? props.current;
  const [making, setMaking] = useState(false);
  const picker = (onPick?: () => void) => (
    <WorkspacePicker all={props.all ?? []} more={props.more} loc={props.loc} pins={props.pins} onPick={onPick} />
  );
  return (
    <>
      <NewWorkspaceDialog open={making} onOpenChange={setMaking} />
      <ListCard
        title={
          // New workspace and Refresh share the title's row, centred on the switcher's two lines; the card's own
          // actions would sit at its top.
          <div className="flex min-w-0 items-center gap-1">
            {open ? <WorkspaceSwitcher workspace={open} picker={picker} /> : <span className="min-w-0 flex-1 truncate">Workspaces</span>}
            <Button type="button" variant="ghost" size="icon" className="size-8 shrink-0" aria-label="New workspace" title="New workspace" onClick={() => setMaking(true)}>
              <Plus aria-hidden="true" />
            </Button>
            <Button type="button" variant="ghost" size="icon" className="size-8 shrink-0" aria-label="Refresh" onClick={props.reload}>
              <RotateCw aria-hidden="true" />
            </Button>
          </div>
        }
        label={open ? `${open.name}: its pages and contents` : "Workspaces"}
        loaded={Boolean(props.all)}
        error={props.error}
      >
        {open ? <WorkspaceContents workspace={open} details={props.current ?? undefined} loc={props.loc} /> : picker()}
      </ListCard>
    </>
  );
}

/** The open workspace's name and label; a click opens the picker over the sidebar, which closes once a link in it is followed. */
function WorkspaceSwitcher({ workspace, picker }: { workspace: WorkspaceEntry; picker(onPick: () => void): ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger
        className="-ml-2 flex min-w-0 flex-1 items-center gap-2 rounded-md px-2 py-1 text-left outline-none hover:bg-muted focus-visible:ring-[3px] focus-visible:ring-ring/50"
        title="Switch workspace, or find a table"
      >
        <Database className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
        <span className="grid min-w-0">
          <span className="truncate font-mono">{workspace.name}</span>
          {workspace.label && <span className="truncate text-xs font-normal text-muted-foreground">{workspace.label}</span>}
        </span>
        <ChevronsUpDown className="ml-auto size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="max-h-[75vh] w-80 overflow-y-auto p-2"
        // Escape in a search with text in it clears the search (TreeSearch) and leaves the picker open. Said here, since
        // the popover hears the key before the search does.
        onEscapeKeyDown={(e) => e.target instanceof HTMLInputElement && e.target.value && e.preventDefault()}
      >
        {picker(() => setOpen(false))}
      </PopoverContent>
    </Popover>
  );
}

/**
 * Every workspace, found by a search of their names and their tables' (searchTree), the pinned tables first, the
 * service's own folded away after them (read-only here). ``onPick`` runs once a link in it is followed.
 */
function WorkspacePicker(props: { all: WorkspaceEntry[]; more: boolean; loc: DataLocation; pins: Pins; onPick?(): void }) {
  const [search, setSearch] = useState("");
  // Whether the service's own are unfolded, once the admin has said; until then, while one of them is open.
  const [ownOpen, setOwnOpen] = useState<boolean | null>(null);
  const searching = Boolean(search.trim());
  const tree = searchTree(props.all.filter((w) => !isOwn(w)), search);
  const own = props.all.filter(isOwn);
  const ownTree = searchTree(own, search);
  const pinned = searching ? [] : pinnedTables([...tree, ...ownTree], props.pins.keys);
  const showOwn = (searching && ownTree.length > 0) || (ownOpen ?? own.some((w) => w.name === props.loc.workspace));
  const entry = (e: TreeEntry) => <PickerEntry key={e.workspace.name} entry={e} loc={props.loc} searching={searching} />;
  return (
    <div className="grid min-w-0 gap-2" onClick={(e) => (e.target as Element).closest("a") && props.onPick?.()}>
      <TreeSearch value={search} onChange={setSearch} />
      {pinned.length > 0 && (
        <Group label="Pinned" icon={<Pin className="size-3" aria-hidden="true" />}>
          {pinned.map(({ workspace, table }) => (
            <TableRow
              key={`${workspace.name}/${table.name}`}
              workspace={workspace.name}
              table={table}
              active={workspace.name === props.loc.workspace && table.name === props.loc.table}
              label={
                <>
                  <span className="text-muted-foreground">{workspace.name}/</span>
                  {table.name}
                </>
              }
            />
          ))}
        </Group>
      )}
      <div role="group" aria-label="Workspaces" className="grid min-w-0 gap-0.5">
        {tree.map(entry)}
        {searching && !tree.length && !ownTree.length && <NoRows>No workspace or table matches “{search.trim()}”</NoRows>}
        {!searching && !tree.length && <NoRows>No workspaces yet</NoRows>}
        {props.more && <NoRows>The first page of workspaces, by name: search for the rest</NoRows>}
      </div>
      {(searching ? ownTree.length > 0 : own.length > 0) && (
        <Collapsible open={showOwn} onOpenChange={setOwnOpen} className="border-t pt-1">
          <CollapsibleTrigger
            className="group flex h-8 w-full items-center gap-2 rounded-md px-2 text-left text-xs font-medium text-muted-foreground outline-none hover:bg-muted hover:text-foreground focus-visible:ring-[3px] focus-visible:ring-ring/50"
            title="Where the service keeps its own data (evals, jobs, enrichers, the playground): browsable, read-only here"
          >
            <ChevronRight className="size-3.5 transition-transform duration-200 group-data-[state=open]:rotate-90" aria-hidden="true" />
            The service's own
            <span className="ml-auto tabular-nums">{own.length}</span>
          </CollapsibleTrigger>
          <CollapsibleContent className="grid gap-0.5">{ownTree.map(entry)}</CollapsibleContent>
        </Collapsible>
      )}
    </div>
  );
}

/** A workspace in the picker; under it, while searching, the tables and relationships the search found in it. */
function PickerEntry({ entry, loc, searching }: { entry: TreeEntry; loc: DataLocation; searching: boolean }) {
  const ws = entry.workspace;
  return (
    <div className="min-w-0">
      <Row
        href={dataHash({ workspace: ws.name })}
        active={ws.name === loc.workspace}
        icon={<Database aria-hidden="true" />}
        label={
          <>
            {ws.name}
            {ws.label && <span className="ml-1.5 font-sans text-muted-foreground">{ws.label}</span>}
          </>
        }
        name={ws.label ? `${ws.name}: ${ws.label}` : ws.name}
        meta={ws.tables.length || ws.edges.length ? <KindCounts workspace={ws} loc={loc} /> : "empty"}
      />
      {searching && (entry.tables.length > 0 || entry.edges.length > 0) && (
        <div className="ml-4 grid min-w-0 gap-0.5 border-l pl-2">
          {entry.tables.map((t) => (
            <TableRow key={t.name} workspace={ws.name} table={t} active={ws.name === loc.workspace && t.name === loc.table} />
          ))}
          {entry.edges.map((e) => (
            <EdgeRow key={e.name} workspace={ws.name} edge={e.name} active={ws.name === loc.workspace && e.name === loc.edge} />
          ))}
        </div>
      )}
    </div>
  );
}

/**
 * How many tables, buckets and relationships a workspace in the picker holds, each kind it has by its icon; hovering
 * them lists them by name, each a link to its page. Views are not counted: GET /db does not list them.
 */
function KindCounts({ workspace, loc }: { workspace: WorkspaceEntry; loc: DataLocation }) {
  const ws = workspace.name;
  const here = ws === loc.workspace;
  const tableRow = (t: TableEntry) => <TableRow key={t.name} workspace={ws} table={t} active={here && t.name === loc.table} />;
  const tables = workspace.tables.filter((t) => !t.bucket);
  const buckets = workspace.tables.filter((t) => t.bucket);
  const kinds = [
    { label: "Tables", one: "table", Icon: Table2, rows: tables.map(tableRow) },
    { label: "Buckets", one: "bucket", Icon: Files, rows: buckets.map(tableRow) },
    {
      label: "Relationships",
      one: "relationship",
      Icon: Spline,
      rows: workspace.edges.map((e) => <EdgeRow key={e.name} workspace={ws} edge={e.name} active={here && e.name === loc.edge} />),
    },
  ].filter((k) => k.rows.length);
  return (
    <HoverCard>
      <HoverCardTrigger asChild>
        <span role="img" aria-label={kinds.map((k) => plural(k.rows.length, k.one)).join(", ")} className="flex h-8 items-center gap-2">
          {kinds.map(({ label, Icon, rows }) => (
            <span key={label} className="flex items-center gap-1">
              <Icon aria-hidden="true" />
              {fmtInt(rows.length)}
            </span>
          ))}
        </span>
      </HoverCardTrigger>
      <HoverCardContent side="right" align="start" aria-label={`In ${ws}`} className="grid max-h-[min(24rem,var(--radix-hover-card-content-available-height))] gap-2 overflow-y-auto p-2">
        {kinds.map(({ label, rows }) => (
          <Group key={label} label={label}>
            {rows}
          </Group>
        ))}
      </HoverCardContent>
    </HoverCard>
  );
}

/** The search of the picker: it narrows the workspaces and tables listed as it is typed; Escape clears it. */
function TreeSearch({ value, onChange }: { value: string; onChange(value: string): void }) {
  return (
    <div className="relative">
      <Search className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
      <Input
        type="text"
        aria-label="Find a table or workspace"
        placeholder="Find a table (or app/table)"
        title="Matches table names, and workspace names and labels; app/peo looks for tables like peo in workspaces like app"
        autoComplete="off"
        spellCheck={false}
        className="h-8 pr-7 pl-7 text-sm"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={(e) => e.key === "Escape" && onChange("")}
      />
      {value && (
        <button type="button" aria-label="Clear the search" className="absolute top-1/2 right-2 -translate-y-1/2 text-muted-foreground hover:text-foreground" onClick={() => onChange("")}>
          <X className="size-3.5" />
        </button>
      )}
    </div>
  );
}

/**
 * The open workspace: its pages (Overview, Query, Diagram), then its tables, buckets, relationships
 * and views. ``details``, the workspace read whole, gives the counts.
 */
function WorkspaceContents({ workspace, details, loc }: { workspace: WorkspaceEntry; details?: Workspace; loc: DataLocation }) {
  const ws = workspace.name;
  const page = pageOf(loc);
  const tables = workspace.tables.length;
  // The service's own are read-only here: nothing to make in them.
  const own = isOwn(workspace);
  const graphTables = workspace.tables.filter((t) => t.graph).length;
  // Buckets hold files, not rows: listed under a heading of their own.
  const rows = workspace.tables.filter((t) => !t.bucket);
  const buckets = workspace.tables.filter((t) => t.bucket);
  const sizes = (name: string) => {
    const info = details?.tables.find((i) => i.name === name);
    return { count: info?.count, size: info?.size_bytes };
  };
  return (
    <>
      <div className="grid min-w-0 gap-0.5 border-b pb-1">
        <PageRow href={dataHash({ workspace: ws })} active={page === "workspace"} icon={<LayoutGrid aria-hidden="true" />} label="Overview" title="The workspace: its tables, relationships and views" />
        <PageRow
          href={dataHash({ workspace: ws, query: true })}
          active={page === "query" || page === "graph"}
          disabled={!tables}
          icon={<SquareTerminal aria-hidden="true" />}
          label="Query"
          title={tables ? "Read-only SQL over the workspace's tables, or over its relationships, drawn" : "Create a table first: a query reads the workspace's tables"}
        />
        <PageRow
          href={dataHash({ workspace: ws, diagram: true })}
          active={page === "diagram"}
          disabled={!tables}
          icon={<Shapes aria-hidden="true" />}
          label="Diagram"
          title={tables ? "Draw the workspace's tables, their table refs and its relationships" : "Create a table first: the diagram draws the workspace's tables"}
        />
      </div>
      <Group label="Tables" action={!own && <NewDialog workspace={ws} making="table" graphTables={graphTables} />}>
        {rows.map((t) => (
          <TableRow key={t.name} workspace={ws} table={t} active={page === "table" && t.name === loc.table} {...sizes(t.name)} />
        ))}
        {!rows.length && <NoRows>No tables yet</NoRows>}
      </Group>
      {(buckets.length > 0 || !own) && (
        <Group label="Buckets" action={!own && <NewDialog workspace={ws} making="bucket" graphTables={graphTables} />}>
          {buckets.map((t) => (
            <TableRow key={t.name} workspace={ws} table={t} active={page === "table" && t.name === loc.table} {...sizes(t.name)} />
          ))}
        </Group>
      )}
      {(workspace.edges.length > 0 || !own) && (
        <Group label="Relationships" action={!own && <NewDialog workspace={ws} making="edge" graphTables={graphTables} />}>
          {workspace.edges.map((e) => {
            const info = details?.edges.find((i) => i.name === e.name);
            return <EdgeRow key={e.name} workspace={ws} edge={e.name} active={page === "edge" && e.name === loc.edge} count={info?.count} size={info?.size_bytes} />;
          })}
        </Group>
      )}
      <ViewsGroup workspace={ws} loc={loc} own={own} />
    </>
  );
}

/** The workspace's dashboards, then its views; in one of the service's own, none while it has neither. */
function ViewsGroup({ workspace, loc, own }: { workspace: string; loc: DataLocation; own: boolean }) {
  const { views, dashboards, more } = useWorkspaceViews(workspace);
  if (own && !views?.length && !dashboards?.length) return null;
  return (
    <Group label="Views" action={!own && <NewViewMenu workspace={workspace} />}>
      {(dashboards ?? []).map((d) => (
        <Row
          key={`d/${d.name}`}
          href={dataHash({ workspace, dashboard: d.name })}
          active={loc.dashboard === d.name}
          icon={<LayoutDashboard aria-hidden="true" />}
          label={d.name}
          name={`${d.title} (${d.name})`}
          title={`Dashboard: ${d.title}, ${plural(d.items.length, "view")}`}
        />
      ))}
      {(views ?? []).map((v) => (
        <Row
          key={`v/${v.name}`}
          href={dataHash({ workspace, viewName: v.name })}
          active={loc.viewName === v.name}
          icon={<ViewIcon type={v.display.type} />}
          label={v.name}
          name={v.label ? `${v.label} (${v.name})` : v.name}
          title={`View${v.label ? `: ${v.label}` : ""}, a ${v.display.type} of ${v.source.kind === "sql" ? "SQL" : v.source.table}`}
        />
      ))}
      {more && <NoRows>The first 500 of each</NoRows>}
    </Group>
  );
}

/** A table's row: its icon says its kind (a table, one with a vector field, a bucket of files); ``count`` and ``size`` once its workspace is read whole. */
function TableRow(props: { workspace: string; table: TableEntry; active: boolean; label?: ReactNode; count?: number; size?: number }) {
  const t = props.table;
  const kind = t.bucket ? "A bucket of files" : t.vector ? "A table with a vector field" : "A table";
  const sized = props.count === undefined ? "" : `: ${fmtInt(props.count)} ${t.bucket ? "files" : "rows"}, ${fmtBytes(props.size ?? 0)} on disk`;
  return (
    <Row
      href={dataHash({ workspace: props.workspace, table: t.name })}
      active={props.active}
      icon={t.bucket ? <Files aria-hidden="true" /> : t.vector ? <Radar aria-hidden="true" /> : <Table2 aria-hidden="true" />}
      label={props.label ?? t.name}
      name={`${props.workspace}/${t.name}`}
      meta={props.count === undefined ? undefined : fmtInt(props.count)}
      title={`${kind}${sized}${t.kept ? `. Read-only here: kept by the service (${t.kept})` : ""}`}
    />
  );
}

function EdgeRow(props: { workspace: string; edge: string; active: boolean; count?: number; size?: number }) {
  return (
    <Row
      href={dataHash({ workspace: props.workspace, edge: props.edge })}
      active={props.active}
      icon={<Spline aria-hidden="true" />}
      label={props.edge}
      name={props.edge}
      meta={props.count === undefined ? undefined : fmtInt(props.count)}
      title={`Relationship: links rows of tables${props.count === undefined ? "" : `. ${fmtInt(props.count)} of them, ${fmtBytes(props.size ?? 0)} on disk`}`}
    />
  );
}

/** One of the workspace's pages: its name in the sans font (a table's is monospace); grayed out while it has nothing to show. */
function PageRow(props: { href: string; active: boolean; disabled?: boolean; icon: ReactNode; label: string; title: string }) {
  return (
    <NavRow href={props.href} title={props.title} active={props.active && !props.disabled} disabled={props.disabled}>
      {props.icon}
      <span className="truncate text-[13px]">{props.label}</span>
    </NavRow>
  );
}

/** A row of a list in the sidebar or the picker: a long name is cut to the row's width, ``name`` in full as its tooltip, so the count stays in view. */
function Row(props: { href: string; active: boolean; icon: ReactNode; label: ReactNode; name: string; meta?: ReactNode; title?: string }) {
  return (
    <NavRow href={props.href} title={props.title} active={props.active}>
      {props.icon}
      <span className="min-w-0 truncate font-mono text-[13px]" title={props.name}>
        {props.label}
      </span>
      {props.meta && <span className="ml-auto shrink-0 text-xs text-muted-foreground tabular-nums">{props.meta}</span>}
    </NavRow>
  );
}

/** Rows under a small heading, with an ``action`` (a +) at its end. */
function Group({ label, icon, action, children }: { label: string; icon?: ReactNode; action?: ReactNode; children?: ReactNode }) {
  return (
    <div role="group" aria-label={label} className="grid min-w-0 gap-0.5">
      <div className="flex h-7 items-center gap-1.5 pr-1 pl-2 text-xs font-medium text-muted-foreground">
        {icon}
        <span aria-hidden="true">{label}</span>
        {action && <span className="ml-auto">{action}</span>}
      </div>
      {children}
    </div>
  );
}
