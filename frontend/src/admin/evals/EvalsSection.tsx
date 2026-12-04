// /admin#/evals: datasets on the left; on the right the chosen dataset
// (EvalsDataset.tsx: its examples and runs), a run (EvalsRun.tsx: its items
// and scores, with scoring and the LLM judge), or two runs side by side
// (EvalsCompare.tsx).

import { useState, type FormEvent } from "react";
import { ChevronRight, FlaskConical, Plus } from "lucide-react";
import { Input } from "@/components/ui/input";
import { useAction } from "../../shared/action";
import { useApi } from "../../shared/api";
import { useHash } from "../../shared/browser";
import { errorText } from "../../shared/query";
import { EmptyCard, Field, Notice, SubmitButton } from "../../shared/components";
import { fmtInt, plural } from "../../shared/format";
import type { Dataset } from "./evals";
import { evalsFromHash, evalsHref } from "./evals";
import { CompareView } from "./EvalsCompare";
import { DatasetView } from "./EvalsDataset";
import { RunView } from "./EvalsRun";
import { DetailSkeleton, ListCard, MasterDetail, NavRow, NoRows } from "../layout";
import type { CatalogInfo } from "../catalog";
import { DATASETS } from "../../shared/keys";

export function EvalsSection({ catalog }: { catalog: CatalogInfo }) {
  const client = useApi();
  const loc = useHash(evalsFromHash);
  const query = client.useQuery("get", "/admin/datasets", undefined, { select: (d) => d.datasets });
  const datasets = query.data ?? null;
  const error = errorText(query.error);

  const current = datasets?.find((d) => d.id === loc.dataset);
  return (
    <MasterDetail list={<DatasetsCard datasets={datasets} current={loc.dataset} error={error} reload={query.refetch} />}>
      {!datasets ? (
        <DetailSkeleton />
      ) : loc.dataset && !current ? (
        <EmptyCard icon={FlaskConical} title="No such dataset" body="It may have been deleted. Pick one on the left." />
      ) : current && loc.compare ? (
        <CompareView key={loc.compare.join()} dataset={current} runs={loc.compare} />
      ) : current && loc.run ? (
        <RunView key={loc.run} dataset={current} runId={loc.run} />
      ) : current ? (
        <DatasetView key={current.id} dataset={current} catalog={catalog} />
      ) : (
        <EmptyCard
          icon={FlaskConical}
          title={datasets.length ? "Pick a dataset" : "No datasets yet"}
          body="A dataset is a set of example inputs, with reference answers when you have them. Save requests to one from Activity & logs, or add examples here; then run models over it, score the outputs, and compare runs side by side."
        />
      )}
    </MasterDetail>
  );
}

// ---------------------------------------------------------------- datasets
function DatasetsCard(props: { datasets: Dataset[] | null; current: string | null; error: string; reload(): Promise<unknown> }) {
  const client = useApi();
  const [name, setName] = useState("");

  const create = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      const created = await client.post("/admin/datasets", { body: { name: name.trim() } });
      setName("");
      return created;
    },
    { notice: true, invalidates: [DATASETS] },
  );
  // The section shows a dataset from the list, so the new one opens once the list has loaded again.
  const submit = async (event: FormEvent) => {
    const created = await create.run(event);
    if (created) location.hash = evalsHref(created.id);
  };

  const runs = props.datasets?.reduce((n, d) => n + d.runs, 0) ?? 0;
  return (
    <ListCard
      title="Datasets"
      description={props.datasets ? `${props.datasets.length} · ${fmtInt(runs)} ${runs === 1 ? "run" : "runs"}` : "Loading…"}
      label="Datasets"
      onRefresh={props.reload}
      loaded={Boolean(props.datasets)}
      error={props.error}
      footer={
        <form className="grid gap-2" onSubmit={submit}>
          <Field label="New dataset">
            <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="Name" required maxLength={120} />
          </Field>
          <SubmitButton size="sm" busy={create.busy} icon={<Plus aria-hidden="true" />} disabled={!name.trim()}>
            Create
          </SubmitButton>
          <Notice notice={create.notice} />
        </form>
      }
    >
      {props.datasets?.map((d) => (
        <NavRow key={d.id} href={evalsHref(d.id)} active={d.id === props.current}>
          <span className="min-w-0 flex-1 truncate">{d.name}</span>
          <span className="text-xs text-muted-foreground tabular-nums">
            {fmtInt(d.examples)} · {plural(d.runs, "run")}
          </span>
          <ChevronRight aria-hidden="true" />
        </NavRow>
      ))}
      {props.datasets && !props.datasets.length && <NoRows>None yet</NoRows>}
    </ListCard>
  );
}
