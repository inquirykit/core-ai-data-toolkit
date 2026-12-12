import { describe, expect, it } from "vitest";
import { actionsBody, EXAMPLE } from "./actions";

describe("a table's actions", () => {
  it("are an object of objects by name, or none", () => {
    expect(actionsBody(EXAMPLE)).toHaveProperty("actions.view", { inc: { views: 1 } });
    expect(actionsBody("  ")).toEqual({ actions: {} });
    expect(actionsBody("{")).toHaveProperty("error");
    expect(actionsBody("[]")).toHaveProperty("error");
    expect(actionsBody('{"view": 1}')).toEqual({ error: "view is an object: its set, inc, if, params or create" });
  });

});
