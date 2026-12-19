// The dialog that makes a bucket from the board: its workspace and its name, said in full ("crm / scans") beside the
// buckets that workspace has, since two workspaces may each have a bucket of the same name. Confirmed, the bucket is
// made at once, empty, and the files it was opened for are set to go there; they go up when the admin sends them. A name a
// bucket of the workspace has already puts the files in that one; a table's is refused.
import { useState, type FormEvent } from "react";
import { FolderPlus, Loader2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { cn } from "@/lib/utils";
import { useAction, type Action } from "../../../shared/action";
import { useApi } from "../../../shared/api";
import { homeWorkspace, nameBucket, suggestName, type Place } from "../route/rules";
import { FIELD } from "../parts";
import { useDesk, type Ask } from "../context";

/** What making a bucket changes: the workspaces' listings, which the board and the Data pages read. */
const MADE = [["get", "/db"], ["get", "/db/{workspace}"]] as const;

export function NewBucketDialog({ ask, onClose }: { ask: Ask | null; onClose(): void }) {
  const client = useApi();
  const { dispatch } = useDesk();
  // Made, then the files put in it once the board's listing has it: a card never names a place the desk cannot show.
  const make = useAction(
    async (p: Place, ids: string[]) => {
      await client.post("/db/{workspace}", { params: { path: { workspace: p.workspace } }, body: { name: p.name, bucket: true } });
      return { p, ids };
    },
    { notice: true, invalidates: MADE },
  );
  const close = () => {
    make.clear();
    onClose();
  };
  const submit = async (p: Place, ids: string[]) => {
    if (await make.run(p, ids)) {
      if (ids.length) dispatch({ type: "choose", ids, place: p.id });
      close();
    }
  };
  return (
    <Dialog open={ask !== null} onOpenChange={(open) => !open && !make.busy && close()}>
      <DialogContent
        showCloseButton={false}
        className="gap-5 sm:max-w-md"
      >
        {ask && <Form ask={ask} make={make} onMake={submit} onCancel={close} />}
      </DialogContent>
    </Dialog>
  );
}

interface FormProps {
  ask: Ask;
  make: Action<[Place, string[]], unknown>;
  onMake(p: Place, ids: string[]): void;
  onCancel(): void;
}

function Form({ ask, make, onMake, onCancel }: FormProps) {
  const { known, session, dispatch } = useDesk();
  const { ids } = ask;
  const files = session.files.filter((d) => ids.includes(d.id));
  const [workspace, setWorkspace] = useState(homeWorkspace({ ...known, here: files.find((d) => d.here)?.here ?? known.here }));
  const [typed, setTyped] = useState<string | null>(null);
  const groups = files.map((d) => d.group);
  const name = typed ?? suggestName(known, workspace, groups);
  const naming = nameBucket(known, workspace, name);
  const workspaces = known.workspaces.map((w) => w.name);
  if (!workspaces.includes(workspace)) workspaces.unshift(workspace);
  const buckets = known.workspaces.find((w) => w.name === workspace)?.tables.filter((t) => t.bucket && !t.kept).map((t) => t.name) ?? [];
  const them = ids.length === 1 ? "the file goes" : `the ${ids.length} files go`;
  // A bucket there already, with no files to put in it: nothing would change.
  const idle = "use" in naming && !ids.length;

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if ("make" in naming) onMake(naming.make, ids);
    else if ("use" in naming && !idle) {
      dispatch({ type: "choose", ids, place: naming.use.id });
      onCancel();
    }
  };
  return (
    <form className="grid gap-5" onSubmit={submit}>
      <DialogHeader className="gap-1.5">
        <DialogTitle className="flex items-center gap-2">
          <FolderPlus className="size-5 text-muted-foreground" aria-hidden="true" />
          New bucket
        </DialogTitle>
        <DialogDescription className="text-muted-foreground">
          A bucket keeps files as they are. It is made now, empty; {ids.length ? `${them} up into it` : "files go up into it"} when you send.
        </DialogDescription>
      </DialogHeader>
      <fieldset className="grid gap-3" disabled={make.busy}>
        <div className="grid gap-1">
          <label className="grid gap-1">
            <span className="text-xs font-medium text-muted-foreground">Workspace</span>
            <select className={FIELD} value={workspace} onChange={(e) => setWorkspace(e.target.value)}>
              {workspaces.map((w) => (
                <option key={w} value={w}>
                  {w}
                </option>
              ))}
            </select>
          </label>
          <span className="text-[11px] text-muted-foreground">{buckets.length ? `Buckets in ${workspace}: ${buckets.join(", ")}` : `No bucket in ${workspace} yet`}</span>
        </div>
        <label className="grid gap-1">
          <span className="text-xs font-medium text-muted-foreground">Name</span>
          <input
            className={cn(FIELD, "font-mono")}
            value={name}
            autoFocus
            autoComplete="off"
            spellCheck={false}
            aria-invalid={"refused" in naming}
            onFocus={(e) => e.currentTarget.select()}
            onChange={(e) => {
              make.clear();
              setTyped(e.target.value);
            }}
          />
        </label>
      </fieldset>
      <div className="grid gap-1.5 rounded-lg bg-muted/40 p-3 ring-1 ring-border">
        <span className="flex min-w-0 items-center gap-2 text-base font-semibold">
          <span className="truncate font-mono">
            <span className="text-muted-foreground">{workspace} / </span>
            {name.trim() || "…"}
          </span>
        </span>
        <p className={cn("text-xs", "refused" in naming || make.notice.text ? "text-critical-text" : "use" in naming ? "text-foreground" : "text-muted-foreground")} role="status">
          {make.notice.text
            ? `Not made: ${make.notice.text}`
            : "refused" in naming
              ? naming.refused
              : "use" in naming
                ? `${workspace} has a bucket called ${naming.use.name} already: ${idle ? "choose another name" : `${them} in it, and nothing new is made`}`
                : ids.length
                  ? `A new bucket: ${them} in it`
                  : "A new bucket, to send files to"}
        </p>
      </div>
      <DialogFooter>
        <Button type="button" variant="ghost" disabled={make.busy} onClick={onCancel}>
          Cancel
        </Button>
        <Button type="submit" disabled={"refused" in naming || idle || make.busy}>
          {make.busy && <Loader2 className="animate-spin" aria-hidden="true" />}
          {"use" in naming ? `Use ${workspace} / ${naming.use.name}` : make.busy ? "Making it…" : "Make the bucket"}
        </Button>
      </DialogFooter>
    </form>
  );
}
