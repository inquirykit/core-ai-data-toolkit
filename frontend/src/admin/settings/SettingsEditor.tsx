// The settings /admin may change, each saved to the .env file on its own:
// some take effect at once, the rest when the service restarts, which the
// card offers once one waits for it.
import { useEffect, useState, type FormEvent } from "react";
import { Lock, RotateCw, Save } from "lucide-react";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { useAction } from "../../shared/action";
import { useApi, type ApiClient } from "../../shared/api";
import { ConfirmButton, SubmitButton } from "../../shared/components";
import { LoadedCard } from "../layout";
import { editableRows, inputText, parsed, waiting, type SettingRow, type SettingValue } from "./settings";
import { key } from "../../shared/api";
import { CATALOG, MODELS_LIST } from "../../shared/keys";

// ALLOWED_MODELS changes the models listed.
const CHANGES = [key("/admin/config"), ["admin", "start"], key("/admin/stats"), CATALOG, MODELS_LIST] as const;
// How long a restart may take before the page stops waiting for it.
const RESTART_WAIT_MS = 180_000;

export function SettingsEditor() {
  const client = useApi();
  const config = client.useQuery("get", "/admin/config");
  const [filter, setFilter] = useState("");

  const save = useAction(
    async (name: string, value: SettingValue) => client.put("/admin/config", { body: { values: { [name]: value } } }),
    {
      success: (result, name) => (result.applied.length ? `${name} applied and saved` : `${name} saved: it takes effect when the service restarts`),
      failed: (name) => `${name} was not saved`,
      invalidates: CHANGES,
    },
  );
  const restart = useAction(
    async () => {
      const asked = Date.now();
      await client.post("/admin/restart", {});
      await backAfter(client, asked);
    },
    { success: "The service restarted", failed: "The restart did not finish", invalidates: [[]] },
  );

  return (
    <LoadedCard
      title="Service settings"
      description="Saved to the .env file. Some take effect at once, the rest when the service restarts; keys, folders, the address and the host's guards are set on the host"
      data={config.data ?? null}
      error={config.error ? String(config.error) : undefined}
      onRefresh={() => void config.refetch()}
      top={<Input className="h-8 sm:max-w-64" placeholder="Filter by name or what it does" aria-label="Filter the settings" value={filter} onChange={(e) => setFilter(e.target.value)} />}
    >
      {(data) => {
        const pending = waiting(data);
        return (
          <div className="grid gap-4">
            {pending.length > 0 && (
              <Alert variant="warning" role="note">
                <RotateCw aria-hidden="true" />
                <AlertTitle>Waiting for a restart</AlertTitle>
                <AlertDescription className="flex flex-wrap items-center gap-3">
                  <span className="font-mono [overflow-wrap:anywhere]">{pending.join(", ")}</span>
                  {data.restart ? (
                    <ConfirmButton
                      title="Restart the service?"
                      body="Running tasks stop and resume once it is back, loaded models unload, and requests are refused for the few seconds it takes."
                      label="Restart now"
                      icon={<RotateCw aria-hidden="true" />}
                      busy={restart.busy}
                      onConfirm={() => void restart.run()}
                    />
                  ) : (
                    "Restart the service the way it was started (make up, or the command you ran) to apply them."
                  )}
                </AlertDescription>
              </Alert>
            )}
            <ul className="divide-y rounded-lg border">
              {editableRows(data, filter).map((row) => (
                <SettingLine key={row.name} row={row} busy={save.running?.[0] === row.name} onSave={(value) => save.run(row.name, value)} />
              ))}
            </ul>
          </div>
        );
      }}
    </LoadedCard>
  );
}

function SettingLine({ row, busy, onSave }: { row: SettingRow; busy: boolean; onSave(value: SettingValue): Promise<unknown> }) {
  const { name, field } = row;
  // What the .env file holds: the value waiting for a restart, else the one the service runs with.
  const shown = field.saved ?? row.value;
  const [text, setText] = useState(inputText(shown));
  const [error, setError] = useState("");
  useEffect(() => setText(inputText(shown)), [shown]);
  const locked = Boolean(field.environment);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const value = parsed(field, text);
    if (typeof value === "object" && !Array.isArray(value)) return setError(value.error);
    setError("");
    void onSave(value);
  };

  return (
    <li className="grid gap-2 px-3 py-2.5 sm:grid-cols-[minmax(0,1fr)_minmax(12rem,22rem)] sm:items-center sm:gap-4">
      <div className="grid min-w-0 gap-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-mono text-sm">{name}</span>
          <Badge variant="outline">{field.applies === "now" ? "now" : "on restart"}</Badge>
          {field.saved != null && <Badge variant="secondary">runs with {inputText(row.value) || "(none)"} until restarted</Badge>}
          {locked && (
            <Badge variant="outline" title="A real environment variable sets it, which wins over the .env file">
              <Lock aria-hidden="true" /> environment
            </Badge>
          )}
        </div>
        {field.about && (
          <p className="line-clamp-2 text-xs text-muted-foreground" title={field.about}>
            {field.about}
          </p>
        )}
      </div>
      {field.kind === "flag" ? (
        <Switch aria-label={name} checked={shown === true} disabled={locked || busy} onCheckedChange={(checked) => void onSave(checked)} />
      ) : (
        <form className="grid gap-1" onSubmit={submit}>
          <div className="flex gap-2">
            <Input
              aria-label={name}
              className="h-8 font-mono"
              type={field.kind === "integer" || field.kind === "number" ? "number" : "text"}
              step={field.kind === "integer" ? 1 : "any"}
              min={field.minimum ?? undefined}
              placeholder={field.kind === "list" ? "comma-separated" : inputText(field.default)}
              value={text}
              disabled={locked}
              onChange={(e) => setText(e.target.value)}
            />
            {text !== inputText(shown) && (
              <SubmitButton size="sm" busy={busy} icon={<Save aria-hidden="true" />}>
                Save
              </SubmitButton>
            )}
          </div>
          {error && <span className="text-xs text-destructive">{error}</span>}
        </form>
      )}
    </li>
  );
}

/** Wait until a service that was asked to restart at ``asked`` (ms) answers again from its new process. */
async function backAfter(client: ApiClient, asked: number): Promise<void> {
  while (Date.now() - asked < RESTART_WAIT_MS) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    try {
      const stats = await client.get("/admin/stats", { params: { query: { window: "1h" } } });
      // The new process started after the restart was asked for; the old one may still answer at first.
      if (stats.process.uptime_s * 1000 < Date.now() - asked) return;
    } catch {
      /* down while it restarts */
    }
  }
  throw new Error("The service did not come back: see its log");
}
