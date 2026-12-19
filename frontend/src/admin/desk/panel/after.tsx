// A bucket's box panel: the workflows that read the bucket, each ticked to start once this upload's files are in
// (send/after.ts); none, and where to make one.
import { Workflow } from "lucide-react";
import { useApi } from "../../../shared/api";
import type { Place } from "../route/rules";
import { reading, readsOf } from "../send/after";
import { useDesk } from "../context";

/** The workflows read at most: past them, the list says so. */
const MOST = 100;

export function AfterUpload({ place }: { place: Place }) {
  const client = useApi();
  const { session, dispatch, sending } = useDesk();
  const list = client.useQuery("get", "/workflows", { params: { query: { limit: MOST } } }, { enabled: place.kind === "bucket" });
  const found = reading(list.data?.workflows ?? [], place.workspace, place.name);
  return (
    <section className="grid gap-1.5">
      <h4 className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
        <Workflow className="size-3" aria-hidden="true" /> After the upload
        {found.length > 0 && <span className="font-normal">(while the desk is open)</span>}
      </h4>
      {place.kind !== "bucket" ? (
        <p className="text-xs text-muted-foreground">Once the bucket is made, a workflow can read its new files and transcribe, describe or embed them.</p>
      ) : list.isLoading ? (
        <p className="text-xs text-muted-foreground">Reading the workflows…</p>
      ) : found.length ? (
        found.map((w) => (
          <label key={w.id} className="flex items-start gap-2 text-xs">
            <input
              type="checkbox"
              className="mt-0.5 accent-primary"
              checked={session.after.has(w.id)}
              disabled={sending}
              onChange={(e) => dispatch({ type: "after", id: w.id, after: e.target.checked ? { name: w.name, place: place.id } : null })}
            />
            <span className="grid gap-0.5">
              <span className="text-[13px] text-foreground">Run {w.name}</span>
              <span className="text-muted-foreground">
                {readsOf(w)?.onlyNew ? "On the files new since its last run" : "On every file of the bucket"}
                {w.description ? `: ${w.description}` : ""}
              </span>
            </span>
          </label>
        ))
      ) : (
        <p className="text-xs text-muted-foreground">
          No workflow reads this bucket. One can read its new files and transcribe, describe or embed them:{" "}
          <a href="#/workflows" target="_blank" rel="noreferrer" className="text-primary hover:underline">
            make one in Workflows
          </a>
          , then tick it here.
        </p>
      )}
    </section>
  );
}
