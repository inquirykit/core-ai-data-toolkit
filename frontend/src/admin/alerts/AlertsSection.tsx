import type { ReactNode } from "react";
import { BellRing } from "lucide-react";
import { cn } from "@/lib/utils";
import { useApi } from "../../shared/api";
import { useHash } from "../../shared/browser";
import { EmptyCard, StatusDot } from "../../shared/components";
import { fmtAgo, plural } from "../../shared/format";
import { errorText, poll } from "../../shared/query";
import { POLL_IDLE_MS } from "../../shared/tasks";
import type { AlertMeasure, AlertRule } from "./alerts";
import { DetailSkeleton, ListCard, MasterDetail, NavRow, NewLink, NoRows } from "../layout";
import { AlertEditor } from "./AlertsEditor";
import { alertHash, fmtCondition, fmtValue, locationFromHash, stateTone, type AlertLocation } from "./alerts";

/**
 * /admin#/alerts: the alert rules with their states on the left (GET /admin/alerts, polled slowly, as checks run every
 * minute or so); on the right the chosen one's editor, with a check now, or a new one's. A rule firing or resolving
 * is a webhook event (alert.fired, alert.resolved), which the endpoints in Jobs' webhooks may name.
 */
export function AlertsSection() {
  const client = useApi();
  const loc = useHash(locationFromHash);
  const query = client.useQuery("get", "/admin/alerts", undefined, poll(POLL_IDLE_MS));
  const data = query.data ?? null;

  let view: ReactNode;
  if (!data) view = <DetailSkeleton />;
  else if (loc.view === "new") view = <AlertEditor key="new" loaded={null} measures={data.measures} kinds={data.kinds} />;
  else if (loc.view === "edit") {
    const current = data.rules.find((r) => r.name === loc.name);
    view = current ? (
      <AlertEditor key={current.name} loaded={current} measures={data.measures} kinds={data.kinds} />
    ) : (
      <EmptyCard icon={BellRing} title={`No alert named ${loc.name}`} body="It may have been deleted. Pick one on the left." />
    );
  } else {
    view = (
      <EmptyCard
        icon={BellRing}
        title={data.rules.length ? "Pick a rule" : "No alerts yet"}
        body={
          <>
            A rule watches one figure of the service (the error rate or latency of requests, failed or waiting tasks, the time since a backup last
            succeeded, free disk) and compares it with a threshold every minute or so. When it starts to hold, <code>alert.fired</code> goes to the
            webhooks, and <code>alert.resolved</code> when it stops: add an endpoint for them in Jobs, under Webhooks.
          </>
        }
      />
    );
  }

  return (
    <MasterDetail list={<RulesCard rules={data?.rules ?? null} measures={data?.measures ?? []} loc={loc} error={errorText(query.error)} reload={query.refetch} />}>
      {/* One child: the right column. */}
      <div className="min-w-0">
        {data && !data.heard && data.rules.length > 0 && (
          <p role="status" className="mb-3 rounded-md border border-warning/40 bg-warning/10 px-3 py-2 text-sm">
            Nobody hears these alerts: no <code>WEBHOOK_URLS</code> are set and no webhook endpoint names <code>alert.fired</code>. A rule that fires
            only shows here. Add an endpoint in Jobs, under Webhooks.
          </p>
        )}
        {view}
      </div>
    </MasterDetail>
  );
}

function RulesCard(props: { rules: AlertRule[] | null; measures: AlertMeasure[]; loc: AlertLocation; error: string; reload(): Promise<unknown> }) {
  const { rules, loc } = props;
  const chosen = loc.view === "edit" ? loc.name : null;
  const firing = rules?.filter((r) => r.state === "firing").length ?? 0;
  return (
    <ListCard
      title="Alerts"
      description={rules ? `${plural(rules.length, "rule")} · ${firing} firing` : "Loading…"}
      label="Alert rules"
      onRefresh={props.reload}
      action={<NewLink href={alertHash({ view: "new" })} />}
      loaded={Boolean(rules)}
      error={props.error}
    >
      {rules?.map((r) => (
        <RuleRow key={r.name} rule={r} measure={props.measures.find((m) => m.name === r.measure)} active={r.name === chosen} />
      ))}
      {rules && !rules.length && <NoRows>No rules yet</NoRows>}
    </ListCard>
  );
}

function RuleRow({ rule, measure, active }: { rule: AlertRule; measure: AlertMeasure | undefined; active: boolean }) {
  const tone = stateTone(rule.state);
  return (
    <NavRow href={alertHash({ view: "edit", name: rule.name })} active={active} tall>
      <span className="flex min-w-0 items-center gap-2">
        <span title={rule.error ? `${tone.label}; the last check failed: ${rule.error}` : tone.label} className="inline-flex">
          <StatusDot color={tone.color} live={rule.state === "firing"} />
        </span>
        <span className={cn("truncate font-mono text-[13px]", active && "font-medium", !rule.enabled && "text-muted-foreground line-through")}>{rule.name}</span>
        <span className="ml-auto shrink-0 text-[11px] text-muted-foreground" title={rule.checked ? `Checked ${fmtAgo(rule.checked)}` : undefined}>
          {fmtValue(rule, measure)}
        </span>
      </span>
      <span className="truncate pl-4 text-xs text-muted-foreground">{fmtCondition(rule, measure)}</span>
    </NavRow>
  );
}
