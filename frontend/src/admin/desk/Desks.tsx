// The desks, the last changed first, at the top of the section's left column: one is opened by its link, made with the
// button, and deleted with its files kept in this browser (what was sent stays where it went).
import { Plus, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { ConfirmButton } from "../../shared/components";
import { fmtAgo } from "../../shared/format";
import { errorText } from "../../shared/query";
import { NavRow } from "../layout";
import { datedTitle, deskHash } from "./address";
import { dropDesk } from "./bytes";
import { DESKS } from "./work/useSaved";

const PAGE = 50;

export function useNewDesk() {
  const client = useApi();
  return useAction(
    async () => {
      const desk = await client.post("/desks", { body: { title: datedTitle(), nodes: [], chat: { conversation: null, model: "" } } });
      location.hash = deskHash(desk.id);
    },
    { invalidates: [DESKS], failed: "The desk could not be made" },
  );
}

export function Desks({ open }: { open: string | null }) {
  const client = useApi();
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
  const desks = pages.data?.pages.flatMap((p) => p.desks) ?? [];
  return (
    <section aria-label="Desks" className="flex max-h-[45%] min-h-32 flex-col">
      <h2 className="flex items-center justify-between px-3 pt-2.5 pb-1 text-xs font-medium text-muted-foreground">
        Desks
        <Button type="button" variant="ghost" size="icon-sm" aria-label="New desk" title="New desk" disabled={make.busy} onClick={() => void make.run()}>
          <Plus aria-hidden="true" />
        </Button>
      </h2>
      <div className="grid min-h-0 content-start gap-0.5 overflow-y-auto px-2 pb-2">
        {desks.map((d) => (
          <div key={d.id} className="group/desk relative">
            <NavRow href={deskHash(d.id)} active={d.id === open} title={d.title} className="w-full">
              <span className={cn("size-1.5 shrink-0 rounded-full", d.id === open ? "bg-primary" : "bg-axis")} aria-hidden="true" />
              <span className="truncate">{d.title}</span>
              <span className="ml-auto shrink-0 text-xs text-muted-foreground tabular-nums group-focus-within/desk:opacity-0 group-hover/desk:opacity-0">{fmtAgo(d.updated)}</span>
            </NavRow>
            <span className="absolute top-1/2 right-1 -translate-y-1/2 opacity-0 group-focus-within/desk:opacity-100 group-hover/desk:opacity-100">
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
        ))}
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
