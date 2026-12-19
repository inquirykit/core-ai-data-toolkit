// The step that makes a card, in its panel: the cards it reads, the model that does it, what it is asked, and running
// it; for several cards, all at once.
import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Play, RotateCw, Sparkles, Square, Table2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { Textarea } from "@/components/ui/textarea";
import { ModelPicker } from "../../playground/ModelPicker";
import type { PickerEntry } from "../../playground/categories";
import { useAction } from "../../../shared/action";
import { useApi } from "../../../shared/api";
import { fmtInt, plural } from "../../../shared/format";
import { filterModels } from "../../../shared/model-browser/catalog";
import { useDesk } from "../context";
import { Part } from "../parts";
import { choices, placeLabel, type Place } from "../route/rules";
import { asFile, cardsOf, goingUp, MOST_TEXT, type Making } from "../session";
import { inputOf, rememberModel } from "../steps/inputs";
import { linesOf } from "../steps/rows";
import { missing, stepOf, taskOf, type StepType } from "../steps/steps";

/** The steps that make ``ids``, a part for each step: its cards' model and question are set, and they are run, together. */
export function StepParts({ ids }: { ids: string[] }) {
  const { session } = useDesk();
  const by = new Map<string, string[]>();
  for (const id of ids) {
    const action = session.making.get(id)?.step.action;
    if (action !== undefined) by.set(action, [...(by.get(action) ?? []), id]);
  }
  return [...by].map(([action, of]) => <StepPart key={action} action={action} ids={of} />);
}

/** What all of ``values`` are; null when they differ. */
const common = (values: string[]) => (values.every((v) => v === values[0]) ? values[0] : null);

function StepPart({ action, ids }: { action: string; ids: string[] }) {
  const { session, dispatch, run, stop, select } = useDesk();
  // How often a table's fields were put in the question: it is typed in a field of its own, drawn anew with them.
  const [filled, setFilled] = useState(0);
  const step = stepOf(action);
  if (!step) return <p className="text-xs text-muted-foreground">Made by a step this page does not have: {action}</p>;
  const cards = ids.map((id) => ({ id, m: session.making.get(id)! }));
  const inputs = (m: Making) => m.sources.map((s) => inputOf(session, s)).filter((i) => i !== null);
  const tasks = step.tasks([...new Set(cards.flatMap(({ m }) => inputs(m)))]);
  const model = common(cards.map(({ m }) => m.step.model));
  const prompt = common(cards.map(({ m }) => m.step.prompt));
  const many = ids.length > 1;
  const running = ids.filter((id) => session.runs.get(id)?.state === "running");
  const needs = new Map(cards.map(({ id, m }) => [id, missing(step, inputs(m), m.step.model, m.step.prompt)]));
  // Of several, what was changed by hand is left as it is: it is run on its own.
  const mine = many ? cards.filter(({ m }) => m.edited).length : 0;
  const ready = cards.filter(({ id, m }) => !needs.get(id) && !goingUp(session.sent.get(id)) && !(many && m.edited));
  // Those out of date; once none is, all of them again.
  const due = ready.filter(({ m }) => m.stale);
  const next = due.length ? due : ready;
  const why = [...needs.values()].find(Boolean);
  return (
    <Part title={many ? `${step.label}: ${plural(ids.length, "card")}` : step.label} icon={<Sparkles className="size-3" aria-hidden="true" />}>
      {!many && <From sources={cards[0].m.sources} onSelect={(id) => select([id])} />}
      {tasks.length > 0 && <Model step={step} tasks={tasks} model={model} onChange={(to) => dispatch({ type: "step", ids, step: { model: to } })} />}
      {step.prompt && (
        <Prompt
          key={`${ids.join()} ${filled}`}
          label={step.prompt.label}
          hint={prompt === null ? "They are asked different things: what you write here is asked of them all" : (step.prompt.fields ?? step.prompt.label)}
          lines={step.prompt.fields ? 6 : 3}
          value={prompt ?? ""}
          onChange={(to) => dispatch({ type: "step", ids, step: { prompt: to } })}
        />
      )}
      {step.prompt?.fields && (
        <FromTable
          id={ids[0]}
          onPick={(fields, place) => {
            dispatch({ type: "step", ids, step: { prompt: fields } });
            dispatch({ type: "choose", ids, place });
            setFilled((n) => n + 1);
          }}
        />
      )}
      <div className="flex items-center gap-2">
        {running.length ? (
          <Button type="button" variant="outline" size="sm" onClick={() => running.forEach(stop)}>
            <Square aria-hidden="true" /> {many ? `Stop ${running.length}` : "Stop"}
          </Button>
        ) : (
          <Button type="button" size="sm" disabled={!next.length} onClick={() => next.forEach(({ id }) => run(id))}>
            {due.length ? <Play aria-hidden="true" /> : <RotateCw aria-hidden="true" />} {!many ? "Run it" : next.length ? `Run ${next.length}` : "Run them"}
            {!due.length && next.length > 0 && " again"}
          </Button>
        )}
        {(why || mine > 0) && <span className="text-xs text-muted-foreground">{why ?? `${fmtInt(mine)} changed by hand: left as ${mine > 1 ? "they are" : "it is"}`}</span>}
      </div>
    </Part>
  );
}

