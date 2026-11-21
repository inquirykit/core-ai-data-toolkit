import { describe, expect, it } from "vitest";
import type { AlertMeasure } from "../../shared/types";
import { alertHash, fmtCheck, fmtCondition, fmtFilters, fmtValue, locationFromHash, sentRule } from "./alerts";

const ERROR_RATE: AlertMeasure = {
  name: "error_rate", label: "Error rate", unit: "%", description: "", takes: ["model_id", "task"], needs: [], windowed: true,
};
const SINCE_OK: AlertMeasure = {
  name: "hours_since_ok", label: "Hours since it last succeeded", unit: "h", description: "", takes: ["kind"], needs: ["kind"], windowed: false,
};

describe("alerts", () => {
  it("opens a rule by its hash, and back", () => {
    expect(locationFromHash("#/alerts")).toEqual({ view: "intro" });
    expect(locationFromHash("#/alerts/new")).toEqual({ view: "new" });
    expect(locationFromHash("#/alerts/disk-low")).toEqual({ view: "edit", name: "disk-low" });
    expect(alertHash({ view: "edit", name: "a b" })).toBe("#/alerts/a%20b");
  });

  it("drops the filters the measure does not take", () => {
    const rule = sentRule({ name: "r", measure: "error_rate", kind: "backup", model_id: "m", task: "", threshold: 5 }, [ERROR_RATE, SINCE_OK]);
    expect(rule).toMatchObject({ model_id: "m", task: null, kind: null });
  });

  it("says a condition, its filters and the last value in words", () => {
    expect(fmtCondition({ op: ">", threshold: 5, window_s: 600 }, ERROR_RATE)).toBe("Error rate > 5 % over 10 min");
    expect(fmtCondition({ op: ">=", threshold: 25 }, SINCE_OK)).toBe("Hours since it last succeeded >= 25 h");
    expect(fmtFilters({ model_id: "m", task: null, kind: null })).toBe("model m");
    expect(fmtValue({ value: null, checked: null, measure: "error_rate" }, ERROR_RATE)).toBe("not checked yet");
    expect(fmtValue({ value: null, checked: 1, measure: "hours_since_ok" }, SINCE_OK)).toBe("never");
    expect(fmtValue({ value: null, checked: 1, measure: "error_rate" }, ERROR_RATE)).toBe("nothing to judge");
    expect(fmtValue({ value: 4.25, checked: 1, measure: "error_rate" }, ERROR_RATE)).toBe("4.3 %");
  });

  it("says what a check found", () => {
    expect(fmtCheck({ value: 7, holds: true, error: null }, { measure: "error_rate" }, ERROR_RATE)).toEqual({ text: "Now 7 %: it would fire.", kind: "error" });
    expect(fmtCheck({ value: 1, holds: false, error: null }, { measure: "error_rate" }, ERROR_RATE).kind).toBe("ok");
    expect(fmtCheck({ value: null, holds: null, error: "The request log is off" }, { measure: "error_rate" }, ERROR_RATE).text).toContain("request log is off");
  });
});
