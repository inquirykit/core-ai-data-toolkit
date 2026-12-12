import { describe, expect, it } from "vitest";
import { actionsBody, EXAMPLE, rowActions } from "./actions";

describe("a table's actions", () => {
  it("are an object of objects by name, or none", () => {
    expect(actionsBody(EXAMPLE)).toHaveProperty("actions.view", { inc: { views: 1 } });
    expect(actionsBody("  ")).toEqual({ actions: {} });
    expect(actionsBody("{")).toHaveProperty("error");
    expect(actionsBody("[]")).toHaveProperty("error");
    expect(actionsBody('{"view": 1}')).toEqual({ error: "view is an object: its set, inc, if, params or create" });
  });

  it("that change a row are those that make none", () => {
    const body = actionsBody(EXAMPLE);
    if ("error" in body) throw new Error(body.error);
    expect(rowActions(body.actions)).toEqual(["view", "publish", "rename"]);
  });
});