/** The cards a step's card is made from, each a way to it. */
function From({ sources, onSelect }: { sources: string[]; onSelect(id: string): void }) {
  const { session } = useDesk();
  const names = new Map(cardsOf(session).map((c) => [c.id, c.name]));
  return (
    <p className="flex flex-wrap gap-1 text-xs text-muted-foreground">
      From
      {sources.map((s) => (
        <button key={s} type="button" className="max-w-full truncate rounded bg-muted px-1.5 text-foreground hover:bg-muted/70" onClick={() => onSelect(s)}>
          {names.get(s)}
        </button>
      ))}
      {!sources.length && "nothing yet: draw a line to it from a card"}
    </p>
  );
}

/** ``model``: the cards' own; null when they have different ones. */
function Model({ step, tasks, model, onChange }: { step: StepType; tasks: string[]; model: string | null; onChange(model: string): void }) {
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
      {model === null && <p className="text-xs text-muted-foreground">They have different models: the one you choose is for them all.</p>}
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

/** The fields of a table there is, taken as those asked for; the rows then go to it. */
function FromTable({ id, onPick }: { id: string; onPick(fields: string, place: string): void }) {
  const client = useApi();
  const queries = useQueryClient();
  const { session, known } = useDesk();
  const read = useAction(
    async (p: Place) => {
      const { tables } = await queries.fetchQuery(client.queryOptions("get", "/db/{workspace}", { params: { path: { workspace: p.workspace } } }));
      const lines = linesOf(tables.find((t) => t.name === p.name)?.fields ?? []);
      if (!lines) throw new Error(`${placeLabel(p)} declares no fields that a text's words could fill`);
      onPick(lines, p.id);
    },
    { failed: "The table's fields could not be read" },
  );
  const card = session.texts.find((t) => t.id === id);
  const tables = card ? choices(asFile(card), known).filter((p) => p.kind === "table") : [];
  if (!tables.length) return null;
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button type="button" variant="outline" size="sm" disabled={read.busy} className="justify-self-start">
          <Table2 aria-hidden="true" /> Take a table's fields
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="max-h-80 max-w-80">
        {tables.map((p) => (
          <DropdownMenuItem key={p.id} onSelect={() => void read.run(p)}>
            <span className="truncate">{placeLabel(p)}</span>
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** What the model is asked, kept as it is typed, so Run is there to press as soon as a question is written. */
function Prompt({ label, hint, lines, value, onChange }: { label: string; hint: string; lines: number; value: string; onChange(value: string): void }) {
  const [typed, setTyped] = useState(value);
  return (
    <Textarea
      aria-label={label}
      placeholder={hint}
      rows={lines}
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
