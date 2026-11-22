// Editing an alert rule: a form made from the Rule schema (alertUi words it and hides the filters its measure does
// not take), its state as the last check left it, and a check now of what the form holds.

import { useRef, useState, type FormEvent } from "react";
import { Gauge, Trash2 } from "lucide-react";
import { Card, CardContent, CardDescription, CardFooter, CardHeader, CardTitle } from "@/components/ui/card";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { ConfirmButton, Facts, Notice, StatusDot, SubmitButton } from "../../shared/components";
import { formValue, valueKey } from "../../shared/form-schema";
import { fmtAgo, fmtClock } from "../../shared/format";
import { SchemaForm, useApiSchema, type SchemaFormHandle, type UiSchema } from "../../shared/schema-form";
import type { AlertBody, AlertMeasure, AlertRule } from "../../shared/types";
import { DetailSkeleton } from "../layout";
import { ALERTS, alertHash, fmtCheck, fmtCondition, fmtFilters, fmtValue, NEW_RULE, sentRule, stateTone } from "./alerts";

type Edited = Partial<AlertBody>;

/** How the editor lays out and words a rule's fields beyond its schema; the filters its measure does not take hidden. */
function alertUi(opts: { isNew: boolean; measure: AlertMeasure | undefined; measures: AlertMeasure[]; kinds: string[] }): UiSchema {
  const takes = (f: string) => (opts.measure?.takes.includes(f) ? {} : { "ui:widget": "hidden" });
  return {
    "ui:layout": [
      { title: "About", rows: [["name", "enabled"], ["description"]] },
      { title: "What it watches", hint: opts.measure?.description, rows: [["measure"], ["model_id", "task", "kind"], ["window_s"]] },
      { title: "When it fires", rows: [["op", "threshold", "every_s"]] },
    ],
    name: {
      "ui:placeholder": "backup-age",
      "ui:readonly": !opts.isNew,
      "ui:description": opts.isNew ? "Lowercase letters, digits, - and _" : "Fixed once saved",
    },
    description: { "ui:placeholder": "No backup for a day: look at Settings, Backups" },
    measure: { "ui:enumNames": opts.measures.map((m) => `${m.label} (${m.unit})`) },
    model_id: { ...takes("model_id"), "ui:title": "Model", "ui:placeholder": "any" },
    task: { ...takes("task"), "ui:placeholder": "any" },
    kind: {
      ...takes("kind"),
      "ui:placeholder": opts.measure?.needs.includes("kind") ? "backup" : "any",
      "ui:description": `A kind of task: ${opts.kinds.join(", ")}`,
    },
    window_s: opts.measure?.windowed ? { "ui:title": "Window (seconds)" } : { "ui:widget": "hidden" },
    op: { "ui:title": "Fires when the value is" },
    threshold: { "ui:description": opts.measure ? `In ${opts.measure.unit}` : undefined },
    every_s: { "ui:title": "Check every (seconds)" },
  };
}

