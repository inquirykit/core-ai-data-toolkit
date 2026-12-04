// A dataset's Label tab: its label choices, then its examples without a
// reference one at a time, the least confident suggestion first (a run's
// answer for the example, else what the traced model said). A key per choice
// labels it, Enter takes the suggestion, S passes over it; with no choices the
// reference is typed, starting from the suggestion. A token-classification
// example's entities are marked in its text instead: select some text and pick
// its label, starting from the entities the model found. The suggestions can
// also be taken in bulk, those at least so sure; and the dataset's test share
// is set here, beside its labels.

import { useEffect, useRef, useState, type FormEvent } from "react";
import { Check, CheckCheck, RotateCcw, SkipForward, X } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { errorText } from "../../shared/query";
import { ConfirmButton, Field, Notice, Pane, SelectField, SubmitButton } from "../../shared/components";
import { fmtInt } from "../../shared/format";
import { entitySegments } from "../../shared/task-io/build";
import type { Dataset, Run } from "./evals";
import {
  DATASET,
  EXAMPLES,
  entitiesOf,
  entityReference,
  fmtShare,
  inputPreview,
  labelForKey,
  matchingLabel,
  parseConfidence,
  parseLabels,
  parseReference,
  parseTestShare,
  selectedSpan,
  splitText,
  suggestionOf,
  TO_LABEL,
  withSpan,
  type Span,
} from "./evals";
import { DATASETS } from "../../shared/keys";

/** What a reference set, or a dataset's split changed, changes: the queue, the examples and the dataset's counts. */
const LABELED = [TO_LABEL, EXAMPLES, DATASET, DATASETS];

/** Whether a key is the labeler's: not held down or with a modifier, not while typing or choosing, and not Enter on
 * a focused button (that button's). */
function forLabeling(e: KeyboardEvent): boolean {
  const target = e.target as HTMLElement | null;
  if (e.repeat || e.metaKey || e.ctrlKey || e.altKey) return false;
  if (target?.closest("input, textarea, select, [contenteditable], [role=dialog], [role=listbox], [role=combobox]")) return false;
  return !(e.key === "Enter" && target?.closest("button, a"));
}

