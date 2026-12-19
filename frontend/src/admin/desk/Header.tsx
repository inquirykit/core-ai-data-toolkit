// Over the board: the desk's name, typed anew in place, how many cards it has and whether it is saved; and sending what
// is to go, with what happens around it (the workflows that start after, where photos were taken) beside the button.
import { useState } from "react";
import { ChevronDown, Pencil, Send, Settings2, Square } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { fmtBytes, fmtInt, plural } from "../../shared/format";
import { deskHash } from "./address";
import { TargetMenu } from "./board/menus";
import { useDesk } from "./context";
import { AfterUpload } from "./panel/after";
import { LeaveOutWhere } from "./panel/sizes";
import { Suggested } from "./panel/suggested";
import { placeLabel, suggestedFor } from "./route/rules";
import { placeless, sendable, senders } from "./send/senders";
import { sentSize } from "./shrink/targets";
import { TitleField } from "./title";
import type { Saved, SaveState } from "./work/useSaved";

const SAVED: Partial<Record<SaveState, string>> = { saved: "Saved", saving: "Saving…" };

interface Props {
  saved: Saved;
  /** Why the buckets could not be read: until they are, the desk cannot be saved either. */
  readError: string | null;
  onReadAgain(): void;
  onSend(): void;
  onStop(): void;
}

export function Header({ saved, readError, onReadAgain, onSend, onStop }: Props) {
  const { session, plan, shrunk, sending } = useDesk();
  const cards = session.files.length + session.texts.length;
  const going = senders(session).filter((d) => sendable(session, plan, d));
  const places = plan.places.filter((p) => going.some((d) => plan.routes.get(d.id)?.place === p.id));
  // A file is sent as its card shows it, so not before that is there.
  const waiting = going.some((d) => !d.ready || shrunk.get(d.id)?.state === "working");
  const bytes = going.reduce((n, d) => n + sentSize(d, shrunk.get(d.id)), 0);
  return (
    <header className="flex h-12 shrink-0 items-center gap-3 border-b px-3">
      <nav aria-label="Where you are" className="flex min-w-0 items-center gap-1.5 text-sm">
        <a href={deskHash(null)} className="text-muted-foreground hover:text-foreground">
          Desks
        </a>
        <span className="text-muted-foreground">/</span>
        <Title />
      </nav>
      <span className="shrink-0 text-xs text-muted-foreground tabular-nums" role="status">
        {plural(cards, "card")}
        {saved.state !== "waiting" && " · "}
        {saved.state === "failed" ? (
          <button type="button" className="text-critical-text hover:underline" onClick={saved.retry}>
            Not saved: try again
          </button>
        ) : saved.state === "changed" ? (
          <span className="text-foreground">
            Changed in another tab or browser.{" "}
            <button type="button" className="text-primary hover:underline" onClick={saved.openOther}>
              Open that one
            </button>{" "}
            or{" "}
            <button type="button" className="text-primary hover:underline" onClick={saved.keepThis}>
              keep this one
            </button>
          </span>
        ) : (
          SAVED[saved.state]
        )}
      </span>
      {readError && saved.state === "waiting" && (
        <span className="flex min-w-0 gap-1 text-xs text-critical-text" title={readError}>
          <span className="truncate">Not saved: the buckets could not be read.</span>
          <button type="button" className="shrink-0 hover:underline" onClick={onReadAgain}>
            Try again
          </button>
        </span>
      )}
      <div className="ml-auto flex shrink-0 items-center gap-1.5">
        <Placeless />
        <Popover>
          <PopoverTrigger asChild>
            <Button type="button" variant="ghost" size="icon-sm" aria-label="What sending does" title="What sending does">
              <Settings2 aria-hidden="true" />
            </Button>
          </PopoverTrigger>
          <PopoverContent align="end" className="grid max-h-[70vh] w-80 gap-4 overflow-y-auto text-sm">
            {places.length ? (
              places.map((p) => (
                <div key={p.id} className="grid gap-2">
                  <span className="font-medium">
                    {placeLabel(p)}{" "}
                    <span className="font-normal text-muted-foreground">{plural(going.filter((d) => plan.routes.get(d.id)?.place === p.id).length, "card")}</span>
                  </span>
                  {p.kind === "bucket" && <AfterUpload place={p} />}
                </div>
              ))
            ) : (
              <p className="text-muted-foreground">No card is waiting to go anywhere.</p>
            )}
            <LeaveOutWhere items={going} />
          </PopoverContent>
        </Popover>
        {sending ? (
          <Button type="button" variant="outline" size="sm" onClick={onStop}>
            <Square aria-hidden="true" /> Stop sending
          </Button>
        ) : (
          <Button type="button" size="sm" disabled={!going.length || waiting} title={waiting ? "A card is still being made ready" : undefined} onClick={onSend}>
            <Send aria-hidden="true" /> {going.length ? `Send ${plural(going.length, "card")} (${fmtBytes(bytes)})` : "Nothing to send"}
          </Button>
        )}
      </div>
    </header>
  );
}

/** How many cards go nowhere: the places suggested for them, or one for them all. */
function Placeless() {
  const { session, plan, sending } = useDesk();
  const [open, setOpen] = useState(false);
  const ids = placeless(session, plan);
  const some = suggestedFor(plan, ids).size > 0;
  // Open, it stays until it is closed, though the last of them got its target: what has the focus does not go away.
  if (!ids.length && !open) return null;
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button type="button" variant="ghost" size="sm" className="font-normal text-muted-foreground" title="They are not sent until they have one">
          {fmtInt(ids.length)} without a target
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="grid max-h-[70vh] w-80 gap-4 overflow-y-auto text-sm">
        <p className="text-muted-foreground">
          {!ids.length ? "Every card has a target." : `${plural(ids.length, "card")} will not be sent without a target${some ? "" : `. No bucket or table fits ${ids.length > 1 ? "them" : "it"} well enough to suggest`}.`}
        </p>
        <Suggested ids={ids} />
        <TargetMenu
          ids={ids}
          trigger={
            <Button type="button" variant="outline" size="sm" disabled={sending || !ids.length} className="w-full justify-between font-normal">
              {ids.length !== 1 ? "Choose one target for them all" : "Choose its target"}
              <ChevronDown aria-hidden="true" />
            </Button>
          }
        />
      </PopoverContent>
    </Popover>
  );
}

function Title() {
  const { session, dispatch } = useDesk();
  const [typing, setTyping] = useState(false);
  if (typing) {
    return <TitleField title={session.title} className="w-72 font-medium" onKeep={(title) => dispatch({ type: "title", title })} onDone={() => setTyping(false)} />;
  }
  return (
    <button type="button" title="Rename the desk" className="group flex min-w-0 items-center gap-1.5 rounded px-1 py-0.5 font-medium hover:bg-muted" onClick={() => setTyping(true)}>
      <span className="max-w-72 truncate">{session.title}</span>
      <Pencil className="size-3 shrink-0 text-muted-foreground group-hover:text-foreground" aria-hidden="true" />
    </button>
  );
}
