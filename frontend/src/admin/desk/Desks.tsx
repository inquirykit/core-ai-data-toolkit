// The desks, the last changed first, at the top of the section's left column: one is opened by its link, made with the
// button, renamed in its row, and deleted with its files kept in this browser (what was sent stays where it went).
import { useState, type RefObject } from "react";
import { useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { Pencil, Plus, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { useAction } from "../../shared/action";
import { useApi, type Schemas } from "../../shared/api";
import { ConfirmButton } from "../../shared/components";
import { fmtAgo } from "../../shared/format";
import { errorText } from "../../shared/query";
import { NavRow } from "../layout";
import { deskHash } from "./address";
import { dropDesk } from "./bytes";
import type { Naming } from "./Desk";
import { DESKS, useNewDesk } from "./new-desk";
import { TitleField } from "./title";
import { renameDesk } from "./work/useSaved";

const PAGE = 50;

export function Desks({ open, naming }: { open: string | null; naming: RefObject<Naming | null> }) {
  const client = useApi();
  const queries = useQueryClient();
  const pages = client.useInfiniteQuery(
    "get",
    "/desks",
    { params: { query: { limit: PAGE } } },
    // null leaves the first page's cursor out; undefined would send the library's own first page, 0.
    { pageParamName: "cursor", initialPageParam: null, getNextPageParam: (last) => last.next ?? undefined },
  );
  const make = useNewDesk();
  const remove = useAction(
    async (id: string) => {
      await client.delete("/desks/{id}", { params: { path: { id } } });
      await dropDesk(id).catch(() => undefined);
      if (id === open) location.hash = deskHash(null);
    },
    { invalidates: [DESKS], failed: "The desk could not be deleted" },
  );
  const [renaming, setRenaming] = useState<string | null>(null);
  const rename = useAction((id: string, title: string) => renameDesk(client, id, title), { invalidates: [DESKS], failed: "The desk could not be renamed" });
  const keepTitle = (id: string, title: string) => {
    if (id !== open || !naming.current) return void rename.run(id, title);
    naming.current(title);
    // The open desk is saved in a moment, and the list read again then: until that, the row says the new name already.
    queries.setQueriesData<InfiniteData<Schemas["DeskList"]>>(
      { queryKey: DESKS },
      (d) => d && { ...d, pages: d.pages.map((p) => ({ ...p, desks: p.desks.map((x) => (x.id === id ? { ...x, title } : x)) })) },
    );
  };
  const desks = pages.data?.pages.flatMap((p) => p.desks) ?? [];
  return (
    <section aria-label="Desks" className="flex max-h-[45%] min-h-32 flex-col">
      <h2 className="flex items-center justify-between px-3 pt-2.5 pb-1 text-xs font-medium text-muted-foreground">
        Desks
        <Button type="button" variant="ghost" size="icon-sm" aria-label="New desk" title="New desk" disabled={make.busy} onClick={() => void make.run()}>
          <Plus aria-hidden="true" />
        </Button>
      </h2>
      <div className="grid min-h-0 grid-cols-[minmax(0,1fr)] content-start gap-0.5 overflow-y-auto px-2 pb-2">
        {desks.map((d) =>
          d.id === renaming ? (
            <TitleField key={d.id} title={d.title} className="h-8" onKeep={(title) => keepTitle(d.id, title)} onDone={() => setRenaming(null)} />
          ) : (
            <div key={d.id} className="group/desk relative">
              <NavRow href={deskHash(d.id)} active={d.id === open} title={d.title} className="w-full group-focus-within/desk:pr-18 group-hover/desk:pr-18">
                <span className={cn("size-1.5 shrink-0 rounded-full", d.id === open ? "bg-primary" : "bg-axis")} aria-hidden="true" />
                <span className="truncate">{d.title}</span>
                <span className="ml-auto shrink-0 text-xs text-muted-foreground tabular-nums group-focus-within/desk:hidden group-hover/desk:hidden">{fmtAgo(d.updated)}</span>
              </NavRow>
              <span className="absolute top-1/2 right-1 flex -translate-y-1/2 items-center opacity-0 group-focus-within/desk:opacity-100 group-hover/desk:opacity-100">
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  className="text-muted-foreground hover:text-foreground"
                  title={`Rename ${d.title}`}
                  aria-label={`Rename ${d.title}`}
                  disabled={rename.running?.[0] === d.id}
                  onClick={() => setRenaming(d.id)}
                >
                  <Pencil aria-hidden="true" />
                </Button>
                <ConfirmButton
                  title={`Delete ${d.title}?`}
                  body="Its cards go, and its files kept in this browser. What was sent to a bucket or a table stays there."
                  label={`Delete ${d.title}`}
                  action="Delete"
                  icon={<Trash2 aria-hidden="true" />}
                  iconOnly
                  busy={remove.running?.[0] === d.id}
                  onConfirm={() => void remove.run(d.id)}
                />
              </span>
            </div>
          ),
        )}
        {!desks.length && <p className="px-1 text-xs text-muted-foreground">{pages.isLoading ? "Reading the desks…" : pages.error ? errorText(pages.error) : "None yet."}</p>}
        {pages.hasNextPage && (
          <Button type="button" variant="ghost" size="sm" disabled={pages.isFetchingNextPage} onClick={() => void pages.fetchNextPage()}>
            Show more
          </Button>
        )}
      </div>
    </section>
  );
}