export function LabelTab(props: { dataset: Dataset; runs: Run[] }) {
  const client = useApi();
  const { dataset } = props;
  const [runId, setRunId] = useState("");
  // How many the labeler passed over: they stay at the front of the queue, so the next is after them.
  const [skip, setSkip] = useState(0);
  const query = client.useQuery("get", "/admin/datasets/{dataset_id}/to-label", {
    params: { path: { dataset_id: dataset.id }, query: { run_id: runId || undefined, skip, limit: 1 } },
  });
  const example = query.data?.examples[0] ?? null;
  const left = query.data?.left ?? null;
  const suggestion = suggestionOf(example?.suggestion);
  const labels = dataset.labels;
  const suggested = matchingLabel(suggestion, labels);
  const error = errorText(query.error);
  // Until the queue's answer for the last change is in, the example shown is the one before it: no key or button acts.
  const ready = Boolean(example) && !query.isPlaceholderData && !query.isFetching;
  // A text whose entities are marked, rather than one label picked.
  const text = typeof example?.input?.text === "string" ? example.input.text : null;
  const found = entitiesOf(example?.suggestion);
  const marking = text !== null && (example?.task === "token-classification" || found !== null);

  const label = useAction(
    async (reference: unknown) => {
      if (!example) return;
      await client.patch("/admin/datasets/{dataset_id}/examples/{example_id}", {
        params: { path: { dataset_id: dataset.id, example_id: example.id } },
        body: { reference },
      });
    },
    // The queue, which goes on to the next example.
    { failed: "Could not label", invalidates: [TO_LABEL] },
  );

  // Keys: 1-9 pick a choice, Enter the suggestion, S passes over; not while typing or choosing, nor held down.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (marking || !ready || label.busy || !forLabeling(e)) return;
      const picked = labelForKey(e.key, labels) ?? (e.key === "Enter" ? suggested : null);
      if (picked) {
        e.preventDefault();
        label.run(picked);
      } else if (e.key === "s" || e.key === "S") {
        e.preventDefault();
        setSkip((n) => n + 1);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [marking, ready, labels, suggested, label]);

  const finished = props.runs.filter((r) => r.status === "succeeded");
  return (
    <div className="grid gap-5 p-4">
      <div className="grid gap-4 lg:grid-cols-3">
        <LabelChoices dataset={dataset} />
        <TestShare dataset={dataset} />
        <SelectField
          label="Suggestions from"
          hint="A finished run's answers, or what the model a trace came from answered"
          value={runId}
          onChange={(v) => (setRunId(v), setSkip(0))}
          none="The traced model's answers"
          options={finished.map((r) => ({ value: r.id, label: `${r.name} (${r.model_id})` }))}
        />
      </div>

      <div className="rounded-lg border">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 border-b px-4 py-2 text-sm">
          <span className="font-medium">{left === null ? "Loading…" : left ? `${fmtInt(left)} to label` : "Every example has a reference"}</span>
          {example?.split && <Badge variant="outline">{example.split === "test" ? "held out for testing" : "for training"}</Badge>}
          {skip > 0 && <span className="text-muted-foreground">{fmtInt(skip)} passed over</span>}
          {skip > 0 && (
            <Button type="button" variant="ghost" size="sm" onClick={() => setSkip(0)}>
              <RotateCcw aria-hidden="true" />
              Back to those
            </Button>
          )}
          <span className="ml-auto text-xs text-muted-foreground">
            Least confident first · keys: {marking ? "select text, then 1–9 its label, Enter save" : "1–9 a label, Enter the suggestion"}, S pass over
          </span>
        </div>
        {error ? (
          <p className="p-4 text-sm text-critical-text">{error}</p>
        ) : query.isPending ? (
          <p className="p-4 text-sm text-muted-foreground">Loading…</p>
        ) : !example ? (
          <p className="p-4 text-sm text-muted-foreground">{left ? "You passed over the rest." : "Nothing to label: add examples without a reference, or take one away in Examples."}</p>
        ) : marking ? (
          <EntityMarks
            key={example.id}
            text={text}
            start={found ?? []}
            labels={labels}
            busy={!ready || label.busy}
            onSave={label.run}
            onSkip={() => setSkip((n) => n + 1)}
          />
        ) : (
          <div className="grid gap-4 p-4">
            <p className="max-h-72 overflow-y-auto whitespace-pre-wrap text-base [overflow-wrap:anywhere]">{inputPreview(example.input, 20_000)}</p>
            {Object.keys(example.input ?? {}).some((k) => k !== "text") && <Pane title="Input" value={example.input} />}
            {suggestion && (
              <div className="text-sm text-muted-foreground">
                Suggested: <span className="font-medium text-foreground">{suggestion.label ?? "an answer"}</span>
                {suggestion.confidence != null && ` (${fmtShare(suggestion.confidence)} sure)`}
              </div>
            )}
            {labels.length ? (
              <div className="flex flex-wrap gap-2">
                {labels.map((l, i) => (
                  <SubmitButton
                    key={l}
                    type="button"
                    variant={l === suggested ? "default" : "outline"}
                    busy={label.running?.[0] === l}
                    disabled={!ready || label.busy}
                    onClick={() => label.run(l)}
                  >
                    {i < 9 && <Badge variant="secondary" className="px-1 py-0 font-mono text-[11px]">{i + 1}</Badge>}
                    {l}
                  </SubmitButton>
                ))}
                <Button type="button" variant="ghost" onClick={() => setSkip((n) => n + 1)} disabled={!ready || label.busy}>
                  <SkipForward aria-hidden="true" />
                  Pass over
                </Button>
              </div>
            ) : (
              <TypedReference key={example.id} start={suggestion?.text ?? ""} busy={!ready || label.busy} onSave={label.run} onSkip={() => setSkip((n) => n + 1)} />
            )}
          </div>
        )}
      </div>
      {/* Keyed by whether there is a split, so its side starts at the train side once a share is set. */}
      {left ? (
        <AcceptSuggestions
          key={dataset.test_share > 0 ? "split" : "whole"}
          dataset={dataset}
          runId={runId}
          runSplit={props.runs.find((r) => r.id === runId)?.split ?? null}
        />
      ) : null}
    </div>
  );
}

