// The webhook endpoints saved here (GET /queue/webhooks' endpoints): each a URL told of the events it names, signed
// with a secret of its own or WEBHOOK_SECRET; added, edited, tested and deleted in place.

import { useState, type FormEvent } from "react";
import { Pencil, Plus, Send, Trash2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { ConfirmButton, Field, Heading, Notice, SubmitButton } from "../../shared/components";
import { DataGrid, type GridColumn } from "../../shared/grid";
import type { WebhookEndpoint, Webhooks } from "../../shared/types";
import { EMPTY_ENDPOINT_FORM, endpointBody, endpointForm, fmtEndpointEvents, fmtWebhookTest, WEBHOOKS, type EndpointForm } from "./jobs";

export function EndpointsBlock({ webhooks }: { webhooks: Webhooks }) {
  const client = useApi();
  // The endpoint being edited: null for none, "new" for one being made.
  const [editing, setEditing] = useState<WebhookEndpoint | "new" | null>(null);
  const events = webhooks.events.filter((e) => e !== "test");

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
          events={events}
          allowPrivate={webhooks.allow_private}
          onClose={() => setEditing(null)}
        />
      )}
    </div>
  );
}

function EndpointDialog(props: { loaded: WebhookEndpoint | null; events: string[]; allowPrivate: boolean; onClose(): void }) {
  const client = useApi();
  const { loaded } = props;
  const [form, setForm] = useState<EndpointForm>(loaded ? endpointForm(loaded) : EMPTY_ENDPOINT_FORM);
  const [secretValue, setSecretValue] = useState("");
  const set = (part: Partial<EndpointForm>) => setForm((f) => ({ ...f, ...part }));
  const toggle = (event: string, on: boolean) => set({ events: on ? [...form.events, event] : form.events.filter((e) => e !== event) });

  const save = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      const body = endpointBody(form);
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
        <form className="grid gap-4" onSubmit={save.run}>
          <DialogHeader>
            <DialogTitle>{loaded ? `Edit ${loaded.name}` : "Add an endpoint"}</DialogTitle>
            <DialogDescription>
              Each event it names is POSTed to it as JSON, retried for about four hours.{" "}
              {props.allowPrivate ? "It may be on the local network (WEBHOOK_ALLOW_PRIVATE)." : "It must be a public address (WEBHOOK_ALLOW_PRIVATE lets it be on the local network)."}
            </DialogDescription>
          </DialogHeader>
          <Field label="Name" hint={loaded ? "Fixed once saved" : "Lowercase letters, digits, - and _"}>
            <Input required value={form.name} readOnly={Boolean(loaded)} placeholder="on-call" onChange={(e) => set({ name: e.target.value })} />
          </Field>
          <Field label="URL">
            <Input required type="url" value={form.url} placeholder="https://hooks.example.com/…" spellCheck={false} onChange={(e) => set({ url: e.target.value })} />
          </Field>
          <fieldset className="grid gap-2">
            <legend className="mb-2 text-sm font-medium">Events</legend>
            <div className="grid grid-cols-2 gap-2">
              {props.events.map((event) => (
                <label key={event} className="flex items-center gap-2 font-mono text-xs">
                  <Checkbox checked={form.events.includes(event)} onCheckedChange={(v) => toggle(event, v === true)} />
                  {event}
                </label>
              ))}
            </div>
            <span className="text-xs text-muted-foreground">None ticked: every event.</span>
          </fieldset>
          <Field label="Secret variable" hint="An environment variable of the service holding its signing secret; empty: WEBHOOK_SECRET signs">
            <Input value={form.secret} placeholder="ONCALL_WEBHOOK_SECRET" spellCheck={false} onChange={(e) => set({ secret: e.target.value })} />
          </Field>
          {form.secret.trim() && (
            <Field label="Secret" hint={loaded?.secret_set && loaded.secret === form.secret.trim() ? "Set; type a new one to replace it" : "Kept encrypted; its deliveries wait until it is set"}>
              <Input type="password" autoComplete="off" value={secretValue} onChange={(e) => setSecretValue(e.target.value)} />
            </Field>
          )}
          <Field label="Description">
            <Input value={form.description} placeholder="Who hears it, and why" onChange={(e) => set({ description: e.target.value })} />
          </Field>
          <Notice notice={save.notice} />
          <DialogFooter>
            <SubmitButton busy={save.busy} disabled={!form.name.trim() || !form.url.trim()}>
              Save
            </SubmitButton>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
