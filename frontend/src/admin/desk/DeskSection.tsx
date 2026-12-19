// The Desk section: boards of files, the steps taken with them and a chat beside them. On the left the desks and, for the
// one that is open (#/desk/<id>), the chat about it; the rest is its board (Desk.tsx). Files dropped anywhere in /admin
// come here too (Drop.tsx).
import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { PanelLeftClose, PanelLeftOpen, Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { useApi } from "../../shared/api";
import { useHash } from "../../shared/browser";
import { errorText } from "../../shared/query";
import { readLocal, writeLocal } from "../../shared/storage";
import { DetailSkeleton } from "../layout";
import { deskFromHash, deskHash } from "./address";
import { Desk, type Naming } from "./Desk";
import { Desks } from "./Desks";
import { useNewDesk } from "./new-desk";
import { forgetGone } from "./work/forget";
import { loadDesk, openDesk } from "./work/useSaved";

const STORED = "desk.column";

export function DeskSection() {
  const client = useApi();
  const id = useHash(deskFromHash);
  const [shut, setShut] = useState(() => readLocal<{ shut: boolean }>(STORED).shut ?? false);
  const toggle = () => {
    writeLocal(STORED, { shut: !shut });
    setShut(!shut);
  };
  // Loaded each time one is opened and not again while it is: the open desk is the newest there is. Nothing stands in for
  // it while it loads: a desk opened again would start from what it was the last time, and stay so.
  const desk = useQuery({
    queryKey: openDesk(id),
    queryFn: () => loadDesk(client, id!),
    enabled: id !== null,
    gcTime: 0,
    staleTime: Infinity,
    retry: false,
    placeholderData: undefined,
  });

  // Under the desks, where the open desk draws its chat: the column stays as it is from one desk to the next.
  const [chatAt, setChatAt] = useState<HTMLElement | null>(null);
  const naming = useRef<Naming | null>(null);
  useEffect(() => void forgetGone(client).catch(() => undefined), [client]);

  return (
    <div className="relative flex h-full min-h-[32rem]">
      {shut && (
        <div className="border-r p-1.5">
          <Button type="button" variant="ghost" size="icon-sm" aria-label="Show the desks and the chat" title="Show the desks and the chat" onClick={toggle}>
            <PanelLeftOpen aria-hidden="true" />
          </Button>
        </div>
      )}
      {/* Hidden rather than gone: a reply may be on its way. */}
      <aside className={cn("flex w-72 shrink-0 flex-col border-r max-md:absolute max-md:inset-y-0 max-md:z-30 max-md:bg-background", shut && "hidden")}>
        <Desks open={id} naming={naming} />
        <div ref={setChatAt} className="contents" />
        <div className="mt-auto border-t p-1.5">
          <Button type="button" variant="ghost" size="sm" className="text-muted-foreground" onClick={toggle}>
            <PanelLeftClose aria-hidden="true" /> Hide
          </Button>
        </div>
      </aside>
      {id && desk.data ? (
        <Desk key={desk.data.id} desk={desk.data} chatAt={chatAt} naming={naming} />
      ) : (
        <div className="min-w-0 flex-1 p-6">{id === null ? <Start /> : desk.error ? <Lost why={errorText(desk.error)} /> : <DetailSkeleton />}</div>
      )}
    </div>
  );
}

function Start() {
  const make = useNewDesk();
  return (
    <div className="grid h-full place-content-center justify-items-center gap-3 text-center">
      <p className="text-lg font-semibold">Drop files anywhere to start a desk</p>
      <p className="max-w-md text-sm text-muted-foreground">
        A desk is a board you work on files with: make versions of them, read, transcribe or ask about them, and send what you want to keep to a bucket or a table.
      </p>
      <Button type="button" disabled={make.busy} onClick={() => void make.run()}>
        <Plus aria-hidden="true" /> New desk
      </Button>
    </div>
  );
}

const Lost = ({ why }: { why: string }) => (
  <p className="text-sm text-muted-foreground">
    The desk could not be opened: {why}.{" "}
    <a href={deskHash(null)} className="text-primary hover:underline">
      See the others
    </a>
  </p>
);
