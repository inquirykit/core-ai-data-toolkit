// The step that makes a card, in its panel: the cards it reads, the model that does it, what it is asked, and running it.
import { useState } from "react";
import { Play, RotateCw, Sparkles, Square } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { ModelPicker } from "../../playground/ModelPicker";
import type { PickerEntry } from "../../playground/categories";
import { filterModels } from "../../../shared/model-browser/catalog";
import { useDesk } from "../context";
import { Part } from "../parts";
import { cardsOf, goingUp, MOST_TEXT } from "../session";
import { inputOf, rememberModel } from "../steps/inputs";
import { missing, stepOf, taskOf, type StepType } from "../steps/steps";

export function StepPart({ id }: { id: string }) {
  const { session, dispatch, run, stop, select } = useDesk();
  const m = session.making.get(id);
  const step = m && stepOf(m.step.action);
  if (!m) return null;
  if (!step) return <p className="text-xs text-muted-foreground">Made by a step this page does not have: {m.step.action}</p>;
  const names = new Map(cardsOf(session).map((c) => [c.id, c.name]));
  const inputs = m.sources.map((s) => inputOf(session, s)).filter((i) => i !== null);
  const tasks = step.tasks(inputs);
  const running = session.runs.get(id)?.state === "running";
  const needs = missing(step, inputs, m.step.model, m.step.prompt);
  const ran = !m.stale;
  return (
    <Part title={step.label} icon={<Sparkles className="size-3" aria-hidden="true" />}>
      <p className="flex flex-wrap gap-1 text-xs text-muted-foreground">
        From
        {m.sources.map((s) => (
          <button key={s} type="button" className="max-w-full truncate rounded bg-muted px-1.5 text-foreground hover:bg-muted/70" onClick={() => select([s])}>
            {names.get(s)}
          </button>
        ))}
        {!m.sources.length && "nothing yet: draw a line to it from a card"}
      </p>
      {tasks.length > 0 && <Model step={step} tasks={tasks} model={m.step.model} onChange={(model) => dispatch({ type: "step", id, step: { model } })} />}
      {step.prompt && <Prompt key={id} label={step.prompt.label} value={m.step.prompt} onChange={(prompt) => dispatch({ type: "step", id, step: { prompt } })} />}
      <div className="flex items-center gap-2">
        {running ? (
          <Button type="button" variant="outline" size="sm" onClick={() => stop(id)}>
            <Square aria-hidden="true" /> Stop
          </Button>
        ) : (
          <Button type="button" size="sm" disabled={Boolean(needs) || goingUp(session.sent.get(id))} onClick={() => run(id)}>
            {ran ? <RotateCw aria-hidden="true" /> : <Play aria-hidden="true" />} {ran ? "Run it again" : "Run it"}
          </Button>
        )}
        {needs && <span className="text-xs text-muted-foreground">{needs}</span>}
      </div>
    </Part>
  );
}

function Model({ step, tasks, model, onChange }: { step: StepType; tasks: string[]; model: string; onChange(model: string): void }) {
  const { catalog } = useDesk();
  const entries: PickerEntry[] = tasks.flatMap((t) =>
    filterModels(catalog.find((c) => c.task === t)?.models ?? [], { query: "", status: "all", tag: "" }).map((m) => ({ id: m.id, task: t, status: m.status })),
  );
  return (
    <>
      <ModelPicker
        entries={entries}
        tasks={tasks}
        value={model ? (entries.find((e) => e.id === model) ?? { id: model, task: taskOf(tasks, model, catalog) }) : null}
        pickLabel={`Use it to ${step.label.toLowerCase()}`}
        label="Model"
        onChange={(e) => {
          rememberModel(e.task ?? tasks[0], e.id);
          onChange(e.id);
        }}
      />
      {step.server && !entries.length && (
        <p className="text-xs text-muted-foreground">
          No model here does this: add one on a{" "}
          <a href="#/servers" className="text-primary hover:underline">
            model server
          </a>{" "}
          that has {step.server}.
        </p>
      )}
    </>
  );
}

/** What the model is asked, kept as it is typed, so Run is there to press as soon as a question is written. */
function Prompt({ label, value, onChange }: { label: string; value: string; onChange(value: string): void }) {
  const [typed, setTyped] = useState(value);
  return (
    <Textarea
      aria-label={label}
      placeholder={label}
      rows={3}
      maxLength={MOST_TEXT}
      className="text-[13px]"
      value={typed}
      onChange={(e) => {
        setTyped(e.target.value);
        onChange(e.target.value);
      }}
    />
  );
}
