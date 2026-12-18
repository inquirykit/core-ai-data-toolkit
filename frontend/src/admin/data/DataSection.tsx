import { Suspense, type ReactNode } from "react";
import { Database, Network, Shapes, Spline, SquareTerminal } from "lucide-react";
import { useApi } from "../../shared/api";
import { lazyPart, useHash } from "../../shared/browser";
import { errorText } from "../../shared/query";
import { EmptyCard } from "../../shared/components";
import { isOwn, locationFromHash, pageOf, type DataPage, type Workspace } from "./data";
import { DashboardPage } from "./views/DataDashboard";
import { EdgeTypeBrowser } from "./graph/DataEdgeType";
import { WorkspaceCard } from "./DataWorkspace";
import { DataSidebar } from "./DataSidebar";
import { usePins } from "./DataPins";
import { QueryPanel } from "./query/DataQuery";
import { ViewPage } from "./views/DataViews";
import { TableBrowser } from "./tables/TableBrowser";
// Lazy, as the workflow canvas is: React Flow loads only when a diagram is opened.
const WorkspaceDiagram = lazyPart(() => import("./diagram/DataDiagram").then((m) => ({ default: m.WorkspaceDiagram })));
import { DetailSkeleton, MasterDetail } from "../layout";

/**
 * /admin#/data: the open workspace's pages and contents on the left (DataSidebar.tsx), under a switcher that opens
 * any other, the service's own (evals, jobs...) too, read-only here; the chosen page of it on the right. Rows go through the same /db routes clients use; the admin key is accepted there too.
 */
export function DataSection() {
  const client = useApi();
  const loc = useHash(locationFromHash);
  // The page holds the admin key, which ?all=true needs: the service's own come too. The list names every
  // workspace's tables and edge types; the open workspace is read whole, with their counts, sizes and schemas.
  const query = client.useQuery("get", "/db", { params: { query: { all: true } } });
  const all = query.data?.workspaces ?? null;
  // A workspace past the list's first page is opened by its name all the same.
  const known = Boolean(loc.workspace && (all?.some((w) => w.name === loc.workspace) || query.data?.next));
  const opened = client.useQuery("get", "/db/{workspace}", { params: { path: { workspace: loc.workspace ?? "" } } }, { enabled: known });
  // The workspace the location names, never the one before it, which the query shows until the new one arrives.
  const current = known && opened.data && opened.data.name === loc.workspace ? opened.data : null;
  const error = errorText(query.error);
  // The Refresh of the list: a write invalidates what it changed (WORKSPACE_CHANGED) instead.
  const reload = async () => {
    await Promise.all([query.refetch(), known && opened.refetch()]);
  };
  const pins = usePins();

  const workspaces = all?.filter((w) => !isOwn(w)).length ?? 0;
  // Each page of a workspace (pageOf says which a location is): keyed by DataPage, so tsc fails on one left out.
  const pages: Record<Exclude<DataPage, "workspaces">, (w: Workspace) => ReactNode> = {
    workspace: (w) => <WorkspaceCard key={w.name} workspace={w} pins={pins} />,
    table: (w) => (
      <TableBrowser
        key={`${w.name}/${loc.table}?${loc.filter?.join("=") ?? ""}`}
        workspace={w}
        table={loc.table!}
        view={loc.view ?? "rows"}
        row={loc.row}
        filter={loc.filter}
        pins={pins}
      />
    ),
    edge: (w) =>
      w.edges.some((e) => e.name === loc.edge) ? (
        <EdgeTypeBrowser key={`${w.name}/_edges/${loc.edge}`} workspace={w} type={loc.edge!} />
      ) : (
        <EmptyCard icon={Spline} title={`No relationship named ${loc.edge} in ${w.name}`} body="It may have been dropped. Create one on the workspace's page (New, Relationship)." />
      ),
    query: (w) =>
      w.tables.length ? (
        <QueryPanel key={`${w.name}/sql`} workspace={w} kind="sql" startTable={loc.startTable} startEdge={loc.startEdge} />
      ) : (
        <EmptyCard icon={SquareTerminal} title={`No tables in ${w.name} yet`} body="SQL query reads the workspace's tables. Create one on the Overview, or let a client's first write make it." />
      ),
    graph: (w) =>
      w.tables.some((t) => t.graph) ? (
        <QueryPanel key={`${w.name}/graph`} workspace={w} kind="graph" startTable={loc.startTable} startEdge={loc.startEdge} startNode={loc.startNode} />
      ) : (
        <EmptyCard icon={Network} title={`No tables for relationships in ${w.name}`} body="Graph query reads tables that relationships can join. Create one on the workspace's page (New, Table), then link its rows with relationships." />
      ),
    diagram: (w) =>
      w.tables.length ? (
        <Suspense fallback={<DetailSkeleton />}>
          <WorkspaceDiagram key={`${w.name}/diagram`} workspace={w} />
        </Suspense>
      ) : (
        <EmptyCard icon={Shapes} title={`No tables in ${w.name} yet`} body="The diagram draws the workspace's tables and what joins them. Create one on the Overview, or let a client's first write make it." />
      ),
    view: (w) => <ViewPage key={`${w.name}/_views/${loc.viewName}`} workspace={w} name={loc.viewName!} values={loc.values ?? {}} />,
    dashboard: (w) => <DashboardPage key={`${w.name}/_dashboards/${loc.dashboard}`} workspace={w} name={loc.dashboard!} values={loc.values ?? {}} />,
  };
  const page = pageOf(loc);
  const workspacePage = (w: Workspace) => (page === "workspaces" ? null : pages[page](w));
  return (
    <MasterDetail
      list={<DataSidebar all={all} more={Boolean(query.data?.next)} current={current} loc={loc} pins={pins} error={error} reload={reload} />}
    >
      {!all ? (
        <DetailSkeleton />
      ) : loc.workspace && !known ? (
        <EmptyCard icon={Database} title={`No workspace named ${loc.workspace}`} body="It may have been deleted. Pick one on the left." />
      ) : loc.workspace && !current ? (
        opened.error ? (
          <EmptyCard icon={Database} title={`${loc.workspace} could not be read`} body={errorText(opened.error)} />
        ) : (
          <DetailSkeleton />
        )
      ) : current ? (
        workspacePage(current)
      ) : (
        <EmptyCard
          icon={Database}
          title={workspaces ? "Pick a workspace" : "No workspaces yet"}
          body={
            workspaces
              ? "Its tables and their rows show here."
              : "Create one on the left, then its tables. Clients write rows to /db/<workspace>/<table>; a table also appears on its first write."
          }
        />
      )}
    </MasterDetail>
  );
}
