import { describe, expect, it } from "vitest";
import { columnsOf, fieldsIn, linesOf, numberIn, objectIn, readRows, rowId, schemaOf, sourceOf, valuesOf, writeRows, type Row } from "./rows";

describe("the fields asked for", () => {
  it("reads one on each line, with its kind and what it is", () => {
    const { fields, wrong } = fieldsIn("supplier\n\n Due date (date): when to pay, at most\ntotalEur (Number)\npaid (yes or no)");
    expect(wrong).toBeNull();
    expect(fields.map((f) => [f.name, f.kind.words[0], f.says])).toEqual([
      ["supplier", "text", ""],
      ["due_date", "date", "when to pay, at most"],
      ["totalEur", "number", ""],
      ["paid", "yes or no", ""],
    ]);
  });

  it.each([
    ["", "Write the fields"],
    ["total (money)", "(money) is no kind"],
    ["id", "the row's own"],
    ["Total\ntotal", "there twice"],
    ["123", "cannot name a field"],
  ])("says what is wrong with %j", (text, wrong) => expect(fieldsIn(text).wrong).toContain(wrong));

  it("writes a table's, without those that hold no plain value", () => {
    const lines = linesOf([
      { name: "supplier", type: "string" },
      { name: "total", type: "number" },
      { name: "count", type: "integer" },
      { name: "paid", type: "boolean" },
      { name: "tags", type: "string", list: true },
      { name: "near", type: "vector" },
    ]);
    expect(lines).toBe("supplier\ntotal (number)\ncount (whole number)\npaid (yes or no)");
    expect(fieldsIn(lines).wrong).toBeNull();
  });
});

describe("a number in a text", () => {
  it.each([
    ["1,200.50", 1200.5],
    ["1.200,50 €", 1200.5],
    ["€ 1 200,5", 1200.5],
    ["1,200", 1200],
    ["0,125", 0.125],
    ["12,5", 12.5],
    ["1.200", 1.2],
    ["1.200.300", 1200300],
    ["-5", -5],
    ["approx. 5", 5],
    ["Nr.5", 5],
    [".5", 0.5],
    [7, 7],
  ])("%j is %d", (text, n) => expect(numberIn(text)).toBe(n));
  it.each(["none", "", "-", "2026-12-05", "10 to 20", true])("%j is none", (text) => expect(numberIn(text)).toBeUndefined());
});

describe("a model's answer", () => {
  const { fields } = fieldsIn("supplier\ntotal (number)\ncount (whole number)\npaid (yes or no)");

  it("is made into the fields' kinds, and what is not of its kind is left empty and said", () => {
    expect(valuesOf({ supplier: 42, total: "1.200,50", count: "2.5", paid: "Yes", more: 1 }, fields)).toEqual({
      values: { supplier: "42", total: 1200.5, count: null, paid: true },
      odd: ["count"],
    });
    expect(valuesOf({ supplier: null, total: "" }, fields)).toEqual({ values: { supplier: null, total: null, count: null, paid: null }, odd: [] });
    expect(valuesOf({ supplier: { name: "Acme" }, paid: "maybe" }, fields).odd).toEqual(["supplier", "paid"]);
  });

  it("is found in a fenced block", () => {
    expect(objectIn('Here:\n```json\n{"total": 1}\n```')).toEqual({ total: 1 });
    for (const none of ["", "null", "I cannot", '{"total": ']) expect(() => objectIn(none)).toThrow("did not answer with fields");
  });

  it("may say null for every field", () => expect(Object.values(schemaOf(fields).properties).every((p) => p.type.includes("null"))).toBe(true));
});

describe("the rows on a card", () => {
  const rows: Row[] = [
    { id: rowId("made", "from"), source: "a.txt", note: "two\nlines" },
    { id: rowId("made", "other"), source: "b.txt", total: 1 },
  ];
  it("are read back as they were written, a broken line left out", () => {
    expect(readRows(writeRows(rows))).toEqual(rows);
    expect(readRows(`{"a": 1}\n{"a":\n[1]\n\nnull`)).toEqual([{ a: 1 }]);
  });
  it("say their columns, and the card each is from", () => {
    expect(columnsOf(rows)).toEqual(["source", "note", "total"]);
    expect(rows.map(sourceOf)).toEqual(["from", "other"]);
  });
});
