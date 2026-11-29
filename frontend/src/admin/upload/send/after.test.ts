import { describe, expect, it } from "vitest";
import type { ApiClient, Schemas } from "../../../shared/api";
import { reading, readsOf, runAfter, type After } from "./after";

const workflow = (id: string, workspace: string, table: string, onlyNew = true) =>
  ({ id, name: id, nodes: [{ id: "read", type: "table.read", settings: { workspace, table, only_new: onlyNew } }, { id: "file", type: "file", settings: {} }] }) as unknown as Schemas["WorkflowInfo"];

describe("after the upload", () => {
  it("finds the workflows that read a bucket", () => {
    const all = [workflow("transcribe", "media", "calls"), workflow("describe", "media", "photos", false), workflow("other", "crm", "calls")];
    expect(reading(all, "media", "calls").map((w) => w.id)).toEqual(["transcribe"]);
    expect(readsOf(all[1])).toEqual({ workspace: "media", table: "photos", onlyNew: false });
  });

  it("starts the workflows of the places files went into, and says which could not start", async () => {
    const posted: string[] = [];
    const client = {
      post: async (_: string, init: { params: { path: { id: string } } }) => {
        if (init.params.path.id === "broken") throw new Error("Not found");
        posted.push(init.params.path.id);
        return {};
      },
    } as unknown as Pick<ApiClient, "post">;
    const after = new Map<string, After>([
      ["transcribe", { name: "Transcribe calls", place: "bucket:media/calls" }],
      ["describe", { name: "Describe photos", place: "bucket:media/photos" }],
      ["broken", { name: "Broken", place: "bucket:media/calls" }],
    ]);
    const ran = await runAfter(client, after, new Set(["bucket:media/calls"]));
    expect(posted).toEqual(["transcribe"]);
    expect(ran).toEqual({ started: ["Transcribe calls"], failed: ["Broken: Not found"] });
  });
});
