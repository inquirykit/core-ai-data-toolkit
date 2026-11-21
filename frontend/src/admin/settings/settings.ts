// The settings /admin may change (GET /admin/config's ``fields``): which they
// are, what an input shows for each, what typing in it sends, and which wait
// for a restart.
import type { Schemas } from "../../shared/api";
import type { AdminConfig } from "../../shared/types";

export type SettingField = Schemas["SettingField"];
export type SettingValue = boolean | number | string | string[];

export interface SettingRow {
  name: string;
  field: SettingField;
  /** The value the service runs with */
  value: unknown;
}

/** What an input shows for a value: a list comma-separated, nothing for none. */
export function inputText(value: unknown): string {
  if (Array.isArray(value)) return value.join(", ");
  return value === null || value === undefined ? "" : String(value);
}

/** The value to send for what was typed into a setting's input, or why it is not one. */
export function parsed(field: SettingField, text: string): SettingValue | { error: string } {
  const trimmed = text.trim();
  switch (field.kind) {
    case "flag":
      return trimmed === "true";
    case "list":
      return trimmed.split(",").map((item) => item.trim()).filter(Boolean);
    case "integer":
    case "number": {
      const number = Number(trimmed);
      if (!trimmed || !Number.isFinite(number)) return { error: "Give a number" };
      if (field.kind === "integer" && !Number.isInteger(number)) return { error: "Give a whole number" };
      if (field.minimum != null && number < field.minimum) return { error: `At least ${field.minimum}` };
      return number;
    }
    default:
      return trimmed;
  }
}

/** The settings /admin may change, in the order the service declares them, those whose name or comment holds ``filter``. */
export function editableRows(config: Pick<AdminConfig, "fields" | "settings">, filter = ""): SettingRow[] {
  const words = filter.trim().toLowerCase();
  return Object.entries(config.fields)
    .filter(([name, field]) => field.applies && (!words || `${name} ${field.about}`.toLowerCase().includes(words)))
    .map(([name, field]) => ({ name, field, value: config.settings[name] }));
}

/** The settings saved for a restart that has not come yet. */
export function waiting(config: Pick<AdminConfig, "fields">): string[] {
  return Object.entries(config.fields)
    .filter(([, field]) => field.saved !== undefined && field.saved !== null)
    .map(([name]) => name);
}
