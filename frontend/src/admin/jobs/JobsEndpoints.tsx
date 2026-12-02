// The webhook endpoints saved here (GET /queue/webhooks' endpoints): each a URL told of the events it names, signed
// with a secret of its own or WEBHOOK_SECRET; added, edited, tested and deleted in place.

import { useMemo, useRef, useState, type FormEvent } from "react";
import { Pencil, Plus, Send, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { ConfirmButton, Field, Heading, Notice, SubmitButton } from "../../shared/components";
import { formValue } from "../../shared/form-schema";
import { DataGrid, type GridColumn } from "../../shared/grid";
import { SchemaForm, useApiSchema, type FormSchema, type SchemaFormHandle, type UiSchema } from "../../shared/schema-form";
import type { EndpointBody, WebhookEndpoint, Webhooks } from "../../shared/types";
import { fmtEndpointEvents, fmtWebhookTest, WEBHOOKS } from "./jobs";

export function EndpointsBlock({ webhooks }: { webhooks: Webhooks }) {
  const client = useApi();
  // The endpoint being edited: null for none, "new" for one being made.
  const [editing, setEditing] = useState<WebhookEndpoint | "new" | null>(null);

  const test = useAction(
    (name: string) => client.post("/queue/webhooks/test", { body: { endpoint: name } }),
    { notice: true, success: fmtWebhookTest },
  );
  const remove = useAction(
    (name: string) => client.delete("/queue/webhooks/endpoints/{name}", { params: { path: { name } } }),
    { failed: (name) => `Could not delete ${name}`, invalidates: [WEBHOOKS] },
  );

  const columns: GridColumn<WebhookEndpoint>[] = [
    {
      key: "name",
      label: "Endpoint",
      render: (e) => (
        <>
          <span className="font-mono text-[13px]">{e.name}</span>
          <div className="max-w-72 truncate font-mono text-xs text-muted-foreground" title={e.url}>
            {e.url}
          </div>
        </>
      ),
    },
    { key: "events", label: "Events", className: "max-w-64 text-xs text-muted-foreground", render: (e) => fmtEndpointEvents(e.events) },
    {
      key: "secret",
      label: "Signed with",
      className: "text-xs",
      render: (e) =>
        e.secret ? (
          <span className={e.secret_set ? "" : "text-critical-text"} title={e.secret_set ? undefined : "Not set: its deliveries wait"}>
            <code>{e.secret}</code>
            {!e.secret_set && " (not set)"}
          </span>
        ) : (
          <span className="text-muted-foreground">WEBHOOK_SECRET</span>
        ),
    },
    {
      key: "actions",
      label: "",
      className: "whitespace-nowrap text-right",
      render: (e) => (
        <span className="inline-flex gap-1">
          <Button type="button" variant="ghost" size="icon" title={`Send ${e.name} a test`} onClick={() => test.run(e.name)}>
            <Send aria-hidden="true" />
          </Button>
          <Button type="button" variant="ghost" size="icon" title={`Edit ${e.name}`} onClick={() => setEditing(e)}>
            <Pencil aria-hidden="true" />
          </Button>
          <ConfirmButton
            iconOnly
            icon={<Trash2 aria-hidden="true" />}
            title={`Delete ${e.name}?`}
            body="It hears no more events. Deliveries already queued still go out."
            busy={remove.busy}
            onConfirm={() => remove.run(e.name)}
          />
        </span>
      ),
    },
  ];

  return (
    <div className="grid gap-2">
      <Heading hint="URLs saved here, each told of the events it names: an alert's to the on-call channel, a backup's to the operator">Endpoints</Heading>
      <DataGrid
        columns={columns}
        rows={webhooks.endpoints}
        rowKey={(e) => e.name}
        headerClassName="bg-muted/50"
        empty="None saved: every event goes to WEBHOOK_URLS only"
        aria-label="Webhook endpoints"
      />
      <Notice notice={test.notice} />
      <div>
        <Button type="button" variant="outline" size="sm" onClick={() => setEditing("new")}>
          <Plus aria-hidden="true" />
          Add endpoint
        </Button>
      </div>
      {editing && (
        <EndpointDialog
          key={editing === "new" ? "" : editing.name}
          loaded={editing === "new" ? null : editing}
          events={webhooks.events}
          allowPrivate={webhooks.allow_private}
          onClose={() => setEditing(null)}
        />
      )}
    </div>
  );
}

/** How the dialog words an endpoint's fields beyond its schema (Endpoint), in the order it shows them. */
function endpointUi(isNew: boolean): UiSchema {
  return {
    "ui:order": ["name", "url", "events", "secret", "body", "description"],
    name: { "ui:placeholder": "on-call", ...(!isNew && { "ui:readonly": true, "ui:description": "Fixed once saved" }) },
    url: { "ui:title": "URL", "ui:placeholder": "https://hooks.example.com/…" },
    events: { "ui:description": "None ticked: every event." },
    secret: { "ui:title": "Secret variable", "ui:placeholder": "ONCALL_WEBHOOK_SECRET" },
    body: {
      "ui:title": "Body template",
      "ui:description":
        'Optional, for a receiver that wants its own shape. Its strings may name {event}, {time}, {data} or a field of the data; for Slack: {"text": "{event}: {data.name}"}. Blank: {event, time, data}.',
    },
    description: { "ui:placeholder": "Who hears it, and why" },
  };
}

function EndpointDialog(props: { loaded: WebhookEndpoint | null; events: string[]; allowPrivate: boolean; onClose(): void }) {
  const client = useApi();
  const { loaded } = props;
  const { schema: spec, error } = useApiSchema("Endpoint");
  // The events GET /queue/webhooks names, and those it was saved with, are its events' choices, ticked rather than typed.
  const schema = useMemo(() => {
    if (!spec) return null;
    const choices = [...new Set([...props.events.filter((e) => e !== "test"), ...(loaded?.events ?? [])])];
    const events = { ...(spec.properties?.events as FormSchema), uniqueItems: true, items: { type: "string", enum: choices } };
    return { ...spec, properties: { ...spec.properties, events } } as FormSchema;
  }, [spec, props.events, loaded]);
  const [value, setValue] = useState<Partial<EndpointBody> | null>(null);
  // An event saved twice (through the API) is ticked once.
  if (schema && value === null) setValue(loaded ? { ...formValue(schema, loaded), events: [...new Set(loaded.events)] } : {});
  const form = useRef<SchemaFormHandle>(null);
  const [secretValue, setSecretValue] = useState("");

  const save = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      if (!value || !form.current?.validate()) throw new Error("Some fields need fixing: see under each");
      const body = { ...value, description: value.description?.trim() } as EndpointBody;
      await client.put("/queue/webhooks/endpoints/{name}", { params: { path: { name: body.name } }, body });
      if (secretValue.trim() && body.secret)
        await client.put("/queue/webhooks/endpoints/{name}/secret", { params: { path: { name: body.name } }, body: { value: secretValue } });
      props.onClose();
    },
    { notice: true, invalidates: [WEBHOOKS] },
  );

  return (
    <Dialog open onOpenChange={(open) => !open && props.onClose()}>
      <DialogContent className="sm:max-w-lg">
        <form noValidate className="grid gap-4" onSubmit={save.run}>
          <DialogHeader>
            <DialogTitle>{loaded ? `Edit ${loaded.name}` : "Add an endpoint"}</DialogTitle>
            <DialogDescription>
              Each event it names is POSTed to it as JSON, retried for about four hours.{" "}
              {props.allowPrivate ? "It may be on the local network (WEBHOOK_ALLOW_PRIVATE)." : "It must be a public address (WEBHOOK_ALLOW_PRIVATE lets it be on the local network)."}
            </DialogDescription>
          </DialogHeader>
          {schema && value ? (
            <SchemaForm
              ref={form}
              schema={schema}
              uiSchema={endpointUi(!loaded)}
              value={value}
              // A URL holds no spaces: one pasted with them is checked and saved without.
              onChange={(next) => setValue({ ...next, url: next.url?.trim() })}
            />
          ) : error ? (
            <Notice notice={{ text: error, kind: "error" }} />
          ) : (
            <Skeleton className="h-40 rounded-lg" />
          )}
          {value?.secret && (
            <Field label="Secret" hint={loaded?.secret_set && loaded.secret === value.secret ? "Set; type a new one to replace it" : "Kept encrypted; its deliveries wait until it is set"}>
              <Input type="password" autoComplete="off" value={secretValue} onChange={(e) => setSecretValue(e.target.value)} />
            </Field>
          )}
          <Notice notice={save.notice} />
          <DialogFooter>
            <SubmitButton busy={save.busy} disabled={!value}>
              Save
            </SubmitButton>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
