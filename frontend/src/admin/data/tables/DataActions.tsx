// A table's actions in the Data section, the "Actions" view of a table (TableBrowser.tsx): its named writes as JSON
// to edit (PUT _actions replaces them), and one to try, as a client runs it; and RowActions, which runs one on the
// row its editor shows.
import { useState } from "react";
import { Save } from "lucide-react";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { useAction } from "../../../shared/action";
import { useApi } from "../../../shared/api";
import { CodeEditor } from "../../../shared/code-editor";
import { Notice, SelectInput, SubmitButton } from "../../../shared/components";
import { errorText } from "../../../shared/query";
import { ParamsForm } from "../ParamsForm";
import { actionsBody, EXAMPLE, rowActions, type ActionParams, type TableActions } from "./actions";
import { key } from "../../../shared/api";
import { type Row, tableKey } from "../data";

const NO_VALUES = {};

export function ActionsEditor(props: { workspace: string; table: string; readOnly?: boolean }) {
  const client = useApi();
  const path = { workspace: props.workspace, table: props.table };
  const query = client.useQuery("get", "/db/{workspace}/{table}/_actions", { params: { path } });
  const saved = query.data?.actions;
  const params = query.data?.params ?? {};
  // The text being edited; null shows the actions as saved.
  const [text, setText] = useState<string | null>(null);
  const shown = text ?? (saved && Object.keys(saved).length ? JSON.stringify(saved, null, 2) : "");

  const save = useAction(
    async () => {
      const body = actionsBody(shown);
      if ("error" in body) throw new Error(body.error);
      await client.put("/db/{workspace}/{table}/_actions", { params: { path }, body });
      setText(null);
      return true;
    },
    {
      notice: true,
      success: () => `Saved the actions of ${props.table}.`,
      invalidates: [key("/db/{workspace}/{table}/_actions")],
    },
  );

  if (query.error) return <Notice notice={{ kind: "error", text: errorText(query.error) }} />;
  if (!saved) return <Skeleton className="h-40" />;
  return (
    <div className="grid gap-4">
      <form
        className="grid gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          void save.run();
        }}
      >
        <p className="text-sm text-muted-foreground">
          Each action changes one row: it sets fields (<code>set</code>) or adds to declared number fields (<code>inc</code>), on a row
          that meets its <code>if</code>; or with <code>{'"create": true'}</code> it makes the row <code>set</code> says.{" "}
          <code>{'{"$param": "name"}'}</code> is a value the run gives, of its field's type (<code>params</code>, a JSON Schema, only to
          say more: bounds, a default), <code>{'{"$now": true}'}</code> the time. A client key granted act runs one with POST …/
          {"{id}"}/_actions/{"{name}"}, a create with POST …/_actions/{"{name}"}.
        </p>
        <CodeEditor
          aria-label="Actions"
          language="json"
          value={shown}
          onChange={setText}
          placeholder={EXAMPLE}
          lineNumbers
          minHeight="12rem"
          readOnly={props.readOnly}
        />
        {!props.readOnly && (
          <div className="flex items-center gap-3">
            <SubmitButton size="sm" busy={save.busy} icon={<Save aria-hidden="true" />} disabled={text === null}>
              Save actions
            </SubmitButton>
            <Notice notice={save.notice} />
          </div>
        )}
      </form>
      {Object.keys(saved).length > 0 && <TryAction workspace={props.workspace} table={props.table} actions={saved} params={params} />}
    </div>
  );
}

/** Run a saved action, as a client would (its params a form from their schema): on a row, or a create's on none; and
 * show the row it left or made. */
function TryAction(props: { workspace: string; table: string; actions: TableActions; params: ActionParams }) {
  const client = useApi();
  const names = Object.keys(props.actions);
  const [name, setName] = useState(names[0]);
  const [rowId, setRowId] = useState("");
  const [row, setRow] = useState<unknown>(null);
  const chosen = names.includes(name) ? name : names[0];
  const create = Boolean(props.actions[chosen]?.create);

  const run = useAction(
    async (params: Record<string, unknown>) => {
      const path = { workspace: props.workspace, table: props.table, name: chosen };
      if (create) {
        setRow(await client.post("/db/{workspace}/{table}/_actions/{name}", { params: { path }, body: { params } }));
        return;
      }
      if (!rowId.trim()) throw new Error("Give the id of the row to run it on");
      setRow(await client.post("/db/{workspace}/{table}/{row_id}/_actions/{name}", { params: { path: { ...path, row_id: rowId.trim() } }, body: { params } }));
    },
    { notice: true, invalidates: [tableKey(props.workspace, props.table)] },
  );

  return (
    <div className="grid gap-2 border-t pt-4">
      <h3 className="text-sm font-medium">Try one</h3>
      <div className="flex flex-wrap items-end gap-2">
        <div className="grid gap-1">
          <Label>Action</Label>
          <SelectInput aria-label="Action" value={chosen} onChange={setName} options={names.map((n) => ({ value: n, label: n }))} />
        </div>
        {!create && (
          <div className="grid gap-1">
            <Label htmlFor="action-row">Row id</Label>
            <Input id="action-row" className="w-56 font-mono" value={rowId} onChange={(e) => setRowId(e.target.value)} />
          </div>
        )}
      </div>
      <ParamsForm key={chosen} schema={props.params[chosen]} values={NO_VALUES} busy={run.busy} label={create ? "Make a row" : "Run on the row"} onRun={(v) => void run.run(v)} />
      <Notice notice={run.notice} />
      {row !== null && <pre className="overflow-auto rounded-md bg-muted p-3 font-mono text-xs">{JSON.stringify(row, null, 2)}</pre>}
    </div>
  );
}

/** Run one of the table's actions that change a row on the row ``id`` (its params a form), from the row's editor; the
 * row it left goes to ``onRan``. Nothing for a table with no such action. */
export function RowActions(props: { workspace: string; table: string; id: string; onRan(row: Row): void }) {
  const client = useApi();
  const path = { workspace: props.workspace, table: props.table };
  const query = client.useQuery("get", "/db/{workspace}/{table}/_actions", { params: { path } });
  const names = query.data ? rowActions(query.data.actions) : [];
  const [name, setName] = useState("");
  const chosen = names.includes(name) ? name : names[0];

  const run = useAction(
    async (params: Record<string, unknown>) => {
      const ran = await client.post("/db/{workspace}/{table}/{row_id}/_actions/{name}", {
        params: { path: { ...path, row_id: props.id, name: chosen } },
        body: { params },
      });
      props.onRan(ran);
      return chosen;
    },
    { notice: true, success: (ran) => `Ran ${ran}.`, invalidates: [tableKey(props.workspace, props.table)] },
  );

  if (!chosen || !query.data) return null;
  return (
    <div className="grid gap-2 border-t pt-3">
      <div className="flex items-center gap-2">
        <Label>Run an action</Label>
        <SelectInput aria-label="Action" value={chosen} onChange={setName} options={names.map((n) => ({ value: n, label: n }))} />
      </div>
      <ParamsForm key={chosen} schema={query.data.params[chosen]} values={NO_VALUES} busy={run.busy} label="Run on this row" onRun={(v) => void run.run(v)} />
      <Notice notice={run.notice} />
    </div>
  );
}
