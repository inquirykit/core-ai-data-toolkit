// What the Backups tab (BackupsSection.tsx) needs that is not drawing: the
// query it loads, and its schedule as the form edits it and the body
// PUT /admin/backups/schedule takes.

import { intervalParts, intervalSeconds, type IntervalUnit } from "../../shared/tasks";
import type { Schedule } from "../../shared/types";

/** GET /admin/backups, which the tab's writes invalidate. */
export const BACKUPS = ["get", "/admin/backups"] as const;

export type CadenceKind = "none" | "cron" | "interval";

/** The schedule as its fields edit it: text, so each is a plain input. */
export interface CadenceForm {
  kind: CadenceKind;
  cron: string;
  amount: string;
  unit: IntervalUnit;
}

/** Daily at 03:00 until the admin picks another. */
const DEFAULT = { cron: "0 3 * * *", amount: "1", unit: "days" as IntervalUnit };

export function cadenceForm(schedule: Pick<Schedule, "cron" | "interval_s"> | null): CadenceForm {
  if (schedule?.cron) return { ...DEFAULT, kind: "cron", cron: schedule.cron };
  if (schedule?.interval_s) {
    const { amount, unit } = intervalParts(schedule.interval_s);
    return { ...DEFAULT, kind: "interval", amount: String(amount), unit };
  }
  return { ...DEFAULT, kind: "none" };
}

/** The body the form says ({} stops the schedule), or what is wrong with it. */
export function scheduleBody(form: CadenceForm): { cron?: string; interval_s?: number } | string {
  if (form.kind === "none") return {};
  if (form.kind === "cron") return form.cron.trim() ? { cron: form.cron.trim() } : "Give a cron expression";
  const seconds = intervalSeconds(form.amount, form.unit);
  return seconds === null ? "Give a whole number of minutes, hours or days" : { interval_s: seconds };
}
