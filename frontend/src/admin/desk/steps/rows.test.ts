import { describe, expect, it } from "vitest";
import { columnsOf, fieldsIn, linesOf, kindOf, numberIn, readRows, rowId, schemaOf, sourceOf, typedAs, valuesOf, writeRows, type Row } from "./rows";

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
    ["supplier, total", "cannot name a field"],
    ["total (number) with tax", "cannot name a field"],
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
    ["1 200", 1200],
    ["0,125", 0.125],
    ["12,5", 12.5],
    ["1.200.300,5", 1200300.5],
    ["1.200.300", 1200300],
    ["-5", -5],
    ["- 5", -5],
    ["-€5.50", -5.5],
    ["Balance: -5", -5],
    ["35 EUR", 35],
    ["approx. 5", 5],
    [".5", 0.5],
    [7, 7],
  ])("%j is %d", (text, n) => expect(numberIn(text)).toBe(n));
  it.each(["none", "", "-", "2026-12-05", "10 to 20", true, "1,200", "10.000", "12.05.2024", "1,23,456", "192.168.1.1", "3.5 million", "INV-2024", "A4", "(5.00)", "($500.00)", "( €5 )", "5-", "Total - 5"])("%j is none", (text) => expect(numberIn(text)).toBeUndefined());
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

  it("is a date only when it is a day, and never what every object has", () => {
    const dates = fieldsIn("due (date)\nconstructor\npaid (yes or no)").fields;
    expect(valuesOf({ due: "2026-12-31" }, dates)).toEqual({ values: { due: "2026-12-31", constructor: null, paid: null }, odd: [] });
    for (const due of ["31.12.2026", "2026-02-31", "unknown", 20261231]) expect(valuesOf({ due, paid: "__proto__" }, dates).odd).toEqual(["due", "paid"]);
  });

  it("may say null for every field", () => expect(Object.values(schemaOf(fields).properties).every((p) => p.type.includes("null"))).toBe(true));
});

describe("a value typed", () => {
  const { fields } = fieldsIn("total (number)\ncode");
  it("is of its field's kind, a dot its decimal point", () => {
    expect([typedAs(fields[0].kind, "1.250"), typedAs(fields[0].kind, " "), typedAs(fields[0].kind, "lots")]).toEqual([1.25, null, undefined]);
    expect(typedAs(fields[1].kind, "007")).toBe("007");
  });
  it("is of the kind of the value there when its field is not asked for any more", () => {
    expect([typedAs(kindOf(3), "12"), typedAs(kindOf(true), "no"), typedAs(kindOf("a"), "12")]).toEqual([12, false, "12"]);
  });
});

describe("the rows on a card", () => {
  const rows: Row[] = [
    { id: rowId("made", "from"), note: "two\nlines" },
    { id: rowId("made", "other"), total: 1 },
  ];
  it("are read back as they were written, a broken line left out", () => {
    expect(readRows(writeRows(rows))).toEqual(rows);
    expect(readRows(`{"a": 1}\n{"a":\n[1]\n\nnull`)).toEqual([{ a: 1 }]);
  });
  it("say their columns, and the card each is from", () => {
    expect(columnsOf(rows)).toEqual(["note", "total"]);
    expect(rows.map(sourceOf)).toEqual(["from", "other"]);
  });
});
