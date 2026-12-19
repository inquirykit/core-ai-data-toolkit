import { expect, test, type Locator, type Page } from "@playwright/test";
import { dataHash, PAGE_SAMPLES } from "../src/admin/data/data";

// The pages as a user opens them, against a service of their own (e2e/serve.sh): every /admin section in the menu and
// in its sections' tabs, every tab of its playground and the setup page load without an uncaught error, an error in the
// console or a reply the server failed (5xx). The sections and tabs are read from the page, so a new one is opened too,
// with no change here.

// e2e/serve.sh gives the service this key.
const ADMIN_KEY = "smoke-admin-key";

/** What goes wrong on the page from now on, each line naming where it was (``watch.at``). */
function watch(page: Page) {
  const state = { at: "", problems: [] as string[] };
  const note = (what: string) => state.problems.push(`${state.at}: ${what}`);
  page.on("pageerror", (error) => note(`uncaught ${error.message}`));
  page.on("console", (message) => {
    if (message.type() === "error") note(`console ${message.text()}`);
  });
  page.on("response", (response) => {
    if (response.status() >= 500) note(`${response.status()} ${response.request().method()} ${response.url()}`);
  });
  return state;
}

/** Until the page's loads are done (polls leave gaps long enough). */
const settle = (page: Page) => page.waitForLoadState("networkidle");

/** Open one part of a page with ``open``, which waits until it shows. A part that fails says what went wrong on the
 * page, which is why it did not show; one that shows must have had nothing go wrong. */
async function opens(seen: ReturnType<typeof watch>, at: string, open: () => Promise<void>) {
  seen.at = at;
  await test.step(at, async () => {
    try {
      await open();
    } catch (error) {
      const problems = seen.problems.length ? `\nWhat went wrong on the page:\n${seen.problems.join("\n")}` : "";
      throw new Error(`${at} did not open${problems}\n${error}`);
    }
    expect(seen.problems).toEqual([]);
  });
}

/** Sign in with the admin key on the form the page shows; it stays for the tab, the playground takes it too. */
async function signIn(page: Page) {
  await page.goto("/admin");
  const key = page.locator('input[type="password"][autocomplete="current-password"]');
  // The form is the whole page: no menu to open a section by before the key is taken.
  await expect(key).toBeVisible();
  await expect(page.locator("aside nav")).toHaveCount(0);
  await key.fill(ADMIN_KEY);
  await key.press("Enter");
  await expect(key).toBeHidden();
}

/** The /admin links in ``where``. */
const adminLinks = (where: Locator) => where.locator('a[href^="/admin#/"]').evaluateAll((links) => links.map((a) => a.getAttribute("href")!));

test("every /admin section in the menu, and in its sections' tabs, opens", async ({ page }) => {
  await signIn(page);
  const seen = watch(page);
  // The groups, and Settings apart at the bottom.
  const menu = page.locator("aside nav");
  const hrefs = await adminLinks(menu);
  expect(hrefs.length).toBeGreaterThan(5);
  const opened = new Set<string>();
  const open = async (link: Locator, href: string) => {
    opened.add(href);
    await opens(seen, href, async () => {
      await link.click();
      await expect(link).toHaveAttribute("aria-current", "page");
      await settle(page);
    });
  };
  for (const href of hrefs) {
    await open(menu.locator(`a[href="${href}"]`), href);
    // A section's tabs: links in the page's header, each a section of its own.
    const tabs = page.locator("header nav");
    for (const tab of await adminLinks(tabs)) {
      if (!opened.has(tab)) await open(tabs.locator(`a[href="${tab}"]`), tab);
    }
  }
  expect(opened).toContain("/admin#/keys");
  // What went wrong late, after its section had shown.
  expect(seen.problems).toEqual([]);
});

// The styles are read from the picker in Settings, so a new one is tried too. The reload is the test of the pages'
// <head>, which sets the style before the first paint.
test("every style is picked in Settings, and kept when the page is opened again", async ({ page }) => {
  await signIn(page);
  await page.goto("/admin#/settings");
  const seen = watch(page);
  const picker = page.getByRole("combobox", { name: "Style" });
  await picker.click();
  const styles = await page.getByRole("option").allTextContents();
  await page.keyboard.press("Escape");
  expect(styles.length).toBeGreaterThan(1);
  for (const style of styles) {
    await opens(seen, `the ${style} style`, async () => {
      await picker.click();
      await page.getByRole("option", { name: style, exact: true }).click();
      const html = page.locator("html");
      await expect(html).toHaveAttribute("data-style", style.toLowerCase());
      await page.reload();
      await expect(html).toHaveAttribute("data-style", style.toLowerCase());
      await expect(picker).toHaveText(style);
      await settle(page);
    });
  }
  expect(seen.problems).toEqual([]);
});

// Views a section's first page does not show, opened by their links: the editors and a case. A link that changes
// its form is one people may have kept, so this list changes with it.
const VIEWS = [
  "/admin#/servers/new",
  "/admin#/enrichers/new",
  "/admin#/enrichers/crtsh",
  "/admin#/remotes/new",
  "/admin#/remotes/new?preset=r2",
  "/admin#/evidence/inbox",
  "/admin#/evidence/_search?q=example",
  "/admin#/workflows/new",
  "/admin#/custom-nodes/new",
  "/admin#/playground/text",
  "/admin#/playground?model=org/some-chat-model",
];

test("the views behind a section's links open", async ({ page }) => {
  await signIn(page);
  const seen = watch(page);
  for (const view of VIEWS) {
    await opens(seen, view, async () => {
      await page.goto(view);
      await expect(page.locator("main")).not.toBeEmpty();
      await settle(page);
    });
  }
  expect(seen.problems).toEqual([]);
});

