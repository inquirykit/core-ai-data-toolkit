// What a file is: how that was told, its facts, its columns or entries, its hash.
import { fmtBytes } from "../../../shared/format";
import type { Dropped } from "../read/sniff";

const TOLD: Record<Dropped["told"], string> = { signature: "its contents", extension: "its name", browser: "the browser's type", guess: "a guess from its text" };

export function Details({ d }: { d: Dropped }) {
  if (!d.ready) return <p className="text-xs text-muted-foreground">Reading it…</p>;
  const facts: [string, string][] = [
    ["Kind", d.kind],
    ["Known by", TOLD[d.told]],
    ...(d.folder ? [["Folder", d.folder] as [string, string]] : []),
    ["Size", `${fmtBytes(d.size)} (${d.size.toLocaleString("en-US")} bytes)`],
    ...d.facts,
  ];
  return (
    <>
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs tabular-nums">
        {facts.map(([k, v]) => (
          <div key={k} className="contents">
            <dt className="text-muted-foreground">{k}</dt>
            <dd className="wrap-anywhere">{v}</dd>
          </div>
        ))}
      </dl>
      {d.list && (
        <div className="grid gap-1">
          <span className="text-xs text-muted-foreground">{d.list.label}</span>
          <div className="flex flex-wrap gap-1">
            {d.list.items.slice(0, 40).map((it, i) => (
              <span key={`${it}${i}`} className="rounded bg-muted px-1.5 py-0.5 font-mono text-[11px]">
                {it}
              </span>
            ))}
          </div>
        </div>
      )}
      {d.sha256 && (
        <p className="grid gap-0.5">
          <span className="text-xs text-muted-foreground">SHA-256</span>
          <span className="font-mono text-[10.5px] break-all text-muted-foreground">{d.sha256}</span>
        </p>
      )}
    </>
  );
}
