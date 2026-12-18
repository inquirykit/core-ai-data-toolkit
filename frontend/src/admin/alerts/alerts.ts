// What the Alerts section needs that is not drawing: where a rule opens, a rule's condition, state and last value in
// words, the rule as the API takes it, and the outcome of a check.

import { parseHash } from "../../shared/browser";
import { fmtDuration, fmtSeconds } from "../../shared/format";
import type { Schemas } from "../../shared/api";
import { key } from "../../shared/api";

// --------------------------------------------------------------- API types
// The section's names for the API's answers; shared/types.ts keeps those more than one section reads.
export type AlertRule = Schemas["AlertRule"];
export type AlertMeasure = Schemas["AlertMeasure"];
/** The body of PUT /admin/alerts/{name} and POST /admin/alerts/check */
export type AlertBody = Schemas["Rule"];
export type AlertCheck = Schemas["AlertCheck"];
export type AlertChange = Schemas["AlertChange"];

/** The rules (GET /admin/alerts), with their states: what a save or a delete changes. */
export const ALERTS = key("/admin/alerts");

export type AlertLocation = { view: "intro" } | { view: "new" } | { view: "edit"; name: string };

/** What "#/alerts", "#/alerts/new" and "#/alerts/<name>" point at. */
export function locationFromHash(hash: string): AlertLocation {
  const [section, name] = parseHash(hash).parts;
  if (section !== "alerts" || !name) return { view: "intro" };
  return name === "new" ? { view: "new" } : { view: "edit", name };
}

export function alertHash(loc: AlertLocation): string {
  if (loc.view === "intro") return "#/alerts";
  return loc.view === "new" ? "#/alerts/new" : `#/alerts/${encodeURIComponent(loc.name)}`;
}

/** A rule as its form starts: a backup more than a day old, the one most installs want first. */
export const NEW_RULE: Partial<AlertBody> = { name: "", measure: "hours_since_ok", kind: "backup", op: ">", threshold: 25, every_s: 300 };

/** The filters a rule may give; a measure takes some of them. */
const FILTERS = ["model_id", "task", "kind", "min_requests"] as const;

/** The rule as PUT and the check take it: the filters its measure does not take dropped, so a measure changed in the
 * form does not leave the last one's behind (a 422). */
export function sentRule(value: Partial<AlertBody>, measures: AlertMeasure[]): AlertBody {
  const measure = measures.find((m) => m.name === value.measure);
  const rule = { ...value } as AlertBody;
  for (const f of FILTERS) if (!measure?.takes.includes(f) || !rule[f]) rule[f] = null;
  return rule;
}

/** A number with its unit: "4.2 %", "120 ms", "31 GB", "3 tasks". */
export function fmtAmount(value: number, unit: string): string {
  const shown = Number.isInteger(value) ? String(value) : value.toFixed(Math.abs(value) >= 100 ? 0 : 1);
  return unit === "%" ? `${shown} %` : `${shown} ${unit}`;
}

/** The condition in words: "Error rate > 5 % over 10 min", "Free disk < 10 GB". */
export function fmtCondition(rule: Pick<AlertBody, "op" | "threshold" | "window_s">, measure: AlertMeasure | undefined): string {
  if (!measure) return `${rule.op} ${rule.threshold}`;
  const over = measure.windowed ? ` over ${fmtDuration(rule.window_s ?? 600)}` : "";
  return `${measure.label} ${rule.op} ${fmtAmount(rule.threshold, measure.unit)}${over}`;
}

const FILTER_WORDS: Record<(typeof FILTERS)[number], (v: string | number) => string> = {
  model_id: (v) => `model ${v}`,
  task: (v) => `task ${v}`,
  kind: (v) => `kind ${v}`,
  min_requests: (v) => `at least ${v} requests`,
};

/** What a rule's filters narrow it to: "model m · task t", "kind backup"; empty without any. */
export function fmtFilters(rule: Partial<Pick<AlertBody, (typeof FILTERS)[number]>>): string {
  return FILTERS.flatMap((f) => (rule[f] ? [FILTER_WORDS[f](rule[f])] : [])).join(" · ");
}

/** The last value read, in words. Null is "never" for a measure of time since something, else nothing to judge. */
export function fmtValue(rule: Pick<AlertRule, "value" | "checked" | "measure">, measure: AlertMeasure | undefined): string {
  if (rule.checked == null) return "not checked yet";
  if (rule.value == null) return rule.measure === "hours_since_ok" ? "never" : "nothing to judge";
  return fmtAmount(rule.value, measure?.unit ?? "");
}

/** A state's dot color and word: unknown is "not checked" until a check left it so, by its no_data or unreadable. */
export function stateTone({ state, checked }: Pick<AlertRule, "state" | "checked">): { color: string; label: string } {
  if (state === "firing") return { color: "var(--critical)", label: "firing" };
  if (state === "pending") return { color: "var(--warning)", label: "pending" };
  if (state === "ok") return { color: "var(--good)", label: "ok" };
  return { color: "var(--axis)", label: checked == null ? "not checked" : "unknown" };
}

/** A change told, in words: "fired at 7.1 %", "resolved after 28 min (disabled)". A resolve's time is counted from
 * the firing of its incident among ``history``, when that is still kept. */
export function fmtChange(change: AlertChange, history: AlertChange[], measure: AlertMeasure | undefined): string {
  const why = change.reason ?? change.error;
  if (change.state === "firing") {
    const value = change.value == null ? "" : ` at ${fmtAmount(change.value, measure?.unit ?? "")}`;
    return `fired${value}${why ? ` (${why})` : ""}`;
  }
  const fired = history.find((c) => c.incident === change.incident && c.state === "firing");
  return `resolved${fired ? ` after ${fmtSeconds(change.at - fired.at)}` : ""}${why ? ` (${why})` : ""}`;
}

/** The outcome of a check now, as a notice: what it read, and what the rule would do (by its no_data or unreadable
 * when there is no value). */
export function fmtCheck(result: AlertCheck, rule: Pick<AlertBody, "measure">, measure: AlertMeasure | undefined): { text: string; kind: "ok" | "error" } {
  const read = result.error ? `Could not read it (${result.error})` : `Now ${fmtValue({ ...result, checked: 1, measure: rule.measure }, measure)}`;
  const then = result.holds == null ? "its state would stay as it is" : result.holds ? "it would fire" : "all well";
  return { text: `${read}: ${then}.`, kind: result.error || result.holds ? "error" : "ok" };
}
