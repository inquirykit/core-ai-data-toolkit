// The "Server log" tab of Activity & logs: the server's lines whatever the
// range (useServerLog), its toolbar (the lowest level, a search, follow,
// clear), and the lines, following the newest unless the reader scrolls up,
// each level in its colour.
import { useEffect, useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Eraser } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { useApi } from "../../shared/api";
import { SelectInput, StatusDot } from "../../shared/components";
import { fmtTime } from "../../shared/format";
import { poll } from "../../shared/query";
import { filterLogs, LOG_LEVELS, mergeLogs, type LogLevel, type LogLine, type Logs } from "./activity";

const LOG_LIMIT = 2000;
// How often the log is read while its tab shows, as the range is.
const SHOWN_MS = 5000;
// How often it is read while another tab shows, for the count on its tab: only the lines since the last read.
const COUNT_MS = 30_000;

/** What shows before the first load. */
const NO_LINES: LogLine[] = [];

/** The server log so far: each load adds the lines after the last one. */
interface FetchedLogs {
  lines: LogLine[];
  info: Pick<Logs, "capacity" | "level">;
}

/** Each level's colour: the dot of its lines and of the level filter's options. */
export const LEVEL_COLOR: Record<LogLine["level"], string> = {
  DEBUG: "var(--axis)",
  INFO: "var(--muted-foreground)",
  WARNING: "var(--warning)",
  ERROR: "var(--critical)",
  CRITICAL: "var(--critical)",
};

/**
 * The server log, polled while its tab shows (``shown``) and now and then for the tab's count: each load asks for the
 * lines after the last one the cache holds. With the toolbar's choices, and the lines they leave (``visible``).
 */
export function useServerLog(shown: boolean) {
  const client = useApi();
  const queries = useQueryClient();
  const [level, setLevel] = useState<LogLevel>("INFO");
  const [search, setSearch] = useState("");
  const [follow, setFollow] = useState(true);
  const [clearedBefore, setClearedBefore] = useState(0);
  const load = useQuery({
    queryKey: ["admin", "logs"],
    queryFn: async ({ signal, queryKey }): Promise<FetchedLogs> => {
      const lines = queries.getQueryData<FetchedLogs>(queryKey)?.lines ?? [];
      const log = await client.get("/admin/logs", { params: { query: { after_id: lines.length ? lines[lines.length - 1].id : 0, limit: LOG_LIMIT } }, signal });
      return { lines: mergeLogs(lines, log.lines, log.capacity), info: { capacity: log.capacity, level: log.level } };
    },
    ...poll(shown ? SHOWN_MS : COUNT_MS),
  });
  const lines = load.data?.lines ?? NO_LINES;
  const visible = useMemo(() => filterLogs(lines.filter((l) => l.id > clearedBefore), level, search), [lines, clearedBefore, level, search]);
  return {
    visible,
    info: load.data?.info ?? null,
    refetch: load.refetch,
    level,
    setLevel,
    search,
    setSearch,
    follow,
    setFollow,
    /** Hide the lines so far: those that come next show. */
    clear: () => setClearedBefore(lines.length ? lines[lines.length - 1].id : 0),
  };
}

export type ServerLog = ReturnType<typeof useServerLog>;

/** The log tab's choices, beside the tabs while it shows. */
export function LogToolbar({ log }: { log: ServerLog }) {
  return (
    <div className="flex flex-wrap items-center gap-2 sm:ml-auto">
      <SelectInput
        size="sm"
        className="w-32"
        aria-label="Lowest level shown"
        value={log.level}
        onChange={(v) => log.setLevel(v as LogLevel)}
        options={LOG_LEVELS.map((level) => ({
          value: level,
          label: (
            <>
              <StatusDot color={LEVEL_COLOR[level]} /> {level === "DEBUG" ? "All levels" : `${level} and up`}
            </>
          ),
        }))}
      />
      <Input
        type="search"
        aria-label="Search the log"
        placeholder="Search…"
        className="h-8 w-52 text-sm"
        value={log.search}
        onChange={(e) => log.setSearch(e.target.value)}
      />
      <label className="flex items-center gap-2 text-sm">
        <Switch checked={log.follow} onCheckedChange={log.setFollow} aria-label="Follow new lines" />
        Follow
      </label>
      <Button type="button" variant="ghost" size="sm" onClick={log.clear}>
        <Eraser aria-hidden="true" />
        Clear
      </Button>
    </div>
  );
}

export function LogView({ log }: { log: ServerLog }) {
  const ref = useRef<HTMLOListElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (el && log.follow) el.scrollTop = el.scrollHeight;
  }, [log.visible, log.follow]);

  const onScroll = () => {
    const el = ref.current;
    if (!el || !log.follow) return;
    if (el.scrollHeight - el.scrollTop - el.clientHeight > 40) log.setFollow(false);
  };

  if (!log.visible.length) {
    return <p className="py-16 text-center text-sm text-muted-foreground">No log lines match</p>;
  }
  return (
    <ol
      ref={ref}
      onScroll={onScroll}
      className="max-h-[600px] overflow-y-auto bg-muted/20 px-4 py-2 font-mono text-[12.5px] leading-5"
      aria-label="Server log"
    >
      {log.visible.map((l) => (
        <li
          key={l.id}
          className="grid grid-cols-[4.75rem_minmax(0,1fr)] gap-x-3 border-b border-border/40 py-1 last:border-0 sm:grid-cols-[4.75rem_5.25rem_minmax(0,1fr)]"
        >
          <span className="text-muted-foreground tabular-nums" title={new Date(l.ts * 1000).toLocaleString()}>
            {fmtTime(l.ts)}
          </span>
          <span className="flex items-center gap-1.5 text-xs font-medium" style={{ color: l.levelno >= 30 ? LEVEL_COLOR[l.level] : undefined }}>
            <StatusDot color={LEVEL_COLOR[l.level] ?? "var(--axis)"} />
            {l.level}
          </span>
          <span className="min-w-0 whitespace-pre-wrap [overflow-wrap:anywhere] max-sm:col-span-2">
            <span className="text-muted-foreground">{l.logger} </span>
            {l.message}
          </span>
        </li>
      ))}
    </ol>
  );
}
