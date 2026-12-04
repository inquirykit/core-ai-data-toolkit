// /admin#/keys: the client keys (GET /admin/keys), one for each server or
// machine that calls the service. A form makes one, whose token is shown once;
// the list says each key's state, expiry, last use and what it may reach (its
// grants, changed in a dialog), and revokes it; the usage card says how much
// each sent, by route (GET /admin/keys/usage). The admin's own key stays
// ADMIN_API_KEY, which no one revokes from here. Helpers in keys.ts.
import { useRef, useState, type FormEvent } from "react";
import { Ban, KeyRound, Pencil, TriangleAlert } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { ConfirmButton, CopyButton, Disclosure, Field, Notice, SelectField, SelectInput, StatusLabel, SubmitButton } from "../../shared/components";
import { fmtAgo, fmtClock, fmtMs } from "../../shared/format";
import { DataGrid, type GridColumn } from "../../shared/grid";
import { errorText } from "../../shared/query";
import { LoadedCard, Pager, useCursorPages } from "../layout";
import { GrantsEditor } from "./GrantsEditor";
import {
  DEFAULT_EXPIRY,
  EXPIRY_OPTIONS,
  expiryText,
  grantsBody,
  grantsDetail,
  grantsForm,
  grantsText,
  keysQuery,
  KEYS_PAGE,
  keyStatus,
  averageMs,
  limitsText,
  newKeyBody,
  NO_GRANTS,
  requestsOf,
  STATE_OPTIONS,
  USAGE_RANGES,
  usageKeys,
  usageQuery,
  type ClientKey,
  type ClientKeyMade,
  type KeyFilter,
  type KeyUsageRow,
} from "./keys";
import { key } from "../../shared/api";

/** The client keys, each page and filter of them (GET /admin/keys): what making, revoking or changing one changes. */
const KEYS = key("/admin/keys");

export function KeysSection() {
  const [made, setMade] = useState<ClientKeyMade | null>(null);
  return (
    <div className="grid gap-4">
      <NewKeyCard onMade={setMade} />
      {made && <TokenCard made={made} onDone={() => setMade(null)} />}
      <KeysCard />
      <UsageCard />
    </div>
  );
}

function NewKeyCard({ onMade }: { onMade(made: ClientKeyMade): void }) {
  const client = useApi();
  const [name, setName] = useState("");
  const [expiry, setExpiry] = useState(DEFAULT_EXPIRY);
  const [grants, setGrants] = useState(NO_GRANTS);
  const make = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      const body = newKeyBody(name, expiry, grantsBody(grants));
      if (typeof body === "string") throw new Error(body);
      const made = await client.post("/admin/keys", { body });
      setName("");
      setGrants(NO_GRANTS);
      onMade(made);
    },
    { notice: true, invalidates: [KEYS] },
  );
  return (
    <Card>
      <CardHeader>
        <CardTitle>New client key</CardTitle>
        <CardDescription>
          One key for each server or machine that calls the service, so each can expire or be revoked on its own. A client key opens the client
          routes (inference, <code>/v1</code>, <code>/db</code> rows, evidence…), never the admin's, which stay with <code>ADMIN_API_KEY</code>. Its
          access narrows which tables and models it reaches.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <form className="grid gap-3" onSubmit={make.run}>
          <div className="flex flex-wrap items-end gap-3">
            <Field label="Name" className="min-w-56 flex-1">
              <Input value={name} maxLength={100} placeholder="worker-3, gpu-box-2…" onChange={(e) => setName(e.target.value)} />
            </Field>
            <SelectField label="Expires" className="w-36" value={expiry} onChange={setExpiry} options={EXPIRY_OPTIONS} />
            <SubmitButton busy={make.busy} icon={<KeyRound aria-hidden="true" />}>
              Make key
            </SubmitButton>
          </div>
          <Disclosure label="Access: every table and model unless limited here" contentClassName="pt-3">
            <GrantsEditor form={grants} onChange={setGrants} />
          </Disclosure>
        </form>
        <Notice notice={make.notice} className="mt-3" />
      </CardContent>
    </Card>
  );
}

function TokenCard({ made, onDone }: { made: ClientKeyMade; onDone(): void }) {
  const field = useRef<HTMLInputElement>(null);
  return (
    <Card className="border-warning/40">
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          <TriangleAlert className="size-4 text-warning" aria-hidden="true" />
          Copy the key for {made.name} now
        </CardTitle>
        <CardDescription>
          It is not shown again: only its hash is kept. Send it as <code>Authorization: Bearer &lt;key&gt;</code> or <code>X-API-Key</code>.
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-wrap items-center gap-2">
        <Input ref={field} readOnly value={made.token} aria-label="The new key" className="min-w-0 flex-1 font-mono text-xs" onFocus={(e) => e.target.select()} />
        <CopyButton value={made.token} fallback={field} />
        <Button type="button" variant="ghost" onClick={onDone}>
          Done
        </Button>
      </CardContent>
    </Card>
  );
}

