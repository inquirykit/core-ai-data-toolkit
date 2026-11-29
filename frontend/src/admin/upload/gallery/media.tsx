// What fills a gallery tile: the file itself, as far as the browser can show it. A picture (and, once made smaller,
// the smaller one set in its corner), a video's first frame that plays while the pointer is over it, a recording's
// play button, the first lines of a text or the first rows of a table; an icon for the rest, and for what the browser
// cannot open (a HEIC photo in Chrome, say).
import { useEffect, useRef, useState } from "react";
import { Pause, Play } from "lucide-react";
import { cn } from "@/lib/utils";
import { GroupIcon } from "../board/parts";
import { useFileUrl } from "../board/sizes";
import { GROUP, type Dropped } from "../read/sniff";
import type { Squeezed } from "../shrink/targets";

/** ``hover``: the pointer is over the tile (a video plays); ``roomy``: the tile is large enough for the smaller copy. */
export function Media({ d, sq, hover, roomy }: { d: Dropped; sq?: Squeezed; hover: boolean; roomy: boolean }) {
  const [broken, setBroken] = useState(false);
  if (broken) return <Face d={d} />;
  if (d.group === "image") return <Picture d={d} sq={sq} roomy={roomy} onBroken={() => setBroken(true)} />;
  if (d.group === "video") return <Video d={d} hover={hover} onBroken={() => setBroken(true)} />;
  if (d.group === "audio") return <Recording d={d} />;
  if (d.group === "text" || d.group === "data") return <Excerpt d={d} />;
  return <Face d={d} />;
}

function Picture({ d, sq, roomy, onBroken }: { d: Dropped; sq?: Squeezed; roomy: boolean; onBroken(): void }) {
  const url = useFileUrl(d.file);
  const drawing = d.kind === "SVG drawing";
  const made = sq?.state === "done" && sq.preview && sq.width && sq.height ? sq : undefined;
  return (
    <>
      {url && (
        <img
          src={url}
          alt=""
          draggable={false}
          onError={onBroken}
          className={cn("absolute inset-0 size-full", drawing ? "bg-white/[0.04] object-contain p-8" : "object-cover")}
        />
      )}
      {made && roomy && (
        <img
          src={made.preview}
          alt="The smaller copy"
          draggable={false}
          className="absolute right-4 bottom-[72px] w-[32%] max-w-[220px] rounded-xl object-cover shadow-[0_12px_40px_rgba(0,0,0,0.55)] ring-1 ring-white/40 animate-in fade-in zoom-in-95"
          style={{ aspectRatio: `${made.width} / ${made.height}` }}
        />
      )}
    </>
  );
}

function Video({ d, hover, onBroken }: { d: Dropped; hover: boolean; onBroken(): void }) {
  const url = useFileUrl(d.file);
  const video = useRef<HTMLVideoElement>(null);
  useEffect(() => {
    const v = video.current;
    if (!v) return;
    if (hover) void v.play().catch(() => undefined);
    else v.pause();
  }, [hover]);
  // "#t=0.1" has the browser show a frame, not black, before it plays.
  return url ? (
    <video ref={video} src={`${url}#t=0.1`} muted loop playsInline preload="metadata" onError={onBroken} className="absolute inset-0 size-full object-cover" />
  ) : null;
}

/** Bars of a recording's look, the same for the same file: not its sound, which is not read here. */
function bars(seed: string, n: number): number[] {
  let h = 2166136261;
  for (const c of seed) h = Math.imul(h ^ c.charCodeAt(0), 16777619);
  return Array.from({ length: n }, (_, i) => {
    h = Math.imul(h ^ (h >>> 13), 1274126177) + i;
    return 0.25 + (((h >>> 0) % 1000) / 1000) * 0.75 * Math.sin((Math.PI * (i + 1)) / (n + 1));
  });
}

