import { describe, expect, it } from "vitest";
import type { Schedule, Task } from "../shared/types";
import { limitsBody, queueRows, scheduleHref, sortByNextRun } from "./RunningSection";

describe("limitsBody", () => {
  it("turns the fields into the request, or says what is wrong", () => {
    expect(limitsBody("6.5")).toEqual({ values: { MAX_MEMORY_GB: 6.5 } });
    expect(limitsBody("0")).toEqual({ values: { MAX_MEMORY_GB: 0 } });
    expect(limitsBody("")).toMatch(/memory budget/);
    expect(limitsBody("-1")).toMatch(/memory budget/);
  });
});

describe("queueRows", () => {
  const task = (id: string, status: Task["status"]): Task => ({
    id, kind: "copy", ref: "ws/docs", job: null, model_id: null, status, priority: "normal", params: {}, progress: null,
    message: null, result: null, error: null, created: 1, started: null, finished: null, schedule_id: null,
    webhook_url: null, retries: 0, retry_delay_s: 30, timeout_s: null, retried: 0, not_before: null,
  });

  it("puts the work not done yet first, each task once", () => {
    const running = task("r", "running");
    const rows = queueRows([running, task("q", "queued")], [task("new", "succeeded"), running, task("old", "failed")]);
    expect(rows.map((t) => t.id)).toEqual(["r", "q", "new", "old"]);
  });

  it("leaves out a task the newest saw unfinished but the active list no longer holds", () => {
    expect(queueRows([], [task("x", "running"), task("y", "cancelled")]).map((t) => t.id)).toEqual(["y"]);
  });
});

describe("schedules", () => {
  const schedule = (id: string, kind: string, job: string, next_run: number | null, enabled = true): Schedule => ({
    id, kind, job, name: id, enabled, next_run, params: {}, cron: null, interval_s: 3600, priority: "normal",
    webhook_url: null, keep_last: null, retries: 0, retry_delay_s: 30, timeout_s: null, created: 1, updated: 1,
    last_run: null, last_task_id: null, last_status: null,
  });

  it("links each to where it is changed", () => {
    expect(scheduleHref(schedule("a", "job", "test-echo", 1))).toBe("#/jobs");
    expect(scheduleHref(schedule("b", "run", "data set", 1))).toBe("#/evals/data%20set");
    expect(scheduleHref(schedule("c", "workflow", "w1", 1))).toBe("#/workflows/w1");
    expect(scheduleHref(schedule("d", "backup", "backup", 1))).toBe("#/backups");
    expect(scheduleHref(schedule("e", "later", "x", 1))).toBeNull();
  });

  it("puts the soonest first, the paused and those with no next run last", () => {
    const rows = [schedule("paused", "job", "j", 5, false), schedule("none", "job", "j", null), schedule("late", "job", "j", 9), schedule("soon", "job", "j", 2)];
    expect(sortByNextRun(rows).map((s) => s.id)).toEqual(["soon", "late", "none", "paused"]);
  });
});
