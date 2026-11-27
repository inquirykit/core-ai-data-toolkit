// A relationship's links, its edges (DataEdgeType.tsx): a page at a time from GET /db/{ws}/_edges/{edge_type}, with
// its count, filtered and sorted by the server as a table's rows are (TableBrowser.tsx, DataFilters.tsx): a property
// by the list's operators, an end (from, to) by its table or row. Any other condition is the SQL query's, which the
// page links to. An edge's ends link to the Graph query, drawn there with their neighbors.
import { useMemo, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { SquareTerminal } from "lucide-react";
import { buttonVariants } from "@/components/ui/button";
import { queryString, useApi } from "../../../shared/api";
import { errorText } from "../../../shared/query";
import { Notice, Segmented } from "../../../shared/components";
import { countQuery, dataHash, listQuery, nextSort, type ListQuery, type Sort } from "../data";
import { FilterChips, FilterForm } from "../DataFilters";
import { edgeColumns } from "./edges";
import { EdgeEnd, RowsGrid } from "../DataRows";
import { PAGE_SIZES, Pager, useCursorPages } from "../../layout";

export function EdgeRows(props: { workspace: string; type: string }) {
  const client = useApi();
  const { workspace, type } = props;
  const [filters, setFilters] = useState<ListQuery["filters"]>([]);
  const [sort, setSort] = useState<Sort | null>(null);
  const [limit, setLimit] = useState(25);
  const pages = useCursorPages(type);
  const query: ListQuery = useMemo(() => ({ filters, sort, limit, cursor: pages.cursor }), [filters, sort, limit, pages.cursor]);
  const result = useQuery({
    queryKey: ["db", "edges", workspace, type, "page", query],
    queryFn: ({ signal }) => {
      const path = { workspace, edge_type: type };
      return Promise.all([
        client.get("/db/{workspace}/_edges/{edge_type}", { params: { path, query: listQuery(query) }, signal }),
        // The count takes the list's filters, which its schema cannot name: they go in as the query string.
        client.get("/db/{workspace}/_edges/{edge_type}/_count", { params: { path }, querySerializer: () => queryString(countQuery(query)), signal }),
      ]);
    },
  });
  const [page, count] = result.data ? [result.data[0], result.data[1].count] : [null, null];
  const rows = page?.edges ?? null;
  const columns = useMemo(() => edgeColumns(rows ?? []), [rows]);
  const error = errorText(result.error);
  const firstPage = pages.first;

  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <FilterForm
          columns={columns}
          onAdd={(field, value) => {
            setFilters((f) => [...f, [field, value]]);
            firstPage();
          }}
        />
        <a
          className={buttonVariants({ variant: "outline", size: "sm" })}
          href={dataHash({ workspace, query: true, queryEdge: type })}
          title="Open the SQL query with these relationships, for a condition the filters cannot say (OR, LIKE, a nested property)"
        >
          <SquareTerminal className="text-query-sql" aria-hidden="true" />
          SQL query
        </a>
        <Segmented
          label="Rows per page"
          size="sm"
          className="ml-auto"
          options={PAGE_SIZES}
          value={String(limit)}
          onChange={(v) => {
            setLimit(Number(v));
            firstPage();
          }}
        />
      </div>
      <p className="text-xs text-muted-foreground">
        Filter <Code>from</Code> or <Code>to</Code> by a table (<Code>companies</Code>) or a row (<Code>people/ann</Code>), and a property by its value (
        <Code>role = CTO</Code>, <Code>since ≥ 2020</Code>).
      </p>
      <FilterChips
        filters={filters}
        onChange={(f) => {
          setFilters(f);
          firstPage();
        }}
      />
      {error && <Notice notice={{ text: error, kind: "error" }} />}
      <RowsGrid
        columns={columns}
        rows={rows}
        rowKey={(edge) => `${edge.from}|${edge.to}`}
        sort={sort}
        onSort={(c) => {
          setSort((s) => nextSort(s, c));
          firstPage();
        }}
        cell={(column, edge) =>
          (column === "from" || column === "to") && typeof edge[column] === "string" ? <EdgeEnd workspace={workspace} end={edge[column] as string} /> : undefined
        }
        loading={result.isFetching}
        empty={filters.length ? "None match these filters" : "None yet"}
      />
      <Pager
        start={pages.index * limit}
        shown={rows?.length ?? 0}
        count={count}
        hasPrevious={pages.hasPrevious}
        hasNext={Boolean(page?.next)}
        loading={result.isFetching}
        onPrevious={pages.previous}
        onNext={() => pages.next(page?.next ?? undefined)}
      />
    </>
  );
}

function Code({ children }: { children: ReactNode }) {
  return <code className="font-mono text-[11px] whitespace-nowrap text-foreground">{children}</code>;
}
