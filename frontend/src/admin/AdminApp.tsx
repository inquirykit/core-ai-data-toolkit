import { Activity, Suspense, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ApiProvider } from "../shared/api";
import { Boundary } from "../shared/boundary";
import { useHash } from "../shared/browser";
import { Segmented, StatusDot } from "../shared/components";
import { fmtTime } from "../shared/format";
import { navItem, sectionFromHash } from "../shared/nav";
import { errorText, poll } from "../shared/query";
import { ADMIN_KEY_STORAGE, useSession } from "../shared/session";
import { LoginForm, PageMain, Shell, SignInFrame } from "../shared/Shell";
import type { StatsWindow } from "../shared/types";
import { useMenuStatus } from "./MenuStatus";
import { catalogInfo, MODEL_IDS_LIST, NO_CATALOG } from "./catalog";
import { DetailSkeleton } from "./layout";
import { SECTIONS } from "./sections";
import { Upload } from "./upload/Upload";

const REFRESH_MS = 5000;
const WINDOW_LABELS: Record<StatsWindow, string> = { "1h": "1 hour", "24h": "24 hours", "7d": "7 days" };
const WINDOWS = Object.entries(WINDOW_LABELS) as [StatsWindow, string][];
const wholeHash = (hash: string) => hash;

export function AdminApp() {
  const session = useSession(ADMIN_KEY_STORAGE);
  const { client } = session;
  const [window, setWindow] = useState<StatsWindow>("1h");
  const section = useHash(sectionFromHash);
  const hash = useHash(wholeHash);
  // While the upload board covers the window, the page under it is hidden and its effects (polling, live charts)
  // paused; it keeps its state for when the board closes.
  const [uploading, setUploading] = useState(false);

  // Start (and start over after each sign-in, which loads every query again). A fresh instance goes through the
  // setup wizard first.
  const config = useQuery({
    queryKey: ["admin", "start"],
    queryFn: async ({ signal }) => {
      try {
        if ((await client.get("/admin/setup/status", { signal })).needed) {
          location.replace(`/admin/setup${location.hash}`);
          return new Promise<never>(() => {}); // the page is leaving
        }
      } catch {
        /* fall through to the dashboard */
      }
      return client.get("/admin/config", { signal });
    },
  });
  const ready = config.data !== undefined;
  const catalog = client.useQuery("get", "/models/list", undefined, { select: catalogInfo, enabled: ready });

  // Polled while the dashboard shows; at once when the window changes or the tab comes back.
  const live = ready && !session.login;
  const stats = client.useQuery("get", "/admin/stats", { params: { query: { window } } }, { ...poll(REFRESH_MS), enabled: live });
  const statsError = errorText(stats.error);
  const updated = statsError ? `Update failed: ${statsError}` : stats.dataUpdatedAt ? `Updated ${fmtTime(stats.dataUpdatedAt / 1000)}` : "";
  // Above the ApiProvider below, so given the client.
  const menu = useMenuStatus(client, stats.data ?? null, statsError, live);

  const configError = errorText(config.error);
  const login = session.login ?? (configError ? { message: `The service did not answer: ${configError}` } : null);
  const view = SECTIONS[section];

  // Until a key opens it, the sign-in form is the whole page, with no menu to reach the sections by. With no key
  // kept, the first answer is awaited on that page too: it is most likely the refusal that asks for one.
  const signIn = Boolean(login || (!ready && !session.hasKey));
  const form = signIn && (
    <SignInFrame>
      {login && (
        <LoginForm
          title="Admin key"
          description={
            <>
              Enter <code>ADMIN_API_KEY</code>, or <code>API_KEY</code> if no admin key is set. It is kept for this browser
              tab only.
            </>
          }
          submitLabel="Open dashboard"
          message={login.message}
          onSubmit={session.signIn}
        />
      )}
    </SignInFrame>
  );

  return (
    <ApiProvider value={client}>
      {form || (
        <>
          <Activity mode={uploading ? "hidden" : "visible"}>
            <Shell
              active={section}
              badges={menu.badges}
              status={menu.status}
              actions={
                live && (
                  <>
                    {view.windowed && <Segmented<StatsWindow> label="Time window" options={WINDOWS} value={window} onChange={setWindow} />}
                    <span className="flex items-center gap-2 text-xs text-muted-foreground tabular-nums" aria-live="polite">
                      {updated && <StatusDot color={statsError ? "var(--critical)" : "var(--good)"} live={!statsError} />}
                      {updated}
                    </span>
                  </>
                )
              }
              // From the first frame while a key is kept, so the menu does not move when the first loads come.
              onSignOut={session.hasKey ? session.signOut : undefined}
            >
              {config.data && (
                <PageMain className={view.fill ? "flex-1 pb-0 lg:pb-0" : undefined}>
                  {/* A section that throws shows what failed in its place, the menu still works, and a link followed
                      (another section, another view of it) draws it again. */}
                  <Boundary what={navItem(section).label} resetKey={hash}>
                    <Suspense fallback={<DetailSkeleton />}>
                      {view.render({
                        config: config.data,
                        stats: stats.data ?? null,
                        catalog: catalog.data ?? NO_CATALOG,
                      })}
                    </Suspense>
                  </Boundary>
                </PageMain>
              )}
            </Shell>
          </Activity>

          <datalist id={MODEL_IDS_LIST}>
            {Object.keys((catalog.data ?? NO_CATALOG).tasksOf)
              .sort()
              .map((id) => (
                <option key={id} value={id} />
              ))}
          </datalist>
        </>
      )}
      {/* In the same place whether the form shows or not, so a sign-in asked for in the middle of an upload (a key
          revoked while files go up) keeps its board: hidden behind the form, its files and what was sent are there
          after. */}
      {ready && (
        <Activity mode={signIn ? "hidden" : "visible"}>
          <Upload onOpenChange={setUploading} />
        </Activity>
      )}
    </ApiProvider>
  );
}