function KeysCard() {
  const client = useApi();
  const [state, setState] = useState<KeyFilter>("");
  const [editing, setEditing] = useState<ClientKey | null>(null);
  const pages = useCursorPages(state);
  const query = client.useQuery("get", "/admin/keys", { params: { query: keysQuery(state, pages.cursor) } });
  const data = query.data ?? null;
  const revoke = useAction(
    async (key: ClientKey) => {
      await client.post("/admin/keys/{key_id}/revoke", { params: { path: { key_id: key.id } } });
    },
    { success: (_, key) => `Revoked ${key.name}.`, failed: (key) => `Could not revoke ${key.name}`, invalidates: [KEYS] },
  );

  const columns: GridColumn<ClientKey>[] = [
    {
      key: "name",
      label: "Name",
      className: "max-w-64",
      render: (k) => (
        <>
          <div className="truncate font-medium">{k.name}</div>
          <div className="truncate font-mono text-xs text-muted-foreground">aitk_{k.id}_…</div>
        </>
      ),
    },
    { key: "state", label: "State", className: "whitespace-nowrap", render: (k) => <StatusLabel status={keyStatus(k.state)} /> },
    { key: "made", label: "Made", className: "whitespace-nowrap tabular-nums", title: (k) => fmtClock(k.created_at, true), render: (k) => fmtAgo(k.created_at) },
    {
      key: "expires",
      label: "Expires",
      className: "whitespace-nowrap tabular-nums",
      title: (k) => (k.expires_at != null ? fmtClock(k.expires_at, true) : undefined),
      render: (k) => (k.state === "revoked" ? `Revoked ${fmtAgo(k.revoked_at)}` : expiryText(k)),
    },
    {
      key: "used",
      label: "Last used",
      className: "whitespace-nowrap tabular-nums text-muted-foreground",
      title: (k) => (k.last_used_at != null ? fmtClock(k.last_used_at, true) : undefined),
      render: (k) => (k.last_used_at != null ? fmtAgo(k.last_used_at) : "Never"),
    },
    {
      key: "access",
      label: "Access",
      className: "max-w-64",
      title: (k) => grantsDetail(k.grants),
      render: (k) => (
        <div className="flex items-center gap-1">
          <div className="min-w-0">
            <div className="truncate text-muted-foreground">{grantsText(k.grants)}</div>
            {limitsText(k.grants.limits) && <div className="truncate text-xs text-muted-foreground">{limitsText(k.grants.limits)}</div>}
          </div>
          {k.state !== "revoked" && (
            <Button type="button" variant="ghost" size="icon-sm" aria-label={`Change what ${k.name} may reach`} onClick={() => setEditing(k)}>
              <Pencil aria-hidden="true" />
            </Button>
          )}
        </div>
      ),
    },
    {
      key: "revoke",
      align: "right",
      render: (k) =>
        k.state !== "revoked" && (
          <ConfirmButton
            title={`Revoke ${k.name}?`}
            body="From its next request on, the key is refused. It stays in this list and in the audit log, and cannot be made live again: make a new key instead."
            label="Revoke"
            icon={<Ban aria-hidden="true" />}
            busy={revoke.running?.[0].id === k.id}
            onConfirm={() => void revoke.run(k)}
          />
        ),
    },
  ];

  const keys = data?.keys ?? null;
  return (
    <LoadedCard
      title="Client keys"
      description={
        data
          ? data.clients_need_a_key
            ? "The client routes need a key: API_KEY or a live client key (the admin key opens them too). Revoking every client key does not open them again."
            : "The client routes take any request until the first client key is made (or API_KEY is set)."
          : "Loading…"
      }
      data={keys}
      error={errorText(query.error)}
      onRefresh={() => void query.refetch()}
      skeleton="h-40"
      top={
        <SelectInput
          size="sm"
          className="w-36"
          aria-label="State"
          value={state}
          none="Any state"
          onChange={(v) => setState(v as KeyFilter)}
          options={STATE_OPTIONS}
        />
      }
      after={
        keys &&
        (pages.hasPrevious || data?.next) && (
          <Pager
            start={pages.index * KEYS_PAGE}
            shown={keys.length}
            count={null}
            hasPrevious={pages.hasPrevious}
            hasNext={Boolean(data?.next)}
            loading={query.isFetching}
            onPrevious={pages.previous}
            onNext={() => pages.next(data?.next ?? undefined)}
          />
        )
      }
    >
      {(list) => (
        <div className="overflow-x-auto rounded-lg border">
          <DataGrid columns={columns} rows={list} rowKey={(k) => k.id} headerClassName="bg-muted/50" empty={state ? "No keys in this state" : "No client keys yet"} />
          {editing && <GrantsDialog clientKey={editing} onClose={() => setEditing(null)} />}
        </div>
      )}
    </LoadedCard>
  );
}

