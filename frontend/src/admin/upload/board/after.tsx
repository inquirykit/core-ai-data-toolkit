// A bucket's box panel: the workflows that read the bucket, each ticked to start once this upload's files are in
// (send/after.ts); none, and where to make one.
import { Workflow } from "lucide-react";
import { useApi } from "../../../shared/api";
import type { Place } from "../route/rules";
import { reading, readsOf } from "../send/after";
import { useUpload } from "./context";

/** The workflows read at most: past them, the list says so. */
const MOST = 100;

export function AfterUpload({ place }: { place: Place }) {
  const client = useApi();
  const { session, dispatch, sending } = useUpload();
  const list = client.useQuery("get", "/workflows", { params: { query: { limit: MOST } } }, { enabled: place.kind === "bucket" });
  const found = reading(list.data?.workflows ?? [], place.workspace, place.name);
  return (
    <section className="grid gap-1.5 rounded-lg bg-white/5 p-3 ring-1 ring-white/8">
      <h4 className="flex items-center gap-1.5 text-[11px] font-medium tracking-wide text-white/50 uppercase">
        <Workflow className="size-3" aria-hidden="true" /> After the upload
      </h4>
      {place.kind !== "bucket" ? (
        <p className="text-xs text-white/55">Once the bucket is made, a workflow can read its new files and transcribe, describe or embed them.</p>
      ) : list.isLoading ? (
        <p className="text-xs text-white/45">Reading the workflows…</p>
      ) : found.length ? (
        found.map((w) => (
          <label key={w.id} className="flex items-start gap-2 text-xs">
            <input
              type="checkbox"
              className="mt-0.5 accent-sky-400"
              checked={session.after.has(w.id)}
              disabled={sending}
              onChange={(e) => dispatch({ type: "after", id: w.id, after: e.target.checked ? { name: w.name, place: place.id } : null })}
            />
            <span className="grid gap-0.5">
              <span className="text-[13px] text-white/90">Run {w.name}</span>
              <span className="text-white/50">
                {readsOf(w)?.onlyNew ? "On the files new since its last run" : "On every file of the bucket"}
                {w.description ? `: ${w.description}` : ""}
              </span>
            </span>
          </label>
        ))
      ) : (
        <p className="text-xs text-white/55">
          No workflow reads this bucket. One can read its new files and transcribe, describe or embed them:{" "}
          <a href="#/workflows" target="_blank" rel="noreferrer" className="text-sky-300 hover:underline">
            make one in Workflows
          </a>
          , then tick it here.
        </p>
      )}
    </section>
  );
}