// The one form that takes a secret from the page: a hosted provider picked from its preset, its key pasted once and never
// shown again. Nothing here calls the service itself, so no network is needed.
test("a hosted provider is added with its API key, which is not shown again", async ({ page }) => {
  const secret = "sk-smoke-provider-key";
  await signIn(page);
  const seen = watch(page);
  await page.goto("/admin#/servers");
  const row = page.getByRole("row").filter({ hasText: "api.openai.com" });

  await opens(seen, "the OpenAI preset, saved with a key", async () => {
    await page.getByRole("button", { name: "OpenAI", exact: true }).click();
    // The form's code loads the first time one shows; it cannot be sent before that.
    await expect(page.getByRole("textbox", { name: "URL" })).toHaveValue("https://api.openai.com");
    await page.locator('input[autocomplete="new-password"]').fill(secret);
    await page.getByRole("button", { name: "Add", exact: true }).click();
    await expect(row).toContainText("saved");
  });
  // Added, so it is no longer offered.
  await expect(page.getByRole("button", { name: "OpenAI", exact: true })).toBeHidden();

  await opens(seen, "its form, without the key", async () => {
    await page.getByRole("button", { name: "Edit openai" }).click();
    await expect(page.getByText("A key is saved and is not shown.")).toBeVisible();
    await expect(page.locator('input[autocomplete="new-password"]')).toHaveValue("");
    await expect(page.locator("main")).not.toContainText(secret);
  });

  await opens(seen, "the key removed", async () => {
    await page.getByRole("button", { name: "Remove key" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Remove" }).click();
    await expect(row).toContainText("none");
  });
  expect(seen.problems).toEqual([]);
});

// An engine of the file (e2e/serve.sh writes it) is picked and its fields filled in a form made from their JSON Schema.
test("a model is added on an engine by filling in its fields, and another name for it", async ({ page }) => {
  const weights = `${process.env.TMPDIR ?? "/tmp"}/ai-toolkit-smoke/models/m.gguf`;
  await signIn(page);
  const seen = watch(page);
  await page.goto("/admin#/servers/new");

  await opens(seen, "the engine's fields, tested and saved", async () => {
    await page.getByPlaceholder("qwen3.5-4b").fill("smoke/on-engine");
    await page.getByRole("combobox", { name: "Backend: kind" }).click();
    await page.getByRole("option", { name: /^Engine/ }).click();
    await page.getByRole("combobox", { name: "Backend: engine" }).click();
    await page.getByRole("option", { name: /^smoke/ }).click();
    await page.getByRole("textbox", { name: "model*", exact: true }).fill(weights);
    await page.getByRole("button", { name: "Test" }).click();
    await expect(page.getByText("can serve")).toBeVisible();
    await page.getByRole("button", { name: "Create" }).click();
    await expect(page).toHaveURL(/#\/servers\/model\/smoke%2Fon-engine$/);
    await expect(page.getByRole("textbox", { name: "model*", exact: true })).toHaveValue(/m\.gguf$/);
  });

  await opens(seen, "another name for it, with a default prompt", async () => {
    await page.goto("/admin#/servers/new");
    await page.getByPlaceholder("qwen3.5-4b").fill("smoke/ocr");
    await page.getByRole("combobox", { name: "Backend: kind" }).click();
    await page.getByRole("option", { name: /^Same as/ }).click();
    await page.getByPlaceholder("qwen3-vl-4b").fill("smoke/on-engine");
    await page.getByRole("textbox", { name: "Defaults" }).fill('{"text": "OCR:"}');
    await page.getByRole("button", { name: "Test" }).click();
    await expect(page.getByText("can serve")).toBeVisible();
    await page.getByRole("button", { name: "Create" }).click();
    await expect(page).toHaveURL(/#\/servers\/model\/smoke%2Focr$/);
    await expect(page.getByPlaceholder("qwen3-vl-4b")).toHaveValue("smoke/on-engine");
  });
  expect(seen.problems).toEqual([]);
});

test("a client key is made, shown once, opens the client routes, is limited to some tables, and is revoked", async ({ page }) => {
  await signIn(page);
  const seen = watch(page);
  await page.goto("/admin#/keys");
  const name = `smoke-worker-${Date.now()}`;
  let token = "";

  await opens(seen, "a new key, its token shown once", async () => {
    await page.getByRole("textbox", { name: "Name" }).fill(name);
    await page.getByRole("button", { name: "Make key" }).click();
    token = await page.getByRole("textbox", { name: "The new key" }).inputValue();
    expect(token).toMatch(/^aitk_[0-9a-f]{8}_/);
    await expect(page.getByRole("row").filter({ hasText: name })).toContainText("Live");
  });
  expect((await page.request.get("/tasks", { headers: { Authorization: `Bearer ${token}` } })).status()).toBe(200);
  expect((await page.request.get("/admin/keys", { headers: { Authorization: `Bearer ${token}` } })).status()).toBe(401);

  await opens(seen, "the key limited to reading the default workspace", async () => {
    await page.getByRole("button", { name: "Done" }).click();
    await page.getByRole("row").filter({ hasText: name }).getByRole("button", { name: `Change what ${name} may reach` }).click();
    const dialog = page.getByRole("dialog");
    await dialog.getByRole("checkbox", { name: "Only these tables" }).click();
    await dialog.getByRole("textbox", { name: "Workspace and table" }).fill("default.*");
    await dialog.getByRole("button", { name: "Save" }).click();
    await expect(dialog).toBeHidden();
    await expect(page.getByRole("row").filter({ hasText: name })).toContainText("1 table entry");
  });
  const bearer = { Authorization: `Bearer ${token}` };
  expect((await page.request.get("/db/default", { headers: bearer })).status()).toBe(200);
  expect((await page.request.post("/db/default/smoke_rows", { headers: bearer, data: { id: "a" } })).status()).toBe(403);

  await opens(seen, "the key revoked, its token gone from the page", async () => {
    await expect(page.locator("main")).not.toContainText(token);
    await page.getByRole("row").filter({ hasText: name }).getByRole("button", { name: "Revoke" }).click();
    await page.getByRole("alertdialog").getByRole("button", { name: "Revoke" }).click();
    await expect(page.getByRole("row").filter({ hasText: name })).toContainText("Revoked");
  });
  expect((await page.request.get("/tasks", { headers: { Authorization: `Bearer ${token}` } })).status()).toBe(401);
  expect(seen.problems).toEqual([]);
});

// The Data section's pages are not in the menu: a workspace holding one of each thing is seeded, and a location of each
// kind of page (data.ts's PAGE_SAMPLES, which tsc holds to its kinds) is opened.
test("every kind of page of the Data section opens", async ({ page, request }) => {
  const headers = { "X-API-Key": ADMIN_KEY };
  const ok = async (call: Promise<{ ok(): boolean; status(): number; text(): Promise<string> }>) => {
    const r = await call;
    expect(r.ok(), `${r.status()} ${await r.text()}`).toBe(true);
  };
  await request.post("/db", { headers, data: { name: "smoke_pages" } });
  await ok(request.put("/db/smoke_pages/people/_bulk", { headers, data: { rows: [{ id: "ann", name: "Ann" }, { id: "bob", name: "Bob" }] } }));
  await ok(request.put("/db/smoke_pages/_edges", { headers, data: { edges: [{ type: "knows", from: "people/ann", to: "people/bob" }] } }));
  await ok(
    request.put("/db/smoke_pages/_views/latest", {
      headers,
      data: { name: "latest", label: "Latest people", source: { kind: "rows", table: "people", sort: "-id", limit: 5 }, display: { type: "table" } },
    }),
  );
  await ok(request.put("/db/smoke_pages/_dashboards/main", { headers, data: { name: "main", title: "Main", refresh_s: 30, items: [{ view: "latest", width: 6 }] } }));

  await signIn(page);
  const seen = watch(page);
  const names = { workspace: "smoke_pages", table: "people", edge: "knows", view: "latest", dashboard: "main" };
  for (const [kind, samples] of Object.entries(PAGE_SAMPLES)) {
    for (const loc of samples(names)) {
      const hash = dataHash(loc);
      await opens(seen, `Data ${kind} ${hash}`, async () => {
        await page.goto(`/admin${hash}`);
        await expect(page.locator("main")).toBeVisible();
        await settle(page);
      });
    }
  }
});

test("a workspace in the Data section's picker counts what it holds by kind, and lists it on hover", async ({ page, request }) => {
  const headers = { "X-API-Key": ADMIN_KEY };
  await request.post("/db", { headers, data: { name: "smoke_kinds" } });
  for (const data of [{ name: "people" }, { name: "deals" }, { name: "scans", bucket: true }]) await request.post("/db/smoke_kinds", { headers, data });
  await signIn(page);
  const seen = watch(page);
  await opens(seen, "Hover a workspace's counts", async () => {
    await page.goto(`/admin${dataHash({ workspace: "default" })}`);
    await page.getByTitle("Switch workspace, or find a table").click();
    await page.getByRole("link", { name: "smoke_kinds" }).getByRole("img", { name: "2 tables, 1 bucket", exact: true }).hover();
    await expect(page.getByRole("group", { name: "Tables" }).getByRole("link", { name: "people" })).toBeVisible();
    // A link in the card opens its page, and closes the card and the picker.
    await page.getByRole("group", { name: "Buckets" }).getByRole("link", { name: "scans" }).click();
    await expect(page).toHaveURL(/#\/data\/smoke_kinds\/scans$/);
    await expect(page.getByLabel("Find a table or workspace")).toBeHidden();
  });
});

test("Escape in the workspace picker's search clears it, and closes the picker once it is empty", async ({ page }) => {
  await signIn(page);
  await page.goto(`/admin${dataHash({ workspace: "default" })}`);
  // Whether it is open is read off the switcher: a picker that is closing still shows its search for a moment.
  const switcher = page.getByTitle("Switch workspace, or find a table");
  await switcher.click();
  const search = page.getByLabel("Find a table or workspace");
  await search.fill("nothing_named_this");
  await search.press("Escape");
  await expect(search).toHaveValue("");
  await expect(switcher).toHaveAttribute("aria-expanded", "true");
  await search.press("Escape");
  await expect(switcher).toHaveAttribute("aria-expanded", "false");
});

test("a CSV is imported on a table's page, filtered and exported", async ({ page, request }) => {
  await request.post("/db", { headers: { "X-API-Key": ADMIN_KEY }, data: { name: "smoke_import" } });
  await signIn(page);
  const seen = watch(page);
  await opens(seen, "Import a CSV", async () => {
    await page.goto(`/admin${dataHash({ workspace: "smoke_import", table: "goods" })}`);
    await page.getByLabel("File of rows to import").setInputFiles({ name: "goods.csv", mimeType: "text/csv", buffer: Buffer.from("name,price\npen,2\nink,9\nbad,x\n") });
    // Its line says what it did once it ends, and the rows load again.
    await expect(page.getByRole("list", { name: "Imports" })).toContainText("3 rows written", { timeout: 15000 });
    await expect(page.getByRole("cell", { name: "ink", exact: true })).toBeVisible();
  });
  await opens(seen, "Filter by price and export", async () => {
    await page.getByLabel("Field").fill("price");
    await page.getByLabel("Compare").click();
    await page.getByRole("option", { name: ">", exact: true }).click();
    await page.getByLabel("Value").fill("5");
    await page.getByRole("button", { name: "Filter" }).click();
    await expect(page.getByText("price > 5")).toBeVisible();
    await expect(page.getByRole("cell", { name: "pen", exact: true })).toBeHidden();
    const saved = page.waitForEvent("download");
    await page.getByRole("button", { name: "CSV" }).click();
    expect((await saved).suggestedFilename()).toBe("goods.csv");
  });
});

test("a table's action is saved on its Actions page and run on a row", async ({ page, request }) => {
  const headers = { "X-API-Key": ADMIN_KEY };
  await request.post("/db", { headers, data: { name: "smoke_actions" } });
  await request.post("/db/smoke_actions", { headers, data: { name: "posts", fields: [{ name: "views", type: "integer" }] } });
  await request.put("/db/smoke_actions/posts/p1", { headers, data: { views: 4 } });
  await signIn(page);
  const seen = watch(page);
  await opens(seen, "Save an action and run it", async () => {
    await page.goto(`/admin${dataHash({ workspace: "smoke_actions", table: "posts", view: "actions" })}`);
    await page.getByLabel("Actions", { exact: true }).fill('{"view": {"inc": {"views": 1}}}');
    await page.getByRole("button", { name: "Save actions" }).click();
    await expect(page.getByText("Saved the actions of posts.")).toBeVisible();
    await page.getByLabel("Row id").fill("p1");
    await page.getByRole("button", { name: "Run on the row" }).click();
    await expect(page.getByText('"views": 5')).toBeVisible();
  });
  await opens(seen, "Run an action from a row's editor", async () => {
    await page.goto(`/admin${dataHash({ workspace: "smoke_actions", table: "posts", row: "p1" })}`);
    const editor = page.getByRole("dialog");
    await expect(editor.getByText("Run an action")).toBeVisible();
    await editor.getByRole("button", { name: "Run on this row" }).click();
    await expect(page.getByText("Ran view.")).toBeVisible();
    await expect(editor.getByLabel("Row as JSON")).toContainText('"views": 6');
  });
  await opens(seen, "Make a row by a create action", async () => {
    await page.goto(`/admin${dataHash({ workspace: "smoke_actions", table: "posts", view: "actions" })}`);
    await page.getByLabel("Actions", { exact: true }).fill('{"view": {"inc": {"views": 1}}, "add": {"create": true, "set": {"id": "made", "views": 0, "title": {"$param": "title"}}}}');
    await page.getByRole("button", { name: "Save actions" }).click();
    await expect(page.getByText("Saved the actions of posts.")).toBeVisible();
    await page.getByRole("combobox", { name: "Action" }).click();
    await page.getByRole("option", { name: "add" }).click();
    await expect(page.getByLabel("Row id")).toHaveCount(0);
    // title is no declared field, so its parameter takes any value: text not JSON is that text.
    await page.getByLabel("title", { exact: true }).fill("Hello");
    await page.getByRole("button", { name: "Make a row" }).click();
    // The made row, not the editor, whose action holds the same text.
    await expect(page.locator("pre")).toContainText('"id": "made"');
    await expect(page.locator("pre")).toContainText('"title": "Hello"');
  });
});

test("files dropped on a page open a desk: versions, a step, a bucket made for one, sending, and the desk opened again", async ({ page, request }) => {
  const headers = { "X-API-Key": ADMIN_KEY };
  await request.post("/db", { headers, data: { name: "smoke_upload" } });
  await request.post("/db/smoke_upload", { headers, data: { name: "photos", bucket: true } });
  await request.post("/db/smoke_upload", { headers, data: { name: "people", fields: [{ name: "name", type: "string" }, { name: "email", type: "string" }] } });
  await signIn(page);
  const seen = watch(page);
  const card = (name: string) => page.locator(".react-flow__node").filter({ has: page.getByTitle(name, { exact: true }) });
  const target = (name: string) => card(name).getByRole("button", { name: /^(Target:|Not stored|No target)/ });
  await opens(seen, "Drop an image and rows on the overview", async () => {
    await page.goto("/admin#/overview");
    await settle(page);
    // Files dragged in from outside the page, as a desktop would.
    const files = await page.evaluateHandle(() => {
      const t = new DataTransfer();
      const canvas = document.createElement("canvas");
      [canvas.width, canvas.height] = [1200, 800];
      const c = canvas.getContext("2d")!;
      // A photo's grain, which a PNG keeps every bit of and WebP does not.
      const image = c.createImageData(1200, 800);
      for (let i = 0; i < image.data.length; i += 4) {
        const n = (i * 2654435761) >>> 24;
        image.data.set([(i / 4800) % 255, 120 + (n % 40), 200 - (n % 60), 255], i);
      }
      c.putImageData(image, 0, 0);
      const png = Uint8Array.from(atob(canvas.toDataURL("image/png").split(",")[1]), (ch) => ch.charCodeAt(0));
      t.items.add(new File([png], "sun.png", { type: "image/png" }));
      t.items.add(new File(["name,email\nAnn,ann@example.com\nBob,bob@example.com\n"], "people-may.csv", { type: "text/csv" }));
      t.items.add(new File(["Call Ann back on Monday.\n"], "notes.txt", { type: "text/plain" }));
      return t;
    });
    await page.dispatchEvent("body", "dragenter", { dataTransfer: files });
    await page.dispatchEvent("body", "drop", { dataTransfer: files });
    await expect(page).toHaveURL(/#\/desk\/[0-9a-f]+$/);
    await expect(page.getByRole("button", { name: "3 without a target" })).toBeVisible();
    await expect(target("notes.txt")).toContainText("Not stored: choose a target");
    await expect(page.getByRole("button", { name: "Nothing to send" })).toBeDisabled();
  });
  await opens(seen, "Take the places suggested for them: one on its card, the other with all that have none", async () => {
    await page.getByRole("button", { name: "Use the target suggested for sun.png: smoke_upload / photos" }).click();
    await expect(target("sun.png")).toContainText("photos");
    await page.getByRole("button", { name: "2 without a target" }).click();
    await page.getByRole("button", { name: /^Use smoke_upload \/ people/ }).click();
    await page.keyboard.press("Escape");
    await expect(target("people-may.csv")).toContainText("people");
  });
  await opens(seen, "Add a smaller version of the image", async () => {
    await page.getByRole("button", { name: "Add a version of sun.png" }).click();
    await page.getByRole("menuitem", { name: /^Smaller/ }).click();
    await expect(card("sun.png").getByRole("tab", { name: "Smaller" })).toHaveAttribute("aria-selected", "true");
    await expect(card("sun.png")).toContainText("smaller", { timeout: 30000 });
  });
  await opens(seen, "Take out the words of the notes, on a card of their own", async () => {
    await card("notes.txt").hover();
    await page.getByRole("button", { name: "Make something from notes.txt" }).click();
    await page.getByRole("menuitem", { name: /^Take out its text/ }).click();
    await expect(card("notes text.txt").getByRole("textbox")).toHaveValue(/Call Ann back on Monday/);
    await expect(target("notes text.txt")).toContainText("No target: choose one");
    await expect(page.locator(".react-flow__edge")).toHaveCount(1);
  });
  await opens(seen, "Put the notes in a new bucket of the workspace", async () => {
    // The panel closed, the whole desk is in view again.
    await page.getByRole("button", { name: "Close", exact: true }).click();
    await page.getByTitle("See all of it").click();
    await target("notes.txt").click();
    await page.getByRole("menuitem", { name: "New bucket…" }).click();
    const dialog = page.getByRole("dialog");
    await dialog.getByLabel("Workspace").selectOption("smoke_upload");
    // The workspace's own buckets are named, so a name another workspace has is not taken for this one's.
    await expect(dialog).toContainText("Buckets in smoke_upload: photos");
    await dialog.getByLabel("Name").fill("photos");
    await expect(dialog.getByRole("button", { name: "Use smoke_upload / photos" })).toBeVisible();
    await dialog.getByLabel("Name").fill("notes");
    await dialog.getByRole("button", { name: "Make the bucket" }).click();
    await expect(dialog).toBeHidden();
    // Made at once, empty: the file goes up into it with the others.
    await expect(target("notes.txt")).toContainText("notes");
    const made = (await (await request.get("/db/smoke_upload", { headers })).json()).tables.find((t: { name: string }) => t.name === "notes");
    expect(made).toMatchObject({ bucket: true, count: 0 });
  });
  await opens(seen, "Send them", async () => {
    await page.getByRole("button", { name: /^Send 3 cards/ }).click();
    for (const name of ["sun.png", "people-may.csv", "notes.txt"]) await expect(target(name)).toContainText("Sent", { timeout: 30000 });
  });
  await opens(seen, "Open the desk again", async () => {
    await expect(page.getByText("4 cards · Saved")).toBeVisible();
    await page.reload();
    await expect(card("sun.png").locator("img")).toBeVisible();
    await expect(target("sun.png")).toContainText("Sent");
    await expect(card("notes text.txt").getByRole("textbox")).toHaveValue(/Call Ann back on Monday/);
  });
  await opens(seen, "Rename the desk, open and not, and leave a name as it was with Escape", async () => {
    const id = page.url().split("/").pop()!;
    const list = page.getByRole("region", { name: "Desks" });
    const row = (title: string) => list.getByRole("link", { name: title });
    const field = page.getByLabel("The desk's name");
    const saved = async () => (await (await request.get(`/desks/${id}`, { headers })).json()) as { title: string; nodes: unknown[] };
    await page.getByTitle("Rename the desk").click();
    await field.fill("Spring");
    await field.press("Enter");
    await expect(row("Spring")).toBeVisible();
    await page.getByTitle("Rename the desk").click();
    await field.fill("Not this");
    await field.press("Escape");
    await expect(page.getByTitle("Rename the desk")).toHaveText("Spring");
    // From the list, the one that is open: the header says it too, and it is saved with its cards.
    await row("Spring").hover();
    await list.getByRole("button", { name: "Rename Spring" }).click();
    await field.fill("Summer");
    await field.press("Enter");
    await expect(page.getByTitle("Rename the desk")).toHaveText("Summer");
    await expect.poll(async () => (await saved()).title).toBe("Summer");
    // One that is not open.
    await page.goto("/admin#/desk");
    await expect(page.getByText("Drop files anywhere to start a desk")).toBeVisible();
    await row("Summer").hover();
    await list.getByRole("button", { name: "Rename Summer" }).click();
    await field.fill("Autumn");
    await field.press("Enter");
    await row("Autumn").click();
    await expect(page.getByTitle("Rename the desk")).toHaveText("Autumn");
    expect((await saved()).nodes).toHaveLength(4);
    await expect(page.getByText("4 cards · Saved")).toBeVisible();
  });
  const photo = (await (await request.get("/db/smoke_upload/photos", { headers })).json()).rows[0];
  expect(photo).toMatchObject({ name: "sun.webp", content_type: "image/webp" });
  expect(photo.original_sha256).toHaveLength(64);
  await expect.poll(async () => (await (await request.get("/db/smoke_upload/people/_count", { headers })).json()).count).toBe(2);
  expect((await (await request.get("/db/smoke_upload/notes", { headers })).json()).rows[0]).toMatchObject({ name: "notes.txt" });
});

// A workspace's views and dashboards hold nothing until made: these are seeded through the API, as an admin would, and
// opened as a reader would: the dashboard, then each of its views.
test("a dashboard of views and its views open", async ({ page, request }) => {
  const headers = { "X-API-Key": ADMIN_KEY };
  const ok = async (call: Promise<{ ok(): boolean; status(): number; text(): Promise<string> }>) => {
    const r = await call;
    expect(r.ok(), `${r.status()} ${await r.text()}`).toBe(true);
  };
  await request.post("/db", { headers, data: { name: "smoke_views", label: "Views of the smoke test" } });
  const rows = ["north", "south", "east", "north", "south", "north"].map((region, i) => ({ id: `o${i}`, region, year: 2025 + (i % 2), total: 10 * (i + 1) }));
  // Declared, so the view's SQL reads them as columns (a table's undeclared fields are in _rest).
  const fields = [{ name: "region", type: "string" }, { name: "year", type: "integer" }, { name: "total", type: "integer" }];
  await ok(request.put("/db/smoke_views/orders/_schema", { headers, data: { fields } }));
  await ok(request.put("/db/smoke_views/orders/_bulk", { headers, data: { rows } }));
  await ok(
    request.put("/db/smoke_views/_views/by_region", {
      headers,
      data: {
        name: "by_region",
        label: "Sales by region",
        source: { kind: "sql", query: "SELECT region, sum(total) AS total FROM orders WHERE year = $year GROUP BY region ORDER BY region" },
        params: { type: "object", properties: { year: { type: "integer", enum: [2025, 2026], default: 2025 } } },
        display: { type: "bar", x: "region", y: ["total"] },
      },
    }),
  );
  await ok(
    request.put("/db/smoke_views/_views/latest", {
      headers,
      data: { name: "latest", label: "Latest orders", source: { kind: "rows", table: "orders", sort: "-id", limit: 5 }, display: { type: "table" } },
    }),
  );
  await ok(
    request.put("/db/smoke_views/_dashboards/sales", {
      headers,
      data: {
        name: "sales",
        title: "Sales",
        params: { type: "object", properties: { year: { type: "integer", enum: [2025, 2026], default: 2025 } } },
        refresh_s: 30,
        items: [
          { view: "by_region", width: 8 },
          { view: "latest", width: 4 },
        ],
      },
    }),
  );

  await signIn(page);
  const seen = watch(page);
  await opens(seen, "the dashboard", async () => {
    await page.goto("/admin#/data/smoke_views/_dashboards/sales?year=2026");
    await expect(page.getByText("Refreshes every 30 s")).toBeVisible();
    await expect(page.locator("canvas").first()).toBeVisible();
    await expect(page.getByRole("cell", { name: "o5" })).toBeVisible();
    await settle(page);
  });
  await opens(seen, "a view of it", async () => {
    await page.goto("/admin#/data/smoke_views/_views/by_region?year=2025");
    await expect(page.getByText(/^Ran at/)).toBeVisible();
    await expect(page.locator("canvas").first()).toBeVisible();
    await settle(page);
  });
  await opens(seen, "a new view's editor", async () => {
    await page.goto("/admin#/data/smoke_views/_views/_new");
    await expect(page.getByLabel("View name")).toBeVisible();
    await settle(page);
  });
  expect(seen.problems).toEqual([]);
});

// Tables joined by a table ref, made through the API: a ref's cell shows the row it names by name, a link opening that
// row; the row named counts the rows naming it, a link to them; a row's editor picks the row its ref names; the
// workspace's diagram draws the two tables and the ref's line.
test("table refs show rows by name, link both ways, pick rows and are drawn", async ({ page, request }) => {
  const headers = { "X-API-Key": ADMIN_KEY };
  const ok = async (call: Promise<{ ok(): boolean; status(): number; text(): Promise<string> }>) => {
    const r = await call;
    expect(r.ok(), `${r.status()} ${await r.text()}`).toBe(true);
  };
  await request.post("/db", { headers, data: { name: "smoke_refs", label: "Table refs of the smoke test" } });
  await request.post("/db/smoke_refs", { headers, data: { name: "customers", fields: [{ name: "name", type: "string" }] } });
  await ok(request.put("/db/smoke_refs/customers/_bulk", { headers, data: { rows: [{ id: "c1", name: "Ada" }, { id: "c2", name: "Bo" }] } }));
  await request.post("/db/smoke_refs", { headers, data: { name: "orders", fields: [{ name: "customer", type: "ref", to: "customers" }] } });
  await ok(request.put("/db/smoke_refs/orders/_bulk", { headers, data: { rows: [{ id: "o1", customer: "c1" }, { id: "o2", customer: "c1" }] } }));

  await signIn(page);
  const seen = watch(page);
  const dialog = page.getByRole("dialog");
  await opens(seen, "the row a ref names, from its name", async () => {
    await page.goto("/admin#/data/smoke_refs/orders");
    await page.getByRole("row", { name: /o1/ }).getByRole("link", { name: "Ada" }).click();
    await expect(dialog.getByRole("heading", { name: "c1" })).toBeVisible();
    await expect(dialog.getByRole("link", { name: /orders/ })).toHaveText(/orders\s*2/);
    await settle(page);
  });
  await opens(seen, "the rows naming a row, from their count", async () => {
    await page.keyboard.press("Escape");
    await page.getByRole("row", { name: /c1/ }).getByRole("link", { name: "2" }).click();
    await expect(page).toHaveURL(/orders\?customer=c1$/);
    await expect(page.getByRole("row")).toHaveCount(3);
    await settle(page);
  });
  await opens(seen, "a row picked in a row's editor", async () => {
    await page.getByRole("row", { name: /o2/ }).click();
    await dialog.getByRole("button", { name: "Change" }).click();
    await dialog.getByLabel("Find a row of customers").fill("bo");
    await dialog.getByRole("list", { name: "Rows of customers" }).getByRole("button", { name: /Bo/ }).click();
    await dialog.getByRole("button", { name: "Save" }).click();
    await expect(dialog).toBeHidden();
    await settle(page);
  });
  expect((await (await request.get("/db/smoke_refs/orders/o2", { headers })).json()).customer).toBe("c2");
  await opens(seen, "the workspace's diagram", async () => {
    await page.goto("/admin#/data/smoke_refs");
    await page.getByRole("link", { name: "Diagram" }).click();
    await expect(page.locator(".react-flow__node")).toHaveCount(2);
    await expect(page.locator(".react-flow__edge")).toHaveCount(1);
    await page.getByTestId("rf__node-customers").click();
    await expect(page).toHaveURL(/#\/data\/smoke_refs\/customers$/);
    await settle(page);
  });
});

// A workflow made through the API, as an admin would, opened on its canvas and tried on its table's rows: the dry run's
// rows label its edges, and its node shows them in its panel.
test("a workflow opens on its canvas and its dry run labels the edges", async ({ page, request }) => {
  const headers = { "X-API-Key": ADMIN_KEY };
  await request.post("/db", { headers, data: { name: "smoke_flow", label: "Workflows of the smoke test" } });
  const rows = [5, 15, 25, 35].map((total, i) => ({ id: `r${i}`, total }));
  const put = await request.put("/db/smoke_flow/orders/_bulk", { headers, data: { rows } });
  expect(put.ok(), await put.text()).toBe(true);
  const made = await request.post("/workflows", {
    headers,
    data: {
      name: "Big orders",
      nodes: [
        { id: "A", type: "table.read", settings: { workspace: "smoke_flow", table: "orders" } },
        { id: "Q", type: "sql", settings: { workspace: "smoke_flow", query: "SELECT *, total * 2 AS doubled FROM rows" } },
        { id: "B", type: "if", settings: { condition: "total > `20`" } },
        { id: "C", type: "table.write", settings: { workspace: "smoke_flow", table: "big" } },
      ],
      edges: [
        { source: "A", target: "Q" },
        { source: "Q", target: "B" },
        { source: "B", output: "true", target: "C" },
      ],
    },
  });
  expect(made.ok(), await made.text()).toBe(true);
  const { id } = (await made.json()) as { id: string };

  await signIn(page);
  const seen = watch(page);
  await opens(seen, "the workflow's canvas", async () => {
    await page.goto(`/admin#/workflows/${id}`);
    await expect(page.locator(".react-flow__node")).toHaveCount(4);
    await expect(page.locator(".react-flow__edge")).toHaveCount(3);
    await settle(page);
  });
  await opens(seen, "its dry run", async () => {
    await page.getByRole("button", { name: "Dry run" }).click();
    await expect(page.locator(".react-flow__edge-text").filter({ hasText: "4 rows" })).toHaveCount(2);
    await expect(page.locator(".react-flow__edge-text").filter({ hasText: "2 rows" })).toBeVisible();
    await page.locator(".react-flow__node", { hasText: "IF" }).click();
    await expect(page.getByText("Rows as they left it")).toBeVisible();
    // A SQL node's query is a box of lines.
    await page.locator(".react-flow__node", { hasText: "SQL" }).click();
    await expect(page.locator("textarea")).toHaveValue(/total \* 2 AS doubled/);
    // A Script node's Python is in the code editor.
    await page.getByRole("navigation", { name: "Node types" }).getByRole("button", { name: "Script" }).click();
    const code = page.getByRole("textbox", { name: "Code" });
    await code.click();
    await page.keyboard.type("def run(rows):");
    await expect(code).toContainText("def run(rows):");
    await settle(page);
  });
  expect(seen.problems).toEqual([]);
});

// An eval run made through the API, of a model that cannot load here (the Hub is offline), opened on its page: its
// summary, its items a page at a time and the dataset's other runs load without an error.
test("an eval run opens on its page", async ({ page, request }) => {
  const headers = { "X-API-Key": ADMIN_KEY };
  const madeDataset = await request.post("/admin/datasets", { headers, data: { name: "Smoke evals" } });
  expect(madeDataset.ok(), await madeDataset.text()).toBe(true);
  const dataset = (await madeDataset.json()) as { id: string };
  const examples = [{ input: { text: "great" }, reference: "positive" }, { input: { text: "awful" }, reference: "negative" }];
  await request.post(`/admin/datasets/${dataset.id}/examples`, { headers, data: { examples } });
  const madeRun = await request.post("/admin/runs", {
    headers,
    data: { dataset_id: dataset.id, model_id: "smoke/no-such-model", task: "text-classification" },
  });
  expect(madeRun.ok(), await madeRun.text()).toBe(true);
  const run = (await madeRun.json()) as { id: string };

  await signIn(page);
  const seen = watch(page);
  await opens(seen, "the run's page", async () => {
    await page.goto(`/admin#/evals/${dataset.id}/runs/${run.id}`);
    await expect(page.getByRole("link", { name: "Smoke evals", exact: true })).toBeVisible();
    await expect(page.getByText("smoke/no-such-model", { exact: true })).toBeVisible();
    await settle(page);
  });
  expect(seen.problems).toEqual([]);
});

test("a text's entities are marked by selecting them in the Label tab", async ({ page, request }) => {
  const headers = { "X-API-Key": ADMIN_KEY };
  const made = await request.post("/admin/datasets", { headers, data: { name: "Smoke entities" } });
  const dataset = (await made.json()) as { id: string };
  await request.patch(`/admin/datasets/${dataset.id}`, { headers, data: { labels: ["PER", "LOC"] } });
  // The emoji is two UTF-16 units and one code point: the places saved are code points, as the API counts.
  const text = "😀 Ada lives in Paris";
  await request.post(`/admin/datasets/${dataset.id}/examples`, { headers, data: { examples: [{ input: { text }, task: "token-classification" }] } });

  await signIn(page);
  const seen = watch(page);
  await opens(seen, "the Label tab", async () => {
    await page.goto(`/admin#/evals/${dataset.id}`);
    await page.getByRole("tab", { name: "Label" }).click();
    await expect(page.getByLabel("Text: select an entity")).toBeVisible();
  });
  const box = page.getByLabel("Text: select an entity");
  /** Select ``word`` in the text, as a mouse would, wherever the marks have cut it. */
  const select = (word: string) =>
    box.evaluate((root, word) => {
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        const at = node.textContent?.indexOf(word) ?? -1;
        if (at < 0) continue;
        const range = document.createRange();
        range.setStart(node, at);
        range.setEnd(node, at + word.length);
        getSelection()?.removeAllRanges();
        getSelection()?.addRange(range);
        root.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
        return;
      }
    }, word);
  // As a user does, into the text (off the tab, whose Enter is its own).
  await box.click();
  await select(" Paris"); // the space is not the entity's
  await page.keyboard.press("2");
  await select("Ada");
  await page.keyboard.press("1");
  await expect(page.getByRole("list", { name: "Entities" }).getByRole("listitem")).toHaveCount(2);
  await page.keyboard.press("Enter");
  await expect(page.getByText("Every example has a reference")).toBeVisible();
  const examples = (await (await request.get(`/admin/datasets/${dataset.id}/examples`, { headers })).json()) as {
    examples: { reference: unknown }[];
  };
  expect(examples.examples[0].reference).toEqual({
    entities: [
      { label: "PER", start: 2, end: 5, text: "Ada" },
      { label: "LOC", start: 15, end: 20, text: "Paris" },
    ],
  });
  expect(seen.problems).toEqual([]);
});

test("every playground tab opens", async ({ page }) => {
  await signIn(page);
  const seen = watch(page);
  const tabs = page.getByRole("tablist").first().getByRole("tab");
  await opens(seen, "/admin#/playground", async () => {
    await page.goto("/admin#/playground");
    await expect(tabs.first()).toBeVisible();
    await settle(page);
  });
  const count = await tabs.count();
  expect(count).toBeGreaterThan(1);
  for (let i = 0; i < count; i++) {
    const tab = tabs.nth(i);
    await opens(seen, `/admin#/playground, tab ${await tab.innerText()}`, async () => {
      await tab.click();
      await expect(tab).toHaveAttribute("aria-selected", "true");
      await settle(page);
    });
  }
  expect(seen.problems).toEqual([]);
});

// A chat reply, streamed by the page's own answer rather than a model: its Markdown drawn, and its chart block as a
// chart, both loaded the first time a reply shows.
test("a chat reply is drawn as Markdown, with its chart", async ({ page }) => {
  const chart = { type: "bar", x: "month", y: ["sales"], rows: [{ month: "Jan", sales: 120 }, { month: "Feb", sales: 150 }] };
  const pieces = ["**Sales** by month:\n\n| month | sales |\n|---|---|\n| Jan | 120 |\n\n", "```chart\n", JSON.stringify(chart), "\n```\n"];
  const events = [...pieces.map((content) => JSON.stringify({ choices: [{ delta: { content } }] })), "[DONE]"];
  await page.route("**/v1/chat/completions", (route) => route.fulfill({ contentType: "text/event-stream", body: events.map((e) => `data: ${e}\n\n`).join("") }));
  await signIn(page);
  const seen = watch(page);
  await opens(seen, "a chat reply", async () => {
    await page.goto("/admin#/playground?model=org/some-chat-model");
    const message = page.getByRole("textbox", { name: "Message" });
    await message.fill("Sales by month?");
    await message.press("Enter");
    const log = page.getByRole("region", { name: "Conversations" });
    await expect(log.locator("strong", { hasText: "Sales" })).toBeVisible();
    await expect(log.getByRole("cell", { name: "120" })).toBeVisible();
    await expect(log.getByRole("img", { name: "Bars of sales by month" })).toBeVisible();
    await settle(page);
  });
});

test("the setup page opens", async ({ page }) => {
  const seen = watch(page);
  await opens(seen, "/admin/setup", async () => {
    await page.goto("/admin/setup");
    await expect(page.locator("#root")).not.toBeEmpty();
    await settle(page);
  });
});