function GrantsDialog({ clientKey, onClose }: { clientKey: ClientKey; onClose(): void }) {
  const client = useApi();
  const [form, setForm] = useState(() => grantsForm(clientKey.grants));
  const save = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      await client.patch("/admin/keys/{key_id}", { params: { path: { key_id: clientKey.id } }, body: { grants: grantsBody(form) } });
      onClose();
    },
    { notice: true, invalidates: [KEYS] },
  );
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-2xl">
        <form className="grid gap-4" onSubmit={save.run}>
          <DialogHeader>
            <DialogTitle>What {clientKey.name} may reach</DialogTitle>
            <DialogDescription>From the key's next request on, under the same token.</DialogDescription>
          </DialogHeader>
          <GrantsEditor form={form} onChange={setForm} />
          <Notice notice={save.notice} />
          <DialogFooter>
            <Button type="button" variant="ghost" onClick={onClose}>
              Cancel
            </Button>
            <SubmitButton busy={save.busy}>Save</SubmitButton>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

const count = (n: number) => (n ? n.toLocaleString() : <span className="text-muted-foreground">0</span>);

const USAGE_COLUMNS: GridColumn<KeyUsageRow>[] = [
  {
    key: "key",
    label: "Key",
    className: "max-w-48",
    render: (r) => (
      <>
        <div className="truncate font-medium">{r.name ?? r.key_id}</div>
        {r.name && <div className="font-mono text-xs text-muted-foreground">{r.key_id}</div>}
      </>
    ),
  },
  { key: "route", label: "Route", className: "max-w-md truncate font-mono text-xs", render: (r) => r.route },
  { key: "requests", label: "Requests", align: "right", className: "tabular-nums", render: (r) => requestsOf(r).toLocaleString() },
  { key: "refused", label: "Refused", align: "right", className: "tabular-nums", render: (r) => count(r.refused) },
  { key: "throttled", label: "Throttled", align: "right", className: "tabular-nums", render: (r) => count(r.throttled) },
  { key: "failed", label: "Failed", align: "right", className: "tabular-nums", render: (r) => count(r.failed) },
  {
    key: "time",
    label: "Average",
    align: "right",
    className: "whitespace-nowrap tabular-nums text-muted-foreground",
    title: () => "Of the requests that were not throttled",
    render: (r) => {
      const ms = averageMs(r);
      return ms == null ? "–" : fmtMs(ms);
    },
  },
];

function UsageCard() {
  const client = useApi();
  const [range, setRange] = useState(USAGE_RANGES[0].value);
  const [key, setKey] = useState("");
  const query = client.useQuery("get", "/admin/keys/usage", { params: { query: usageQuery(range) } });
  const rows = query.data?.usage ?? null;
  const keys = usageKeys(rows ?? []);
  // A key no longer among the range's (its hours slid out) is every key again.
  const shown = keys.some((k) => k.value === key) ? key : "";
  return (
    <LoadedCard
      title="Usage"
      description={
        <>
          Each key's requests by route: refused (4xx), throttled (429) and failed (5xx). <code>api_key</code> counts <code>API_KEY</code>'s,{" "}
          <code>unknown</code> those with a key that opens nothing, <code>none</code> those refused for having none; the admin's are not counted. Written each minute, kept{" "}
          {query.data ? `${query.data.retention_days} days` : "…"}.
        </>
      }
      data={rows && (shown ? rows.filter((r) => r.key_id === shown) : rows)}
      error={errorText(query.error)}
      onRefresh={() => void query.refetch()}
      skeleton="h-32"
      top={
        <div className="flex flex-wrap gap-2">
          <SelectInput
            size="sm"
            className="w-36"
            aria-label="Range"
            value={range}
            onChange={(r) => {
              setRange(r);
              setKey("");
            }}
            options={USAGE_RANGES}
          />
          <SelectInput size="sm" className="w-48" aria-label="Key" value={shown} none="Every key" onChange={setKey} options={keys} />
        </div>
      }
    >
      {(list) => (
        <div className="overflow-x-auto rounded-lg border">
          <DataGrid columns={USAGE_COLUMNS} rows={list} rowKey={(r) => `${r.key_id} ${r.route}`} headerClassName="bg-muted/50" empty="No requests from a client in this range" />
        </div>
      )}
    </LoadedCard>
  );
}
