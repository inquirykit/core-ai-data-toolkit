import { describe, expect, it } from "vitest";
import { actionsBody, EXAMPLE, paramsBody } from "./actions";

describe("a table's actions", () => {
  it("are an object of objects by name, or none", () => {
    expect(actionsBody(EXAMPLE)).toHaveProperty("actions.view", { inc: { views: 1 } });
    expect(actionsBody("  ")).toEqual({ actions: {} });
    expect(actionsBody("{")).toHaveProperty("error");
    expect(actionsBody("[]")).toHaveProperty("error");
    expect(actionsBody('{"view": 1}')).toEqual({ error: "view is an object: its if, params, set and inc" });
  });

  it("take params as an object, or none", () => {
    expect(paramsBody('{"title": "x"}')).toEqual({ params: { title: "x" } });
    expect(paramsBody("")).toEqual({ params: {} });
    expect(paramsBody('"x"')).toHaveProperty("error");
    expect(paramsBody("{")).toHaveProperty("error");
  });
});
