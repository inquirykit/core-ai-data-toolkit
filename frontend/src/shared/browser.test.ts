import { afterEach, describe, expect, it, vi } from "vitest";

import { downloadResponse, reloadForNewScripts } from "./browser";

describe("downloadResponse", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("saves the body under its name, as plain bytes whatever its type", async () => {
    const link = { href: "", download: "", click: vi.fn() };
    vi.stubGlobal("document", { createElement: () => link });
    const saved: Blob[] = [];
    vi.stubGlobal("URL", {
      createObjectURL: (blob: Blob) => {
        saved.push(blob);
        return "blob:saved";
      },
      revokeObjectURL: () => {},
    });

    const page = "<!doctype html><script>alert(1)</script>";
    await downloadResponse(new Response(page, { headers: { "Content-Type": "text/html; charset=utf-8" } }), "page.html");

    expect(link.click).toHaveBeenCalledOnce();
    expect(link.download).toBe("page.html");
    expect(link.href).toBe("blob:saved");
    // The object URL is of the page's origin: as text/html it could open as a page beside the key.
    expect(saved[0].type).toBe("application/octet-stream");
    expect(await saved[0].text()).toBe(page);
  });

  it("writes a large body to the file picked as it arrives, and saves nothing when none is", async () => {
    const written: string[] = [];
    const picked: string[] = [];
    const file = {
      createWritable: async () =>
        new WritableStream<Uint8Array>({ write: (chunk) => void written.push(new TextDecoder().decode(chunk)) }),
    };
    const link = vi.fn();
    vi.stubGlobal("showSaveFilePicker", async ({ suggestedName }: { suggestedName: string }) => (picked.push(suggestedName), file));
    vi.stubGlobal("document", { createElement: link });
    const large = { headers: { "Content-Length": String(65 * 1024 * 1024) } };
    await downloadResponse(new Response("a,b\n1,2\n", large), "rows.csv");
    expect(picked).toEqual(["rows.csv"]);
    expect(written.join("")).toBe("a,b\n1,2\n");

    vi.stubGlobal("showSaveFilePicker", async () => {
      throw new DOMException("closed", "AbortError");
    });
    await downloadResponse(new Response("never saved", large), "rows.csv");
    expect(link).not.toHaveBeenCalled();
    // A small one, or one of a size it does not tell, is saved as before, with no picker.
    vi.stubGlobal("showSaveFilePicker", vi.fn());
    vi.stubGlobal("URL", { createObjectURL: () => "blob:saved", revokeObjectURL: () => {} });
    const anchor = { href: "", download: "", click: vi.fn() };
    vi.stubGlobal("document", { createElement: () => anchor });
    await downloadResponse(new Response("small", { headers: { "Content-Length": "5" } }), "small.txt");
    await downloadResponse(new Response("streamed"), "export.csv");
    expect(anchor.click).toHaveBeenCalledTimes(2);
  });
});

describe("reloadForNewScripts", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("opens the page again once a minute at most, so a script that stays missing is no loop", () => {
    const stored = new Map<string, string>();
    vi.stubGlobal("sessionStorage", { getItem: (k: string) => stored.get(k) ?? null, setItem: (k: string, v: string) => stored.set(k, v) });
    const reload = vi.fn();
    vi.stubGlobal("location", { reload });
    reloadForNewScripts();
    reloadForNewScripts();
    expect(reload).toHaveBeenCalledOnce();
    stored.set("pages-reloaded-at", String(Date.now() - 61_000));
    reloadForNewScripts();
    expect(reload).toHaveBeenCalledTimes(2);
  });
});