function Recording({ d }: { d: Dropped }) {
  const url = useFileUrl(d.file);
  const audio = useRef<HTMLAudioElement>(null);
  const [playing, setPlaying] = useState(false);
  const color = GROUP.audio.color;
  return (
    <div className="absolute inset-0 grid place-content-center" style={{ background: `radial-gradient(120% 100% at 20% 10%, ${color}30, transparent 60%), linear-gradient(160deg, #141b33, #0a0f1f)` }}>
      <div className="flex h-24 items-center gap-[3px] px-10 opacity-80" aria-hidden="true">
        {bars(d.name, 48).map((b, i) => (
          <span key={i} className="w-1 rounded-full" style={{ height: `${b * 100}%`, background: color }} />
        ))}
      </div>
      {url && <audio ref={audio} src={url} preload="none" onEnded={() => setPlaying(false)} onPause={() => setPlaying(false)} onPlay={() => setPlaying(true)} />}
      <button
        type="button"
        aria-label={playing ? `Pause ${d.name}` : `Play ${d.name}`}
        className="absolute top-1/2 left-1/2 grid size-14 -translate-x-1/2 -translate-y-1/2 place-content-center rounded-full bg-white/90 text-slate-950 shadow-xl transition hover:scale-105 hover:bg-white"
        onClick={(e) => {
          e.stopPropagation();
          const a = audio.current;
          if (!a) return;
          if (a.paused) void a.play().catch(() => undefined);
          else a.pause();
        }}
      >
        {playing ? <Pause className="size-6" aria-hidden="true" /> : <Play className="ml-0.5 size-6" aria-hidden="true" />}
      </button>
    </div>
  );
}

/** How much of a text is read to show its start. */
const HEAD = 4096;

/** A text's first lines, or a table's first rows under its columns. */
function Excerpt({ d }: { d: Dropped }) {
  const [text, setText] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    void d.file
      .slice(0, HEAD)
      .text()
      .then((t) => live && setText(t), () => live && setText(""));
    return () => {
      live = false;
    };
  }, [d.file]);
  const table = d.kind === "CSV table" || d.kind === "TSV table";
  const lines = (text ?? "").split(/\r?\n/).slice(0, 40);
  if (d.size > HEAD) lines.pop();
  const cells = (line: string) => line.split(d.kind === "TSV table" ? "\t" : /[,;|]/).slice(0, 8);
  return (
    // It fades out above the tile's name and numbers, which it would run under.
    <div className="absolute inset-0 bg-[linear-gradient(160deg,#121a31,#0a0f1f)]">
      <div className="absolute inset-x-0 top-0 bottom-[92px] overflow-hidden px-5 pt-16 font-mono text-[11.5px] leading-[1.55] text-white/70 [mask-image:linear-gradient(to_bottom,black_65%,transparent)]">
      {table ? (
        <table className="w-full table-fixed border-collapse">
          <tbody>
            {lines.filter(Boolean).map((line, i) => (
              <tr key={i} className={cn("border-b border-white/[0.06]", i === 0 && "text-white/90")}>
                {cells(line).map((c, j) => (
                  <td key={j} className="truncate py-1 pr-3">
                    {c.replace(/^"|"$/g, "")}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <pre className="whitespace-pre-wrap break-words">{lines.join("\n")}</pre>
      )}
      </div>
    </div>
  );
}

/** A file the browser cannot show: its kind's icon, in its colour. */
function Face({ d }: { d: Dropped }) {
  const color = GROUP[d.group].color;
  return (
    <div
      className="absolute inset-0 grid place-content-center justify-items-center gap-3"
      style={{ background: `radial-gradient(120% 100% at 25% 15%, ${color}2e, transparent 60%), linear-gradient(160deg, #121a31, #0a0f1f)` }}
    >
      <GroupIcon group={d.group} color={color} className="size-16" />
      <span className="text-sm text-white/65">{d.kind}</span>
    </div>
  );
}
