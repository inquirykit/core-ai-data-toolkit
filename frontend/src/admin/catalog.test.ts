import { describe, expect, it } from "vitest";
import { catalogInfo, taskForId } from "./catalog";

const catalog = catalogInfo({ "text-classification": ["b/cls", "a/both"], "feature-extraction": ["a/both"] });

describe("catalogInfo", () => {
  it("keeps every task of an ID and the sorted IDs of each task", () => {
    expect(catalog.tasks).toEqual(["feature-extraction", "text-classification"]);
    expect(catalog.idsOf["text-classification"]).toEqual(["a/both", "b/cls"]);
    expect(catalog.tasksOf["a/both"]).toEqual(["text-classification", "feature-extraction"]);
  });
});

describe("taskForId", () => {
  it("keeps the chosen task while the ID is listed for it or not listed", () => {
    expect(taskForId(catalog, "a/both", "feature-extraction")).toBe("feature-extraction");
    expect(taskForId(catalog, "org/unlisted", "feature-extraction")).toBe("feature-extraction");
  });

  it("moves to the ID's first task when it is not listed for the chosen one", () => {
    expect(taskForId(catalog, " b/cls ", "feature-extraction")).toBe("text-classification");
  });
});
