import { describe, expect, it } from "vitest";
import { cadenceForm, scheduleBody } from "./backups";

describe("the backups' schedule", () => {
  it("is read into the form and back", () => {
    expect(scheduleBody(cadenceForm({ cron: "0 2 * * 0", interval_s: null }))).toEqual({ cron: "0 2 * * 0" });
    expect(cadenceForm({ cron: null, interval_s: 7200 })).toMatchObject({ kind: "interval", amount: "2", unit: "hours" });
    expect(scheduleBody(cadenceForm({ cron: null, interval_s: 86400 }))).toEqual({ interval_s: 86400 });
    expect(cadenceForm(null).kind).toBe("none");
    expect(scheduleBody(cadenceForm(null))).toEqual({});
  });

  it("says what is wrong rather than sending it", () => {
    const form = cadenceForm(null);
    expect(scheduleBody({ ...form, kind: "cron", cron: "  " })).toMatch(/cron/);
    expect(scheduleBody({ ...form, kind: "interval", amount: "1.5" })).toMatch(/whole/);
    expect(scheduleBody({ ...form, kind: "interval", amount: "0" })).toMatch(/whole/);
  });
});
