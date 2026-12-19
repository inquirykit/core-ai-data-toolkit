// What runs once files are in: the workflows that read a bucket (their Table read node names it), ticked in its box's
// panel, each started once a file of this upload went into that bucket, as POST /workflows/{id}/run starts it. A
// workflow that reads only new rows then does just the files that came; it is queued, and the Workflows section
// follows it.
import { message } from "../../../shared/errors";
import type { ApiClient, Schemas } from "../../../shared/api";

type Workflow = Schemas["WorkflowInfo"];

/** The table a workflow reads: its Table read node's. */
export function readsOf(w: Workflow): { workspace: string; table: string; onlyNew: boolean } | null {
  const read = w.nodes.find((n) => n.type === "table.read");
  const s = (read?.settings ?? {}) as { workspace?: unknown; table?: unknown; only_new?: unknown };
  return typeof s.workspace === "string" && typeof s.table === "string" ? { workspace: s.workspace, table: s.table, onlyNew: s.only_new === true } : null;
}

/** The workflows that read the bucket ``workspace``/``bucket``. */
export const reading = (workflows: Workflow[], workspace: string, bucket: string) =>
  workflows.filter((w) => {
    const r = readsOf(w);
    return r?.workspace === workspace && r.table === bucket;
  });

/** A workflow ticked to run after the upload, and the place whose files it waits for. */
export interface After {
  name: string;
  place: string;
}

/** Start each workflow ticked for a place a file of this upload went into: what started, and what could not. */
export async function runAfter(client: Pick<ApiClient, "post">, after: ReadonlyMap<string, After>, filled: ReadonlySet<string>): Promise<{ started: string[]; failed: string[] }> {
  const out = { started: [] as string[], failed: [] as string[] };
  for (const [id, a] of after) {
    if (!filled.has(a.place)) continue;
    try {
      await client.post("/workflows/{id}/run", { params: { path: { id } }, body: { priority: "low" } });
      out.started.push(a.name);
    } catch (e) {
      out.failed.push(`${a.name}: ${message(e)}`);
    }
  }
  return out;
}