/** Every suggestion at least so sure taken as its example's reference at once (of one side of the split, or all). */
function AcceptSuggestions(props: { dataset: Dataset; runId: string; runSplit: Run["split"] }) {
  const client = useApi();
  const { dataset } = props;
  const [least, setLeast] = useState("0.9");
  const [side, setSide] = useState(dataset.test_share > 0 ? "train" : "");
  const accept = useAction(
    async () => {
      const min = parseConfidence(least);
      if (typeof min === "string") throw new Error(min);
      return client.post("/admin/datasets/{dataset_id}/to-label/accept", {
        params: { path: { dataset_id: dataset.id } },
        body: { run_id: props.runId || null, min_confidence: min, split: side === "train" || side === "test" ? side : null },
      });
    },
    { notice: true, success: (r) => ({ text: `Labeled ${fmtInt(r.accepted)} from their suggestions`, kind: "ok" }), invalidates: LABELED },
  );
  return (
    <div className="flex flex-wrap items-end gap-3">
      <Field label="Accept suggestions at least" hint="0 to 1; empty: every one. A label must be one of the choices">
        <Input type="number" step="any" min={0} max={1} value={least} onChange={(e) => setLeast(e.target.value)} className="w-28 tabular-nums" />
      </Field>
      {dataset.test_share > 0 && (
        <SelectField
          label="Of"
          value={side}
          onChange={setSide}
          none="Every example"
          options={[
            { value: "train", label: "The train side (keep the test side yours)" },
            { value: "test", label: "The test side" },
          ]}
        />
      )}
      <ConfirmButton
        title="Accept these suggestions?"
        body={`Every example with no reference yet${side ? ` on the ${side} side` : ""} takes its suggestion as its reference when the suggestion is at least ${least || "0"} sure. Each can be changed back only one at a time.`}
        label="Accept suggestions"
        icon={<CheckCheck aria-hidden="true" />}
        busy={accept.busy}
        onConfirm={accept.run}
      />
      <Notice notice={accept.notice} />
      {side && props.runSplit && props.runSplit !== "all" && props.runSplit !== side && (
        <p className="basis-full text-xs text-muted-foreground">
          This run answered the {props.runSplit} side only, so it suggests nothing for the {side} side: run the model on the {side} side (or all) to accept its labels there.
        </p>
      )}
    </div>
  );
}

/** The share of the dataset's examples held out for testing, typed as a percentage. */
function TestShare(props: { dataset: Dataset }) {
  const client = useApi();
  const saved = String(Math.round(props.dataset.test_share * 10_000) / 100);
  const [text, setText] = useState(saved);
  const save = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      const share = parseTestShare(text);
      if (typeof share === "string") throw new Error(share);
      return client.patch("/admin/datasets/{dataset_id}", { params: { path: { dataset_id: props.dataset.id } }, body: { test_share: share } });
    },
    { notice: true, success: (d) => ({ text: splitText(d) || "No examples held out", kind: "ok" }), invalidates: LABELED },
  );
  return (
    <form className="grid content-start gap-2" onSubmit={save.run}>
      <Field label="Test share (%)" hint="Held out of training; runs answer them. Each example's side comes from its id">
        <div className="flex gap-2">
          <Input type="number" step="any" min={0} max={50} value={text} onChange={(e) => setText(e.target.value)} className="tabular-nums" />
          <SubmitButton size="sm" variant="outline" busy={save.busy} disabled={text === saved}>
            Save
          </SubmitButton>
        </div>
      </Field>
      <Notice notice={save.notice} />
    </form>
  );
}

