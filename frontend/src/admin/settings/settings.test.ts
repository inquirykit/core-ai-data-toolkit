import { describe, expect, it } from "vitest";
import { editableRows, inputText, parsed, waiting, type SettingField } from "./settings";

const field = (over: Partial<SettingField>): SettingField => ({ applies: "restart", kind: "text", about: "", ...over });

describe("settings", () => {
  it("shows a list comma-separated and nothing for none", () => {
    expect(inputText(["a/b", "c/d"])).toBe("a/b, c/d");
    expect(inputText(null)).toBe("");
    expect(inputText(3.5)).toBe("3.5");
    expect(inputText(false)).toBe("false");
  });

  it("sends what was typed as the setting's kind", () => {
    expect(parsed(field({ kind: "list" }), " a/b, ,c/d ")).toEqual(["a/b", "c/d"]);
    expect(parsed(field({ kind: "list" }), "")).toEqual([]);
    expect(parsed(field({ kind: "flag" }), "true")).toBe(true);
    expect(parsed(field({ kind: "number" }), "1.5")).toBe(1.5);
    expect(parsed(field({ kind: "integer" }), "1.5")).toEqual({ error: "Give a whole number" });
    expect(parsed(field({ kind: "integer", minimum: 1 }), "0")).toEqual({ error: "At least 1" });
    expect(parsed(field({ kind: "number" }), " ")).toEqual({ error: "Give a number" });
    expect(parsed(field({}), " judge/model ")).toBe("judge/model");
  });

  it("lists the settings /admin may change, by name or comment", () => {
    const config = {
      settings: { A: 1, B: "x", KEY: "set" },
      fields: { A: field({ about: "Request limits" }), B: field({ applies: "now" }), KEY: field({ applies: null }) },
    };
    expect(editableRows(config).map((r) => r.name)).toEqual(["A", "B"]);
    expect(editableRows(config, "limits")).toEqual([{ name: "A", field: config.fields.A, value: 1 }]);
    expect(editableRows(config, "b").map((r) => r.name)).toEqual(["B"]);
  });

  it("names those that wait for a restart", () => {
    expect(waiting({ fields: { A: field({ saved: 5 }), B: field({}), C: field({ saved: false }) } })).toEqual(["A", "C"]);
  });
});
