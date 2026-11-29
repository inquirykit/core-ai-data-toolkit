// The dialog that makes a bucket from the board: its workspace and its name, said in full ("crm / scans") beside the
// buckets that workspace has, since two workspaces may each have a bucket of the same name. Confirmed, the bucket is
// made at once, empty, and the files it was opened for are put in it; they go up when the admin uploads. A name a
// bucket of the workspace has already puts the files in that one; a table's is refused. It also names the new bucket
// the rules would make on Upload (uploads), which is then made at once like any other.
import { useState, type FormEvent } from "react";
import { FolderPlus, Loader2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { cn } from "@/lib/utils";
import { useAction, type Action } from "../../../shared/action";
import { useApi } from "../../../shared/api";
import { homeWorkspace, nameBucket, suggestName, type Place } from "../route/rules";
import { BOX_COLOR, WorkspaceTag } from "./cards";
import { FIELD } from "./parts";
import { useUpload } from "./context";

/** What the dialog is asked: the files to put in the bucket, and the rules' new bucket it names (``from``). */
export interface Ask {
  ids: string[];
  from?: Place;
}

/** A key pressed in a dialog is the dialog's: the board's own keys (Escape) leave it alone. */
export const inDialog = (e: Event) => e.target instanceof Element && e.target.closest("[data-slot=dialog-content]") !== null;

/** What making a bucket changes: the workspaces' listings, which the board and the Data pages read. */
const MADE = [["get", "/db"], ["get", "/db/{workspace}"]] as const;

export function NewBucketDialog({ ask, onClose }: { ask: Ask | null; onClose(): void }) {
  const client = useApi();
  const { dispatch } = useUpload();
  // Made, then the files put in it once the board's listing has it: a file never sits in a box the board cannot show.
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
      dispatch({ type: "made", place: p.id, ids });
      close();
    }
  };
  return (
    <Dialog open={ask !== null} onOpenChange={(open) => !open && !make.busy && close()}>
      <DialogContent
        showCloseButton={false}
        className="z-[80] gap-5 border-white/12 bg-[#0a0f1f] text-white shadow-[0_20px_60px_rgba(0,0,0,0.6)] sm:max-w-md"
        overlayClassName="z-[80] bg-black/55"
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
  const { known, session, dispatch } = useUpload();
  const { ids, from } = ask;
  const [workspace, setWorkspace] = useState(from?.workspace ?? homeWorkspace(known));
  const [typed, setTyped] = useState<string | null>(from?.name ?? null);
  const groups = session.files.filter((d) => ids.includes(d.id)).map((d) => d.group);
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
  const color = BOX_COLOR["new-bucket"];
  return (
    <form className="grid gap-5" onSubmit={submit}>
      <DialogHeader className="gap-1.5">
        <DialogTitle className="flex items-center gap-2 text-white">
          <FolderPlus className="size-5" style={{ color }} aria-hidden="true" />
          {from ? "Name the new bucket" : "New bucket"}
        </DialogTitle>
        <DialogDescription className="text-white/60">
          A bucket keeps files as they are. It is made now, empty; {ids.length ? `${them} up into it` : "files go up into it"} when you upload.
        </DialogDescription>
      </DialogHeader>
      <fieldset className="grid gap-3" disabled={make.busy}>
        <div className="grid gap-1">
          <label className="grid gap-1">
            <span className="text-xs font-medium text-white/70">Workspace</span>
            <select className={FIELD} value={workspace} onChange={(e) => setWorkspace(e.target.value)}>
              {workspaces.map((w) => (
                <option key={w} value={w} className="bg-slate-900">
                  {w}
                </option>
              ))}
            </select>
          </label>
          <span className="text-[11px] text-white/45">{buckets.length ? `Buckets in ${workspace}: ${buckets.join(", ")}` : `No bucket in ${workspace} yet`}</span>
        </div>
        <label className="grid gap-1">
          <span className="text-xs font-medium text-white/70">Name</span>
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
      <div className="grid gap-1.5 rounded-xl bg-white/5 p-3 ring-1 ring-white/8">
        <span className="flex min-w-0 items-center gap-2 text-base font-semibold">
          <WorkspaceTag name={workspace} />
          <span className="truncate font-mono">{name.trim() || "…"}</span>
        </span>
        <p className={cn("text-xs", "refused" in naming || make.notice.text ? "text-red-300" : "use" in naming ? "text-amber-200" : "text-white/65")} role="status">
          {make.notice.text
            ? `Not made: ${make.notice.text}`
            : "refused" in naming
              ? naming.refused
              : "use" in naming
                ? `${workspace} has a bucket called ${naming.use.name} already: ${idle ? "choose another name" : `${them} in it, and nothing new is made`}`
                : ids.length
                  ? `A new bucket: ${them} in it`
                  : "A new bucket, to drag files into"}
        </p>
      </div>
      <DialogFooter>
        <Button type="button" variant="ghost" className="text-white/70 hover:bg-white/10 hover:text-white" disabled={make.busy} onClick={onCancel}>
          Cancel
        </Button>
        <Button type="submit" className="bg-purple-400 text-slate-950 hover:bg-purple-300" disabled={"refused" in naming || idle || make.busy}>
          {make.busy && <Loader2 className="animate-spin" aria-hidden="true" />}
          {"use" in naming ? `Use ${workspace} / ${naming.use.name}` : make.busy ? "Making it…" : "Make the bucket"}
        </Button>
      </DialogFooter>
    </form>
  );
}
