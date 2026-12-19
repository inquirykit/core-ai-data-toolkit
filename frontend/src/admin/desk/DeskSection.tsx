// The Desk section: boards of files, the steps taken with them and a chat beside them. On the left the desks and, for the
// one that is open (#/desk/<id>), the chat about it; the rest is its board (Desk.tsx). Files dropped anywhere in /admin
// come here too (Drop.tsx).
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { PanelLeftClose, PanelLeftOpen, Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useApi } from "../../shared/api";
import { useHash } from "../../shared/browser";
import { errorText } from "../../shared/query";
import { readLocal, writeLocal } from "../../shared/storage";
import { DetailSkeleton } from "../layout";
import { deskFromHash, deskHash } from "./address";
import { Chat } from "./chat/Chat";
import { Desk } from "./Desk";
import { Desks, useNewDesk } from "./Desks";
import { loadDesk } from "./work/useSaved";

const STORED = "desk.column";

export function DeskSection() {
  const client = useApi();
  const id = useHash(deskFromHash);
  const [shut, setShut] = useState(() => readLocal<{ shut: boolean }>(STORED).shut ?? false);
  const toggle = () => {
    writeLocal(STORED, { shut: !shut });
    setShut(!shut);
  };
  // Loaded each time one is opened and not again while it is: the open desk is the newest there is.
  const desk = useQuery({ queryKey: ["desk", "open", id], queryFn: () => loadDesk(client, id!), enabled: id !== null, gcTime: 0, staleTime: Infinity, retry: false });

  const column = (chat?: React.ReactNode) =>
    shut ? (
      <div className="border-r p-1.5">
        <Button type="button" variant="ghost" size="icon-sm" aria-label="Show the desks and the chat" title="Show the desks and the chat" onClick={toggle}>
          <PanelLeftOpen aria-hidden="true" />
        </Button>
      </div>
    ) : (
      <aside className="flex w-72 shrink-0 flex-col border-r max-md:absolute max-md:inset-y-0 max-md:z-30 max-md:bg-background">
        <Desks open={id} />
        {chat}
        <div className="mt-auto border-t p-1.5">
          <Button type="button" variant="ghost" size="sm" className="text-muted-foreground" onClick={toggle}>
            <PanelLeftClose aria-hidden="true" /> Hide
          </Button>
        </div>
      </aside>
    );

  return (
    <div className="relative flex h-full min-h-[32rem]">
      {id && desk.data ? (
        <Desk key={desk.data.id} desk={desk.data} beside={(link, onLink) => column(<Chat link={link} onLink={onLink} />)} />
      ) : (
        <>
          {column()}
          <div className="min-w-0 flex-1 p-6">{id === null ? <Start /> : desk.error ? <Lost why={errorText(desk.error)} /> : <DetailSkeleton />}</div>
        </>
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
