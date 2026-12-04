import { key } from "../../shared/api";
// What the Backups tab (BackupsSection.tsx) needs that is not drawing: the
// query it loads. Its schedule's form is shared/tasks.ts' cadence.

/** GET /admin/backups, which the tab's writes invalidate. */
export const BACKUPS = key("/admin/backups");
