// The files kept in this browser of desks that are gone, deleted from another browser say: forgotten once a page.
import { ApiError, type ApiClient } from "../../../shared/api";
import { dropDesk, keptDesks } from "../bytes";

let looked = false;

/** Asks the service of each desk whose files are here, and forgets those of one it does not have. */
export async function forgetGone(client: ApiClient): Promise<void> {
  if (looked) return;
  looked = true;
  // The desks there are, listed, so only one that seems gone is asked for by itself: it may have been made just now.
  const there = new Set<string>();
  for (let cursor: string | null | undefined; ; ) {
    const page = await client.get("/desks", { params: { query: { limit: 200, cursor } } });
    page.desks.forEach((d) => there.add(d.id));
    cursor = page.next;
    if (!cursor) break;
  }
  for (const id of await keptDesks()) {
    if (there.has(id)) continue;
    const gone = await client.get("/desks/{id}", { params: { path: { id } } }).then(
      () => false,
      (e: unknown) => e instanceof ApiError && e.status === 404,
    );
    if (gone) await dropDesk(id);
  }
}
