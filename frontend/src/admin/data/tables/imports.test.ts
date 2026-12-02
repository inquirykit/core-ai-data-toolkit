import { describe, expect, it } from "vitest";
import { importFormat, importResult, importSummary } from "./imports";

describe("a table's imports", () => {
  it("reads a file's format from its name", () => {
    expect(importFormat("people.CSV")).toBe("csv");
    expect(importFormat("a.b.tsv")).toBe("tsv");
    expect(importFormat("events.ndjson")).toBe("jsonl");
    expect(importFormat("rows.json")).toBe("json");
    expect(importFormat("notes.txt")).toBe("csv");
    expect(importFormat("sheet.tab")).toBe("tsv");
    expect(importFormat("rows.parquet")).toBe("parquet");
    expect(importFormat("rows.PQ")).toBe("parquet");
    expect(importFormat("README")).toBeNull();
  });

  it("says what an import did", () => {
    const done = { status: "succeeded" as const, result: { written: 120, skipped: 3, errors: ["line 4: n: 'x' is not integer"] }, message: null, error: null };
    expect(importResult(done)?.errors).toHaveLength(1);
    expect(importSummary(done)).toBe("120 rows written, 3 skipped");
    expect(importSummary({ ...done, result: { written: 5, skipped: 0, errors: [] } })).toBe("5 rows written");
    expect(importSummary({ status: "failed", result: null, message: null, error: "The file is not UTF-8 text" })).toBe("The file is not UTF-8 text");
    expect(importSummary({ status: "running", result: null, message: "40 rows written, 0 skipped", error: null })).toBe("40 rows written, 0 skipped");
    expect(importSummary({ status: "queued", result: null, message: null, error: null })).toBe("Waiting for its turn");
  });
});