/** The dataset's label choices, typed as a list. */
function LabelChoices(props: { dataset: Dataset }) {
  const client = useApi();
  const [text, setText] = useState(props.dataset.labels.join(", "));
  const save = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      await client.patch("/admin/datasets/{dataset_id}", { params: { path: { dataset_id: props.dataset.id } }, body: { labels: parseLabels(text) } });
    },
    // The label choices are the dataset's, as the list has it.
    { notice: true, success: () => ({ text: "Saved", kind: "ok" }), invalidates: [DATASETS] },
  );
  return (
    <form className="grid content-start gap-2" onSubmit={save.run}>
      <Field label="Labels" hint="Comma-separated; none: type each reference">
        <div className="flex gap-2">
          <Input value={text} onChange={(e) => setText(e.target.value)} placeholder="positive, negative, neutral" />
          <SubmitButton size="sm" variant="outline" busy={save.busy} disabled={parseLabels(text).join() === props.dataset.labels.join()}>
            Save
          </SubmitButton>
        </div>
      </Field>
      <Notice notice={save.notice} />
    </form>
  );
}

/** A reference typed for a dataset without label choices, starting from the suggestion. */
function TypedReference(props: { start: string; busy: boolean; onSave(reference: unknown): unknown; onSkip(): void }) {
  const [text, setText] = useState(props.start);
  // JSON when it parses as a list or an object (a ranking's relevant documents), else the text, as in Examples.
  const save = () => text.trim() && !props.busy && props.onSave(parseReference(text));
  return (
    <div className="grid gap-2">
      <Textarea
        aria-label="Reference"
        value={text}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => (e.metaKey || e.ctrlKey) && e.key === "Enter" && (e.preventDefault(), save())}
        rows={4}
      />
      <div className="flex gap-2">
        <SubmitButton type="button" busy={props.busy} disabled={!text.trim()} icon={<Check aria-hidden="true" />} onClick={save}>
          Save reference
        </SubmitButton>
        <Button type="button" variant="ghost" onClick={props.onSkip} disabled={props.busy}>
          <SkipForward aria-hidden="true" />
          Pass over
        </Button>
        <span className="self-center text-xs text-muted-foreground">⌘/Ctrl+Enter saves</span>
      </div>
    </div>
  );
}

/** A text's entities, marked in it: a selection of the text is given a label (a choice's key or button, or one
 * typed), an entity in place of those it overlaps; the model's entities are where it starts. */
