// The dialog that makes a new bucket on the board: its workspace and its name, said in full ("crm / scans") beside the
// buckets that workspace has, since two workspaces may each have a bucket of the same name. Nothing is made on the
// service here: the bucket is made on Upload, before its first file. A name a bucket of the workspace has already puts
// the files in that one; a table's is refused. It renames a new bucket too, or moves it to another workspace.
import { useState, type FormEvent } from "react";
import { FolderPlus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { cn } from "@/lib/utils";
import { homeWorkspace, nameBucket, suggestName, type Place } from "../route/rules";
import { BOX_COLOR, FIELD, WorkspaceTag } from "./cards";
import { useUpload } from "./context";

/** What the dialog is asked: the files to put in the new bucket, or the new bucket it renames (with its files). */
export interface Ask {
  ids: string[];
  from?: Place;
}

/** A key pressed in a dialog is the dialog's: the board's own keys (Escape) leave it alone. */
export const inDialog = (e: Event) => e.target instanceof Element && e.target.closest("[data-slot=dialog-content]") !== null;

export function NewBucketDialog({ ask, onClose }: { ask: Ask | null; onClose(): void }) {
  return (
    <Dialog open={ask !== null} onOpenChange={(open) => !open && onClose()}>
      <DialogContent
        showCloseButton={false}
        className="z-[80] gap-5 border-white/12 bg-[#0a0f1f] text-white shadow-[0_20px_60px_rgba(0,0,0,0.6)] sm:max-w-md"
        overlayClassName="z-[80] bg-black/55"
      >
        {ask && <Form ask={ask} onDone={onClose} />}
      </DialogContent>
    </Dialog>
  );
}

function Form({ ask, onDone }: { ask: Ask; onDone(): void }) {
  const { known, session, plan, dispatch } = useUpload();
  const { ids, from } = ask;
  const [workspace, setWorkspace] = useState(from?.workspace ?? homeWorkspace(known));
  const [typed, setTyped] = useState<string | null>(from?.name ?? null);
  const groups = session.files.filter((d) => ids.includes(d.id)).map((d) => d.group);
  const name = typed ?? suggestName(known, workspace, groups);
  const naming = nameBucket(known, workspace, name);
  const target = "make" in naming ? naming.make : "use" in naming ? naming.use : null;
  // Another new bucket of the name, made on this board already: the files join it.
  const joins = "make" in naming && naming.make.id !== from?.id && known.newBuckets.some((p) => p.id === naming.make.id);
  const workspaces = known.workspaces.map((w) => w.name);
  if (!workspaces.includes(workspace)) workspaces.unshift(workspace);
  const buckets = known.workspaces.find((w) => w.name === workspace)?.tables.filter((t) => t.bucket && !t.kept).map((t) => t.name) ?? [];
  const fresh = known.newBuckets.filter((p) => p.workspace === workspace && p.id !== from?.id).map((p) => p.name);
  const files = from ? session.files.filter((d) => plan.routes.get(d.id)?.place === from.id).length : ids.length;
  const them = from ? (files === 1 ? "Its file goes" : `Its ${files} files go`) : files === 1 ? "The file goes" : `The ${files} files go`;
  // A bucket there already, or one made on this board, with no files to put in it: nothing would change.
  const idle = !files && ("use" in naming || joins);

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!target) return;
    dispatch({ type: "bucket", place: target, ids, from: from?.id });
    onDone();
  };
  const color = BOX_COLOR["new-bucket"];
  return (
    <form className="grid gap-5" onSubmit={submit}>
      <DialogHeader className="gap-1.5">
        <DialogTitle className="flex items-center gap-2 text-white">
          <FolderPlus className="size-5" style={{ color }} aria-hidden="true" />
          {from ? "Rename the new bucket" : "New bucket"}
        </DialogTitle>
        <DialogDescription className="text-white/60">
          A bucket keeps files as they are. Nothing is made yet: it is made when you upload, before its first file.
        </DialogDescription>
      </DialogHeader>
      <div className="grid gap-3">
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
          <span className="text-[11px] text-white/45">
            {buckets.length || fresh.length ? `Buckets in ${workspace}: ${[...buckets, ...fresh.map((n) => `${n} (new)`)].join(", ")}` : `No bucket in ${workspace} yet`}
          </span>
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
            onChange={(e) => setTyped(e.target.value)}
          />
        </label>
      </div>
      <div className="grid gap-1.5 rounded-xl bg-white/5 p-3 ring-1 ring-white/8">
        <span className="flex min-w-0 items-center gap-2 text-base font-semibold">
          <WorkspaceTag name={workspace} />
          <span className="truncate font-mono">{name.trim() || "…"}</span>
        </span>
        <p className={cn("text-xs", "refused" in naming ? "text-red-300" : "use" in naming || joins ? "text-amber-200" : "text-white/65")} role="status">
          {"refused" in naming
            ? naming.refused
            : "use" in naming
              ? `${workspace} has a bucket called ${naming.use.name} already: ${idle ? "choose another name" : `${them.toLowerCase()} in it, and nothing new is made`}`
              : joins
                ? `You made ${workspace} / ${naming.make.name} on this board already: ${idle ? "choose another name" : `${them.toLowerCase()} in it`}`
                : files
                  ? `${them} in it`
                  : "Drag files into its box once it is on the board"}
        </p>
      </div>
      <DialogFooter>
        <Button type="button" variant="ghost" className="text-white/70 hover:bg-white/10 hover:text-white" onClick={onDone}>
          Cancel
        </Button>
        <Button type="submit" className="bg-purple-400 text-slate-950 hover:bg-purple-300" disabled={!target || idle}>
          {target?.kind === "bucket" ? `Use ${workspace} / ${target.name}` : joins ? `Put them in ${target!.name}` : from ? "Rename" : "Make the bucket"}
        </Button>
      </DialogFooter>
    </form>
  );
}
