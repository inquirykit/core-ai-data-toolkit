import { describe, expect, it } from "vitest";
import {
  cadenceBody,
  cadenceForm,
  describeCadence,
  fmtUntil,
  intervalParts,
  intervalSeconds,
  isActive,
  POLL_ACTIVE_MS,
  POLL_IDLE_MS,
  pollInterval,
  PRIORITY_OPTIONS,
  progressValue,
  taskStatus,
} from "./tasks";

describe("a task's status", () => {
  it("polls fast only while a task is queued or running", () => {
    expect(pollInterval(null)).toBe(POLL_IDLE_MS);
    expect(pollInterval([{ status: "succeeded" }, { status: "failed" }])).toBe(POLL_IDLE_MS);
    expect(pollInterval([{ status: "succeeded" }, { status: "queued" }])).toBe(POLL_ACTIVE_MS);
    expect(pollInterval([{ status: "running" }])).toBe(POLL_ACTIVE_MS);
    expect(isActive({ status: "cancelled" })).toBe(false);
  });

  it("fills the bar from progress, indeterminate only while running blind", () => {
    expect(progressValue({ status: "running", progress: 0.4 })).toBe(0.4);
    expect(progressValue({ status: "running", progress: null })).toBeNull();
    expect(progressValue({ status: "running", progress: 1.7 })).toBe(1);
    expect(progressValue({ status: "queued", progress: null })).toBe(0);
    expect(progressValue({ status: "succeeded", progress: null })).toBe(1);
    expect(progressValue({ status: "failed", progress: 0.5 })).toBe(0.5);
    expect(progressValue({ status: "failed", progress: null })).toBe(0);
  });

  it("labels every status, unknown ones as themselves", () => {
    expect(taskStatus("succeeded").label).toBe("Succeeded");
    expect(taskStatus("weird").label).toBe("weird");
  });

  it("offers the priorities, most urgent first", () => {
    expect(PRIORITY_OPTIONS.map((o) => o.value)).toEqual(["high", "normal", "low"]);
  });
});

describe("cadence", () => {
  it("converts an interval to seconds and back", () => {
    expect(intervalSeconds("2", "hours")).toBe(7200);
    expect(intervalSeconds(3, "days")).toBe(259200);
    expect(intervalSeconds("", "minutes")).toBeNull();
    expect(intervalSeconds("0", "minutes")).toBeNull();
    expect(intervalSeconds("1.5", "hours")).toBe(5400);
    expect(intervalSeconds("x", "hours")).toBeNull();
    expect(intervalParts(7200)).toEqual({ amount: 2, unit: "hours" });
    expect(intervalParts(86400 * 3)).toEqual({ amount: 3, unit: "days" });
    expect(intervalParts(90)).toEqual({ amount: 1.5, unit: "minutes" });
    // A saved interval of seconds comes back as it was.
    expect(cadenceBody(cadenceForm({ interval_s: 100 }))).toEqual({ interval_s: 100 });
  });

  it("describes a schedule's cadence", () => {
    expect(describeCadence({ cron: " 0 3 * * * ", interval_s: null })).toBe("0 3 * * *");
    expect(describeCadence({ cron: null, interval_s: 7200 })).toBe("every 2 h");
    expect(describeCadence({ cron: null, interval_s: 900 })).toBe("every 15 min");
    expect(describeCadence({ cron: null, interval_s: 86400 })).toBe("every 1 d");
    expect(describeCadence({ cron: null, interval_s: 45 })).toBe("every 45 s");
    expect(describeCadence({ cron: null, interval_s: null })).toBe("–");
  });
});

describe("a cadence", () => {
  it("is read into the form and back", () => {
    expect(cadenceBody(cadenceForm({ cron: " 0   2 * * 0 ", interval_s: null }))).toEqual({ cron: "0 2 * * 0" });
    expect(cadenceForm({ cron: null, interval_s: 7200 })).toMatchObject({ kind: "interval", amount: "2", unit: "hours" });
    expect(cadenceBody(cadenceForm({ cron: null, interval_s: 86400 }))).toEqual({ interval_s: 86400 });
    expect(cadenceForm(null).kind).toBe("none");
    expect(cadenceBody(cadenceForm(null))).toEqual({});
  });

  it("says what is wrong rather than sending it", () => {
    const form = cadenceForm(null);
    expect(cadenceBody({ ...form, kind: "cron", cron: "  " })).toMatch(/cron/);
    expect(cadenceBody({ ...form, kind: "interval", amount: "x" })).toMatch(/number of minutes/);
    expect(cadenceBody({ ...form, kind: "interval", amount: "0" })).toMatch(/number of minutes/);
  });
});

describe("fmtUntil", () => {
  it("says when the next run is", () => {
    expect(fmtUntil(1000, 1000)).toBe("now");
    expect(fmtUntil(1000, 1010)).toBe("now");
    expect(fmtUntil(1300, 1000)).toBe("in 5 min");
    expect(fmtUntil(1000 + 7200, 1000)).toBe("in 2.0 h");
    expect(fmtUntil(1000 + 86400 * 2, 1000)).toBe("in 2.0 d");
  });
});
