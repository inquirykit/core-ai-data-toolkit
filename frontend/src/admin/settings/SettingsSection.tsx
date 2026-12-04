// /admin#/settings: the warnings about exposing the service (on the Overview
// too), how the pages look, the settings /admin may change, and the
// configuration and the process, folded on the Overview.
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { CollapsibleCard, Facts } from "../../shared/components";
import { fmtDuration, fmtGB } from "../../shared/format";
import { ThemeToggle } from "../../shared/Shell";
import { STYLES, useTheme, type StyleChoice } from "../../shared/theme";
import type { AdminConfig, Stats } from "../../shared/types";
import { SettingsEditor } from "./SettingsEditor";
import { Warnings } from "./Warnings";

export function SettingsSection({ config, stats }: { config: AdminConfig; stats: Stats | null }) {
  return (
    <>
      <Warnings warnings={config.warnings} />
      <Appearance />
      <SettingsEditor />
      <ConfigAndProcess config={config} stats={stats} />
    </>
  );
}

/** Light or dark, and the style: kept by the browser (theme.ts), not the service, so they are not among its settings. */
function Appearance() {
  return (
    <Card className="gap-4">
      <CardHeader>
        <CardTitle>Appearance</CardTitle>
        <CardDescription>Kept in this browser</CardDescription>
      </CardHeader>
      <CardContent>
        <Facts
          className="items-center"
          rows={[
            ["Theme", <ThemeToggle />],
            ["Style", <StylePicker />],
          ]}
        />
      </CardContent>
    </Card>
  );
}

/** Settings and figures as the rows of a boxed Facts; a list is joined. */
function KeyValues({ entries }: { entries: [string, unknown][] }) {
  return <Facts boxed mono rows={entries.map(([k, v]) => [k, Array.isArray(v) ? (v.length ? v.join(", ") : "(empty)") : String(v)])} />;
}

function processEntries(stats: Stats): [string, unknown][] {
  const p = stats.process;
  const entries: [string, unknown][] = [
    ["device", p.device],
    ["pid", p.pid],
    ["python", p.python],
    ["uptime", fmtDuration(p.uptime_s)],
  ];
  if (p.cpu_percent != null) entries.push(["cpu", `${p.cpu_percent.toFixed(0)}% of 1 core · ${p.cpu_count} cores`]);
  if (p.rss_gb != null) entries.push(["process memory", fmtGB(p.rss_gb)]);
  if (p.host_memory) {
    entries.push(["host memory", `${fmtGB(p.host_memory.available_gb)} free of ${fmtGB(p.host_memory.total_gb)}`]);
  }
  for (const g of p.gpus) entries.push([`gpu ${g.index}`, `${g.name} · ${fmtGB(g.allocated_gb)} used of ${fmtGB(g.total_gb)}`]);
  const m = stats.monitoring;
  entries.push([
    "monitoring",
    m.enabled ? `on · kept ${m.retention_days} days${m.dropped ? ` · ${m.dropped} rows dropped` : ""}` : "off",
  ]);
  return entries;
}

function ConfigAndProcess({ config, stats, open }: { config: AdminConfig; stats: Stats | null; open?: boolean }) {
  return (
    <CollapsibleCard title="Configuration and process" defaultOpen={open}>
      <div className="grid items-start gap-5 lg:grid-cols-2">
        <KeyValues entries={Object.entries(config.settings)} />
        <div>{stats && <KeyValues entries={processEntries(stats)} />}</div>
      </div>
    </CollapsibleCard>
  );
}

/** The style the pages are drawn in (theme.ts): each in light and dark, so it sits beside the ThemeToggle. */
function StylePicker() {
  const { style, setStyle } = useTheme();
  return (
    <Select value={style} onValueChange={(value) => setStyle(value as StyleChoice)}>
      <SelectTrigger size="sm" aria-label="Style" className="min-w-0">
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        {STYLES.map((name) => (
          <SelectItem key={name} value={name}>
            {name[0].toUpperCase() + name.slice(1)}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}