/** The form for one rule (``loaded`` null for a new one), its state, and a check now. Saving PUTs the whole rule. */
export function AlertEditor(props: { loaded: AlertRule | null; measures: AlertMeasure[]; kinds: string[] }) {
  const client = useApi();
  const { schema, error: schemaError } = useApiSchema("Rule");
  const { loaded, measures, kinds } = props;
  const isNew = !loaded;
  const start = (): Edited => (loaded && schema ? formValue(schema, loaded) : NEW_RULE);
  const [value, setValue] = useState<Edited | null>(null);
  if (schema && value === null) setValue(start());
  const form = useRef<SchemaFormHandle>(null);
  const dirty = value !== null && valueKey(value) !== valueKey(start());
  const measure = measures.find((m) => m.name === value?.measure);

  const save = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      if (!value || !form.current?.validate()) throw new Error("Some fields need fixing: see under each");
      const rule = sentRule(value, measures);
      return client.put("/admin/alerts/{name}", { params: { path: { name: rule.name } }, body: rule });
    },
    { notice: true, success: (saved) => `Saved ${saved.name}.`, invalidates: [ALERTS] },
  );
  const submit = async (event: FormEvent) => {
    const saved = await save.run(event);
    if (!saved) return;
    setValue(null);
    if (isNew) location.hash = alertHash({ view: "edit", name: saved.name });
  };
  const check = useAction(
    async () => {
      if (!value || !form.current?.validate()) throw new Error("Some fields need fixing: see under each");
      return client.post("/admin/alerts/check", { body: sentRule(value, measures) });
    },
    { notice: true, success: (result) => fmtCheck(result, { measure: value?.measure ?? "requests" }, measure) },
  );
  const remove = useAction(
    async () => {
      if (!loaded) return;
      await client.delete("/admin/alerts/{name}", { params: { path: { name: loaded.name } } });
      location.hash = alertHash({ view: "intro" });
    },
    { success: () => `Deleted ${loaded?.name}.`, failed: () => `Could not delete ${loaded?.name}`, invalidates: [ALERTS] },
  );

  return (
    <div className="grid min-w-0 gap-5">
      <Card className="gap-4">
        <CardHeader>
          <CardTitle className="font-mono text-lg">{isNew ? "New alert" : loaded.name}</CardTitle>
          <CardDescription>{loaded ? <StateLine rule={loaded} measures={measures} /> : "A figure of the service compared with a threshold, told to the webhooks when it starts and stops holding."}</CardDescription>
        </CardHeader>
        <form noValidate onSubmit={submit}>
          <CardContent className="grid gap-6">
            <Notice notice={save.notice} />
            {schema && value ? (
              <SchemaForm ref={form} schema={schema} uiSchema={alertUi({ isNew, measure, measures, kinds })} value={value} onChange={setValue} />
            ) : schemaError ? (
              <Notice notice={{ text: schemaError, kind: "error" }} />
            ) : (
              <DetailSkeleton />
            )}
            <div className="flex flex-wrap items-center gap-3">
              <SubmitButton type="button" variant="outline" busy={check.busy} icon={<Gauge aria-hidden="true" />} onClick={() => void check.run()}>
                Check now
              </SubmitButton>
              <span className="text-xs text-muted-foreground">Reads the figure as the form says, changing nothing and sending nothing.</span>
            </div>
            <Notice notice={check.notice} />
          </CardContent>
          <CardFooter className="mt-6 flex flex-wrap items-center gap-3 border-t pt-4 [.border-t]:pt-4">
            {loaded && (
              <ConfirmButton
                size="default"
                label="Delete"
                icon={<Trash2 aria-hidden="true" />}
                title={`Delete ${loaded.name}?`}
                body="It is checked no more. One firing sends no alert.resolved."
                busy={remove.busy}
                onConfirm={remove.run}
              />
            )}
            <div className="ml-auto flex items-center gap-3">
              {dirty && <span className="text-xs text-muted-foreground">Unsaved changes</span>}
              <SubmitButton busy={save.busy} disabled={!isNew && !dirty}>
                {isNew ? "Create" : "Save"}
              </SubmitButton>
            </div>
          </CardFooter>
        </form>
      </Card>
    </div>
  );
}

/** A saved rule's state as its last check left it. */
function StateLine({ rule, measures }: { rule: AlertRule; measures: AlertMeasure[] }) {
  const measure = measures.find((m) => m.name === rule.measure);
  const tone = stateTone(rule.state);
  const filters = fmtFilters(rule);
  return (
    <span className="grid gap-2">
      <span className="flex flex-wrap items-center gap-2">
        <StatusDot color={tone.color} live={rule.state === "firing"} />
        {tone.label}
        {rule.since != null && <span title={fmtClock(rule.since, true)}>since {fmtAgo(rule.since)}</span>}
        {!rule.enabled && <span>· off</span>}
      </span>
      <Facts
        size="xs"
        rows={[
          ["Condition", `${fmtCondition(rule, measure)}${filters ? ` (${filters})` : ""}`],
          ["Last value", rule.checked != null ? `${fmtValue(rule, measure)}, ${fmtAgo(rule.checked)}` : fmtValue(rule, measure)],
          ["Last check", rule.error ? <span className="text-critical-text">{rule.error}</span> : "read well"],
        ]}
      />
    </span>
  );
}