function EntityMarks(props: { text: string; start: Span[]; labels: string[]; busy: boolean; onSave(reference: unknown): unknown; onSkip(): void }) {
  const { text, busy } = props;
  const [spans, setSpans] = useState(props.start);
  const [picked, setPicked] = useState<Omit<Span, "label"> | null>(null);
  const [typed, setTyped] = useState("");
  const box = useRef<HTMLParagraphElement>(null);
  // The dataset's choices, else the labels the model and the labeler gave.
  const labels = props.labels.length ? props.labels : [...new Set([...props.start, ...spans].map((s) => s.label))].sort();

  const select = () => {
    const selection = window.getSelection();
    const root = box.current;
    if (!selection || selection.isCollapsed || !root || !selection.rangeCount) return setPicked(null);
    const range = selection.getRangeAt(0);
    if (!root.contains(range.startContainer) || !root.contains(range.endContainer)) return setPicked(null);
    // Where the selection starts, in the text's UTF-16 units: the text before it, whatever marks it crosses.
    const before = document.createRange();
    before.selectNodeContents(root);
    before.setEnd(range.startContainer, range.startOffset);
    const at = before.toString().length;
    setPicked(selectedSpan(text, at, at + range.toString().length));
  };
  const mark = (label: string) => {
    if (!picked || !label.trim()) return;
    setSpans((s) => withSpan(s, { ...picked, label: label.trim() }));
    setPicked(null);
    window.getSelection()?.removeAllRanges();
  };
  const save = () => !busy && props.onSave(entityReference(text, spans));

  // Keys: 1-9 label the selection, Enter saves, Escape lets the selection go, S passes over; not while typing.
  const keys = useRef({ mark, save, picked, labels, skip: props.onSkip });
  keys.current = { mark, save, picked, labels, skip: props.onSkip };
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (busy || !forLabeling(e)) return;
      const k = keys.current;
      const label = labelForKey(e.key, k.labels);
      if (label && k.picked) (e.preventDefault(), k.mark(label));
      else if (e.key === "Enter") (e.preventDefault(), k.save());
      else if (e.key === "Escape") setPicked(null);
      else if (e.key === "s" || e.key === "S") (e.preventDefault(), k.skip());
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [busy]);

  return (
    <div className="grid gap-4 p-4">
      <p
        ref={box}
        onMouseUp={select}
        className="max-h-72 overflow-y-auto whitespace-pre-wrap text-base leading-8 [overflow-wrap:anywhere]"
        aria-label="Text: select an entity"
      >
        {entitySegments(text, spans).map((piece, i) =>
          piece.entity ? (
            // The label is drawn after the entity, not written into the text, so a selection never counts it.
            <mark
              key={i}
              data-label={piece.entity.label}
              className="rounded bg-primary/15 px-0.5 text-foreground after:ml-1 after:rounded after:bg-primary after:px-1 after:align-middle after:text-[10px] after:font-medium after:text-primary-foreground after:content-[attr(data-label)]"
            >
              {piece.text}
            </mark>
          ) : (
            <span key={i}>{piece.text}</span>
          ),
        )}
      </p>
      <div className="flex min-h-9 flex-wrap items-center gap-2 text-sm">
        {picked ? (
          <>
            <span className="text-muted-foreground">
              Label <span className="font-medium text-foreground">“{Array.from(text).slice(picked.start, picked.end).join("")}”</span> as
            </span>
            {labels.map((l, i) => (
              <Button key={l} type="button" size="sm" variant="outline" onClick={() => mark(l)}>
                {i < 9 && <Badge variant="secondary" className="px-1 py-0 font-mono text-[11px]">{i + 1}</Badge>}
                {l}
              </Button>
            ))}
            <form className="flex gap-1" onSubmit={(e) => (e.preventDefault(), mark(typed))}>
              <Input aria-label="New label" value={typed} onChange={(e) => setTyped(e.target.value)} placeholder="New label" className="h-8 w-32" />
              <Button type="submit" size="sm" variant="ghost" disabled={!typed.trim()}>
                Add
              </Button>
            </form>
          </>
        ) : (
          <span className="text-muted-foreground">{props.start.length ? "Starting from the model's entities. " : ""}Select text to mark an entity.</span>
        )}
      </div>
      {spans.length > 0 && (
        <ul className="flex flex-wrap gap-1.5" aria-label="Entities">
          {spans.map((s) => (
            <li key={`${s.start}-${s.end}`}>
              <Badge variant="outline" className="gap-1 pr-0.5">
                <span className="font-medium">{s.label}</span>
                <span className="max-w-48 truncate text-muted-foreground">{Array.from(text).slice(s.start, s.end).join("")}</span>
                <button
                  type="button"
                  className="rounded p-0.5 hover:bg-muted"
                  aria-label={`Remove ${s.label}`}
                  onClick={() => setSpans((all) => all.filter((x) => x !== s))}
                >
                  <X className="size-3" aria-hidden="true" />
                </button>
              </Badge>
            </li>
          ))}
        </ul>
      )}
      <div className="flex gap-2">
        <SubmitButton type="button" busy={busy} icon={<Check aria-hidden="true" />} onClick={save}>
          {spans.length ? `Save ${spans.length} ${spans.length === 1 ? "entity" : "entities"}` : "Save: no entities"}
        </SubmitButton>
        <Button type="button" variant="ghost" onClick={props.onSkip} disabled={busy}>
          <SkipForward aria-hidden="true" />
          Pass over
        </Button>
      </div>
    </div>
  );
}
