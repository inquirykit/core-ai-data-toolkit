// What each /admin section draws, by its menu entry (shared/nav.ts): a menu
// entry without a view here, or a view the menu does not list, fails tsc.
// AdminApp draws the one the hash names, with what it loads for them all, waiting for its script.
import type { ReactNode } from "react";
import { lazyPart } from "../shared/browser";
import type { Section } from "../shared/nav";
import type { AdminConfig, Stats } from "../shared/types";
import type { CatalogInfo } from "./catalog";
import { OverviewSection } from "./overview/OverviewSection";

// Each section but the overview, which opens first, is loaded when it is first opened: a script of its own.
const ActivitySection = lazyPart(() => import("./activity/ActivitySection").then((m) => ({ default: m.ActivitySection })));
const AlertsSection = lazyPart(() => import("./alerts/AlertsSection").then((m) => ({ default: m.AlertsSection })));
const AuditSection = lazyPart(() => import("./audit/AuditSection").then((m) => ({ default: m.AuditSection })));
const AutoGluonSection = lazyPart(() => import("./autogluon/AutoGluonSection").then((m) => ({ default: m.AutoGluonSection })));
const BackupsSection = lazyPart(() => import("./backups/BackupsSection").then((m) => ({ default: m.BackupsSection })));
const CustomNodesSection = lazyPart(() => import("./workflows/CustomNodes").then((m) => ({ default: m.CustomNodesSection })));
const DataSection = lazyPart(() => import("./data/DataSection").then((m) => ({ default: m.DataSection })));
const DeskSection = lazyPart(() => import("./desk/DeskSection").then((m) => ({ default: m.DeskSection })));
const EnrichersSection = lazyPart(() => import("./enrichers/EnrichersSection").then((m) => ({ default: m.EnrichersSection })));
const EvalsSection = lazyPart(() => import("./evals/EvalsSection").then((m) => ({ default: m.EvalsSection })));
const EvidenceSection = lazyPart(() => import("./evidence/EvidenceSection").then((m) => ({ default: m.EvidenceSection })));
const JobsSection = lazyPart(() => import("./jobs/JobsSection").then((m) => ({ default: m.JobsSection })));
const KeysSection = lazyPart(() => import("./keys/KeysSection").then((m) => ({ default: m.KeysSection })));
const ModelsSection = lazyPart(() => import("./ModelsSection").then((m) => ({ default: m.ModelsSection })));
const PlaygroundSection = lazyPart(() => import("./playground/PlaygroundSection").then((m) => ({ default: m.PlaygroundSection })));
const RemotesSection = lazyPart(() => import("./remotes/RemotesSection").then((m) => ({ default: m.RemotesSection })));
const RunningSection = lazyPart(() => import("./RunningSection").then((m) => ({ default: m.RunningSection })));
const ServersSection = lazyPart(() => import("./servers/ServersSection").then((m) => ({ default: m.ServersSection })));
const SettingsSection = lazyPart(() => import("./settings/SettingsSection").then((m) => ({ default: m.SettingsSection })));
const WorkflowsSection = lazyPart(() => import("./workflows/WorkflowsSection").then((m) => ({ default: m.WorkflowsSection })));

/** What the dashboard loads for every section. */
export interface Dashboard {
  config: AdminConfig;
  /** GET /admin/stats over the time window, polled; null until it first arrives */
  stats: Stats | null;
  catalog: CatalogInfo;
}

export interface SectionView {
  render(d: Dashboard): ReactNode;
  /** It shows figures over the time window, so the header offers it (Activity & logs has a range of its own). */
  windowed?: boolean;
  /** It fills the page's height to its foot: the playground's chat keeps its input at the bottom; "edges", its width too (a board). */
  fill?: boolean | "edges";
}

export const SECTIONS: Record<Section, SectionView> = {
  overview: { windowed: true, render: (d) => <OverviewSection config={d.config} stats={d.stats} /> },
  models: { render: (d) => <ModelsSection stats={d.stats} /> },
  running: { windowed: true, render: (d) => <RunningSection stats={d.stats} catalog={d.catalog} /> },
  servers: { render: () => <ServersSection /> },
  playground: { fill: true, render: () => <PlaygroundSection /> },
  activity: { render: (d) => <ActivitySection monitoring={d.stats ? d.stats.monitoring.enabled : null} /> },
  alerts: { render: () => <AlertsSection /> },
  audit: { render: () => <AuditSection /> },
  evals: { render: (d) => <EvalsSection catalog={d.catalog} /> },
  autogluon: { render: () => <AutoGluonSection /> },
  jobs: { render: () => <JobsSection /> },
  workflows: { render: () => <WorkflowsSection /> },
  "custom-nodes": { render: () => <CustomNodesSection /> },
  desk: { fill: "edges", render: () => <DeskSection /> },
  data: { render: () => <DataSection /> },
  remotes: { render: () => <RemotesSection /> },
  enrichers: { render: () => <EnrichersSection /> },
  evidence: { render: () => <EvidenceSection /> },
  keys: { render: () => <KeysSection /> },
  backups: { render: () => <BackupsSection /> },
  settings: { render: (d) => <SettingsSection config={d.config} stats={d.stats} /> },
};
