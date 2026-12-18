// The dialog that makes a workspace, which the workspace picker's New workspace opens; what the + of the sidebar's
// headings open: a dialog that makes a table (empty, or a sample's schema and rows) or
// a bucket of files, or one that makes a relationship; for Views, a menu of a new view or dashboard.
import { useState, type FormEvent } from "react";
import { LayoutDashboard, Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { Notice, Segmented, SubmitButton } from "../../shared/components";
import { WORKSPACES } from "../../shared/keys";
import { dataHash, NAME_INPUT, NEW_ENTRY, WORKSPACE_CHANGED } from "./data";
import { SAMPLES, sampleTransaction, type SampleKey } from "./samples";

/** Makes a workspace, with its name and a label, and opens it. */
export function NewWorkspaceDialog(props: { open: boolean; onOpenChange(open: boolean): void }) {
  const client = useApi();
  const [name, setName] = useState("");
  const [label, setLabel] = useState("");
  const create = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      return await client.post("/db", { body: { name: name.trim(), label: label.trim() || undefined } });
    },
    { notice: true, invalidates: [WORKSPACES] },
  );
  // The section opens a workspace the list names, so the new one opens once the list has loaded again.
  const submit = async (event: FormEvent) => {
    const made = await create.run(event);
    if (!made) return;
    setName("");
    setLabel("");
    props.onOpenChange(false);
    location.hash = dataHash({ workspace: made.name });
  };
  return (
    <Dialog
      open={props.open}
      onOpenChange={(next) => {
        if (next) create.clear();
        props.onOpenChange(next);
      }}
    >
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>New workspace</DialogTitle>
          <DialogDescription>A place for tables, their relationships and views. Clients write to it at /db/&lt;workspace&gt;/&lt;table&gt;.</DialogDescription>
        </DialogHeader>
        <form className="grid gap-3" onSubmit={submit}>
          <Input aria-label="Name of the new workspace" placeholder="crm" {...NAME_INPUT} required autoComplete="off" value={name} onChange={(e) => setName(e.target.value)} />
          <Input
            aria-label="Label of the new workspace"
            placeholder="Label (optional): what it holds, in words"
            maxLength={200}
            autoComplete="off"
            value={label}
            onChange={(e) => setLabel(e.target.value)}
          />
          <Notice notice={create.notice} />
          <DialogFooter>
            <SubmitButton busy={create.busy} icon={<Plus aria-hidden="true" />}>
              Create workspace
            </SubmitButton>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

/** What a dialog makes: a table (a graph table, as the API makes them), a bucket, or a relationship (an empty edge type). */
type Making = "table" | "bucket" | "edge";

const MAKING: Record<Making, { label: string; placeholder: string; button: string; hint: string }> = {
  table: {
    label: "Table",
    placeholder: "products",
    button: "Create table",
    hint: "Rows of data, each with an id, such as people or orders. Relationships can link its rows to others.",
  },
  bucket: {
    label: "Bucket",
    placeholder: "scans",
    button: "Create bucket",
    hint: "A table of files: upload them on its page, or a client posts each to /db/<workspace>/<bucket>/_files. Each file is a row (its name, size, SHA-256, type and time), its bytes on disk.",
  },
  edge: {
    label: "Relationship",
    placeholder: "works_at",
    button: "Create relationship",
    hint: "A kind of link between rows, such as works_at from people to companies. Each link can carry details of its own (a role, a date).",
  },
};
const TABLE_KINDS: [Making, string][] = [
  ["table", "Table"],
  ["bucket", "Bucket"],
];

/** What a new table starts with: no rows, or a sample's schema and rows (samples.ts). */
type Start = "empty" | SampleKey;
const START_OPTIONS = [["empty", "Empty"], ...Object.entries(SAMPLES).map(([key, s]) => [key, s.label])] as [Start, string][];

/**
 * The + of Tables (a table or a bucket, a table maybe from a sample) or of Relationships (``edge``). It opens what it
 * made: an empty table at its schema, a sample's at its rows.
 */
export function NewDialog(props: { workspace: string; edge?: boolean; graphTables: number }) {
  const client = useApi();
  const [open, setOpen] = useState(false);
  const [making, setMaking] = useState<Making>(props.edge ? "edge" : "table");
  const [name, setName] = useState("");
  const [start, setStart] = useState<Start>("empty");
  const text = MAKING[making];
  const sample = making === "table" && start !== "empty" ? SAMPLES[start] : undefined;
  const title = props.edge ? "New relationship" : "New table";

  const choose = (next: Start) => {
    // An empty name, or the one the last sample suggested, takes the new sample's.
    if (!name.trim() || (start !== "empty" && name === SAMPLES[start].table)) setName(next === "empty" ? "" : SAMPLES[next].table);
    setStart(next);
  };

  const create = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      const path = { workspace: props.workspace };
      if (making === "edge") {
        const made = await client.post("/db/{workspace}/_edges", { params: { path }, body: { name: name.trim() } });
        return dataHash({ workspace: props.workspace, edge: made.name });
      }
      if (making === "bucket") {
        const made = await client.post("/db/{workspace}", { params: { path }, body: { name: name.trim(), bucket: true } });
        return dataHash({ workspace: props.workspace, table: made.name });
      }
      const made = await client.post("/db/{workspace}", { params: { path }, body: { name: name.trim(), fields: sample?.fields } });
      if (sample) {
        try {
          await client.post("/db/{workspace}/_transaction", { params: { path }, body: sampleTransaction(sample, made.name) });
        } catch (error) {
          // The rows and relationships go in together or not at all; then the table goes too.
          await client.delete("/db/{workspace}/{table}", { params: { path: { ...path, table: made.name } } }).catch(() => undefined);
          throw error;
        }
      }
      return dataHash({ workspace: props.workspace, table: made.name, view: sample ? undefined : "schema" });
    },
    { notice: true, invalidates: WORKSPACE_CHANGED },
  );
  // What it made is shown from the workspace as read, so it opens once the workspace has loaded again.
  const submit = async (event: FormEvent) => {
    const page = await create.run(event);
    if (!page) return;
    setName("");
    setStart("empty");
    setOpen(false);
    location.hash = page;
  };
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (next) create.clear();
        setOpen(next);
      }}
    >
      <DialogTrigger asChild>
        <Button type="button" variant="ghost" size="icon" className="size-6" aria-label={title} title={title}>
          <Plus aria-hidden="true" />
        </Button>
      </DialogTrigger>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>
            {sample ? sample.hint : text.hint}
            {making === "edge" && !props.graphTables && " There is no table here yet for it to join: create one first."}
          </DialogDescription>
        </DialogHeader>
        <form className="grid gap-3" onSubmit={submit}>
          {!props.edge && <Segmented<Making> label="What to create" size="sm" options={TABLE_KINDS} value={making} onChange={setMaking} />}
          <Input
            aria-label={`Name of the new ${text.label.toLowerCase()}`}
            placeholder={sample?.table ?? text.placeholder}
            {...NAME_INPUT}
            required
            autoComplete="off"
            value={name}
            onChange={(e) => setName(e.target.value)}
          />
          {making === "table" && (
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs text-muted-foreground">Start with</span>
              <Segmented<Start> label="What the table starts with" size="sm" options={START_OPTIONS} value={start} onChange={choose} />
            </div>
          )}
          <Notice notice={create.notice} />
          <DialogFooter>
            <SubmitButton busy={create.busy} icon={<Plus aria-hidden="true" />}>
              {text.button}
            </SubmitButton>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

/** The + of Views: a new view or a new dashboard, each opening its editor. */
export function NewViewMenu({ workspace }: { workspace: string }) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button type="button" variant="ghost" size="icon" className="size-6" aria-label="New view or dashboard" title="New view or dashboard">
          <Plus aria-hidden="true" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuItem asChild>
          <a href={dataHash({ workspace, viewName: NEW_ENTRY })}>
            <Plus aria-hidden="true" />
            New view
          </a>
        </DropdownMenuItem>
        <DropdownMenuItem asChild>
          <a href={dataHash({ workspace, dashboard: NEW_ENTRY })}>
            <LayoutDashboard aria-hidden="true" />
            New dashboard
          </a>
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
