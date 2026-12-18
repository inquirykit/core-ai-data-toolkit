// Editing an alert rule: a form made from the Rule schema (alertUi words it and hides the filters its measure does
// not take), its state as the last check left it, and a check now of what the form holds.

import { Gauge, Trash2 } from "lucide-react";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { ConfirmButton, Facts, Notice, StatusDot, SubmitButton } from "../../shared/components";
import { fmtAgo, fmtClock, fmtDuration } from "../../shared/format";
import type { UiSchema } from "../../shared/schema-form";
import type { AlertBody, AlertMeasure, AlertRule } from "./alerts";
import { SpecFooter, useSpecEditor } from "../spec-editor";
import { ALERTS, alertHash, fmtChange, fmtCheck, fmtCondition, fmtFilters, fmtValue, NEW_RULE, sentRule, stateTone } from "./alerts";

type Edited = Partial<AlertBody>;

/** The words for a rule's no_data and unreadable, in the schema's order: ok, keep, firing. */
const OTHERWISE = ["Count as ok", "Keep the state", "Fire"];

/** How the editor lays out and words a rule's fields beyond its schema; the filters its measure does not take hidden. */
function alertUi(opts: { isNew: boolean; measure: AlertMeasure | undefined; measures: AlertMeasure[]; kinds: string[] }): UiSchema {
  const takes = (f: string) => (opts.measure?.takes.includes(f) ? {} : { "ui:widget": "hidden" });
  return {
    "ui:layout": [
      { title: "About", rows: [["name", "enabled"], ["description"]] },
      { title: "What it watches", hint: opts.measure?.description, rows: [["measure"], ["model_id", "task", "kind"], ["window_s", "min_requests"]] },
      { title: "When it fires", rows: [["op", "threshold"], ["every_s", "for_s"], ["no_data", "unreadable"], ["repeat_s"]] },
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
    min_requests: { ...takes("min_requests"), "ui:title": "At least (requests)", "ui:placeholder": "1" },
    for_s: { "ui:title": "For (seconds)" },
    repeat_s: { "ui:title": "Repeat every (seconds)", "ui:placeholder": "once" },
    no_data: { "ui:title": "With nothing to judge", "ui:enumNames": OTHERWISE },
    unreadable: { "ui:title": "When it cannot be read", "ui:enumNames": OTHERWISE },
  };
}

/** The form for one rule (``loaded`` null for a new one), its state, and a check now. Saving PUTs the whole rule. */
export function AlertEditor(props: { loaded: AlertRule | null; measures: AlertMeasure[]; kinds: string[] }) {
  const client = useApi();
  const { loaded, measures, kinds } = props;
  const editor = useSpecEditor({
    schema: "Rule",
    loaded,
    fresh: (): Edited => NEW_RULE,
    put: (value) => {
      const rule = sentRule(value, measures);
      return client.put("/admin/alerts/{name}", { params: { path: { name: rule.name } }, body: rule });
    },
    list: ALERTS,
    hash: (name) => alertHash({ view: "edit", name }),
    remove: async (name) => {
      await client.delete("/admin/alerts/{name}", { params: { path: { name } } });
      location.hash = alertHash({ view: "intro" });
    },
  });
  const { isNew, value, save, remove } = editor;
  const measure = measures.find((m) => m.name === value?.measure);

  const check = useAction(
    async () => client.post("/admin/alerts/check", { body: sentRule(editor.checked(), measures) }),
    { notice: true, success: (result) => fmtCheck(result, { measure: value?.measure ?? "requests" }, measure) },
  );

  return (
    <div className="grid min-w-0 gap-5">
      <Card className="gap-4">
        <CardHeader>
          <CardTitle className="font-mono text-lg">{loaded?.name ?? "New alert"}</CardTitle>
          <CardDescription>{loaded ? <StateLine rule={loaded} measures={measures} /> : "A figure of the service compared with a threshold, told to the webhooks when it starts and stops holding."}</CardDescription>
        </CardHeader>
        <form noValidate onSubmit={editor.submit}>
          <CardContent className="grid gap-6">
            <Notice notice={save.notice} />
            {editor.fields(alertUi({ isNew, measure, measures, kinds }))}
            <div className="flex flex-wrap items-center gap-3">
              <SubmitButton type="button" variant="outline" busy={check.busy} icon={<Gauge aria-hidden="true" />} onClick={() => void check.run()}>
                Check now
              </SubmitButton>
              <span className="text-xs text-muted-foreground">Reads the figure as the form says, changing nothing and sending nothing.</span>
            </div>
            <Notice notice={check.notice} />
          </CardContent>
          <SpecFooter editor={editor}>
            {loaded && (
              <ConfirmButton
                size="default"
                label="Delete"
                icon={<Trash2 aria-hidden="true" />}
                title={`Delete ${loaded.name}?`}
                body="It is checked no more. One firing sends alert.resolved."
                busy={remove.busy}
                onConfirm={remove.run}
              />
            )}
          </SpecFooter>
        </form>
      </Card>
    </div>
  );
}

/** A saved rule's state as its last check left it. */
function StateLine({ rule, measures }: { rule: AlertRule; measures: AlertMeasure[] }) {
  const measure = measures.find((m) => m.name === rule.measure);
  const tone = stateTone(rule);
  const filters = fmtFilters(rule);
  return (
    <span className="grid gap-2">
      <span className="flex flex-wrap items-center gap-2">
        <StatusDot color={tone.color} live={rule.state === "firing"} />
        {tone.label}
        {rule.state === "pending" && <span>· fires once it has held {fmtDuration(rule.for_s)}</span>}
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
      {rule.history.length > 0 && (
        <details className="text-xs">
          <summary className="cursor-pointer">Recent changes ({rule.history.length})</summary>
          <ul className="mt-1 grid gap-1">
            {rule.history.map((change) => (
              <li key={`${change.incident}-${change.state}-${change.at}`} className="flex items-center gap-2">
                <StatusDot color={stateTone({ state: change.state, checked: change.at }).color} />
                <span className="tabular-nums">{fmtClock(change.at, true)}</span>
                {fmtChange(change, rule.history, measure)}
              </li>
            ))}
          </ul>
        </details>
      )}
    </span>
  );
}
