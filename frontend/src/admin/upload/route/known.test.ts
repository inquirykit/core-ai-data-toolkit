import { describe, expect, it } from "vitest";
import type { Schemas } from "../../../shared/api";
import type { Dropped } from "../read/sniff";
import { lookupsOf } from "./known";
import type { Known } from "./rules";

const file = (id: string, over: Partial<Dropped> = {}): Dropped => ({ id, file: new File(["x"], id), name: id, ext: "", size: 1, group: "image", kind: "PNG image", told: "signature", facts: [], ready: true, sha256: `h-${id}`, ...over });
const known: Known = {
  here: {},
  workspaces: [{ name: "crm", tables: [{ name: "photos", bucket: true, graph: false, kept: null, vector: null }, { name: "inbox", bucket: true, graph: false, kept: null, vector: null }], managed: null, label: null, created: null, edges: [] } as Schemas["WorkspaceEntry"]],
  fields: new Map(),
  files: new Map(),
  catalog: {},
  newBuckets: [],
  fallback: null,
};

describe("lookupsOf", () => {
  it("asks each bucket once for every file it may hold: the rules' bucket and the admin's", () => {
    const files = [file("a"), file("b"), file("c", { sha256: undefined }), file("d")];
    const chosen = new Map([
      ["b", "bucket:crm/inbox"],
      ["d", "new-bucket:crm/scans"],
    ]);
    expect(lookupsOf(files, known, chosen, new Set(["a"]))).toEqual([
      { workspace: "crm", bucket: "photos", hashes: ["h-b", "h-d"] },
      { workspace: "crm", bucket: "inbox", hashes: ["h-b"] },
    ]);
  });
});
