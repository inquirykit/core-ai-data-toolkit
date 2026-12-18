// A file's card when there are few enough files to show each one (layout.ts's large and medium tiers): the file
// itself, as far as the browser can show it, under its name and, in numbers, what is sent and how far it got
// (tile.ts). A picture (and, once made smaller, the smaller one set in its corner), a video with its play button and,
// once started, its sound, place and time; a recording's play button; the first lines of a text or the first rows of
// a table; an icon for the rest, and for what the browser cannot open (a HEIC photo in Chrome, say). The controls
// neither drag the card nor pick it.
import { useEffect, useRef, useState, type ReactNode } from "react";
import { AlertTriangle, Check, Loader2, Pause, Play, Volume2, VolumeX, X } from "lucide-react";
import { cn } from "@/lib/utils";
import { GROUP, type Dropped } from "../read/sniff";
import type { Route } from "../route/rules";
import type { Squeezed } from "../shrink/targets";
import { concerns } from "./cards";
import { useUpload } from "./context";
import { GroupIcon } from "./parts";
import { useFileUrl } from "./sizes";
import { measures, progressOf, type Progress } from "./tile";

const TONE: Record<Progress["tone"], { words: string; bar: string }> = {
  plain: { words: "text-white/90", bar: "bg-white/85" },
  working: { words: "text-emerald-200", bar: "bg-emerald-300" },
  sending: { words: "text-sky-200", bar: "bg-sky-300" },
  sent: { words: "text-emerald-300", bar: "bg-emerald-400" },
  failed: { words: "text-red-300", bar: "bg-red-400" },
};

interface MediaCardProps {
  d: Dropped;
  route?: Route;
  large: boolean;
  /** The card's width on the board: a narrow one leaves out how far it got, but for its line. */
  width: number;
  /** How much the board's zoom shows: 0 far off, its name only. */
  detail: 0 | 1 | 2;
  selected?: boolean;
  /** The button that takes it off the upload, shown on hover. */
  remove?: ReactNode;
}

export function MediaCard({ d, route, large, width, detail, selected, remove }: MediaCardProps) {
  const { shrunk, session } = useUpload();
  const sq = shrunk.get(d.id);
  const sent = session.sent.get(d.id);
  const progress = progressOf(d, sq, sent);
  const warn = sent?.state === "done" ? [] : concerns(d, route);
  const tip = [d.name, ...warn, route?.why, sq?.note, sent?.state === "failed" ? sent.why : undefined].filter(Boolean).join("\n");
  const tone = TONE[progress.tone];
  const busy = progress.tone === "working" || progress.tone === "sending";
  return (
    <div
      className={cn(
        "group relative size-full cursor-grab overflow-hidden rounded-md bg-[#0b1122] text-white ring-1 active:cursor-grabbing",
        selected ? "ring-2 ring-white/80" : sent?.state === "failed" ? "ring-red-400/70" : sent?.state === "done" ? "ring-emerald-400/60" : "ring-white/10",
      )}
      title={tip}
    >
      <Media d={d} sq={sq} large={large} roomy={large && width >= 250} />
      {/* Made smaller: the card says so over the file, not only in its line. */}
      {progress.tone === "working" && (
        <span className="pointer-events-none absolute top-1.5 left-1.5 flex items-center gap-1 rounded bg-black/70 px-1.5 py-0.5 text-[10px] text-emerald-200 tabular-nums backdrop-blur-sm">
          <Loader2 className="size-3 animate-spin" aria-hidden="true" /> {Math.round((progress.share ?? 0) * 100)}%
        </span>
      )}
      <div className="pointer-events-none absolute inset-x-0 bottom-0 h-3/5 bg-gradient-to-t from-black/85 via-black/35 to-transparent" />
      <div className="absolute top-1.5 right-1.5 flex items-center gap-1">
        {sent?.state === "done" ? (
          <span className="grid size-5 place-content-center rounded-full bg-emerald-500 shadow">
            <Check className="size-3" aria-label="Sent" />
          </span>
        ) : sent?.state === "failed" ? (
          <span className="grid size-5 place-content-center rounded-full bg-red-500 shadow">
            <X className="size-3" aria-label="Not sent" />
          </span>
        ) : (
          <>
            {warn.length > 0 && (
              <span className={cn("grid size-5 place-content-center rounded-full bg-amber-400 text-slate-950 shadow", remove && "group-hover:hidden")}>
                <AlertTriangle className="size-3" aria-label={warn[0]} />
              </span>
            )}
            {remove}
          </>
        )}
      </div>
      <div className={cn("pointer-events-none absolute bottom-2 grid", large ? "inset-x-3 gap-1" : "inset-x-2 gap-0.5")}>
        <span className={cn("truncate font-medium drop-shadow", detail === 0 ? (large ? "text-2xl" : "text-lg") : large ? "text-[13.5px]" : "text-[11px]")}>{d.name}</span>
        {detail > 0 && (
          <>
            {large && warn.length > 0 && <span className="truncate text-[11px] text-amber-200">{warn[0]}</span>}
            <div className={cn("flex items-baseline justify-between gap-3 font-mono text-white/75 tabular-nums", large ? "text-[11.5px]" : "text-[9.5px]")}>
              <span className="truncate">{d.ready ? measures(d, sq) : "Reading it…"}</span>
              {/* How far a file is made smaller or sent is always said: on a narrow card, its share alone. */}
              {progress.words && (large || width >= 170 || busy) && (
                <span className={cn("shrink-0", tone.words)}>{large || width >= 170 ? progress.words : `${Math.round((progress.share ?? 0) * 100)}%`}</span>
              )}
            </div>
            <span className={cn("relative overflow-hidden rounded-full bg-white/15", busy ? "h-1" : "h-[2px]")}>
              {progress.share !== undefined && (
                <span className={cn("absolute inset-y-0 left-0 rounded-full transition-[width] duration-300", tone.bar)} style={{ width: `${Math.max(1.5, progress.share * 100)}%` }} />
              )}
            </span>
          </>
        )}
      </div>
    </div>
  );
}

/** ``roomy``: the card is large enough for the smaller copy. */
function Media({ d, sq, large, roomy }: { d: Dropped; sq?: Squeezed; large: boolean; roomy: boolean }) {
  const [broken, setBroken] = useState(false);
  if (broken) return <Face d={d} large={large} />;
  if (d.group === "image") return <Picture d={d} sq={sq} roomy={roomy} onBroken={() => setBroken(true)} />;
  if (d.group === "video") return <Video d={d} large={large} onBroken={() => setBroken(true)} />;
  if (d.group === "audio") return <Recording d={d} large={large} />;
  if (d.group === "text" || d.group === "data") return <Excerpt d={d} large={large} />;
  return <Face d={d} large={large} />;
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
          className="absolute top-2 left-2 w-[30%] max-w-[120px] rounded object-cover shadow-[0_8px_30px_rgba(0,0,0,0.55)] ring-1 ring-white/40 animate-in fade-in zoom-in-95"
          style={{ aspectRatio: `${made.width} / ${made.height}` }}
        />
      )}
    </>
  );
}

/** A click on a control is the control's: it neither picks the card nor starts a drag (``nodrag``). */
const own = (e: React.SyntheticEvent) => e.stopPropagation();

const clock = (s: number) => (Number.isFinite(s) ? `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}` : "–:––");

/** Play or pause, in the middle of the card: shown while paused, and on hover while playing. */
function PlayButton({ playing, large, name, onToggle }: { playing: boolean; large: boolean; name: string; onToggle(): void }) {
  return (
    <button
      type="button"
      aria-label={playing ? `Pause ${name}` : `Play ${name}`}
      className={cn(
        "nodrag nopan absolute top-[42%] left-1/2 grid -translate-x-1/2 -translate-y-1/2 place-content-center rounded-full bg-white/90 text-slate-950 shadow-xl transition hover:scale-105 hover:bg-white",
        large ? "size-11" : "size-7",
        playing && "opacity-0 group-hover:opacity-100 focus-visible:opacity-100",
      )}
      onClick={(e) => {
        own(e);
        onToggle();
      }}
    >
      {playing ? <Pause className={large ? "size-5" : "size-3.5"} aria-hidden="true" /> : <Play className={cn("ml-0.5", large ? "size-5" : "size-3.5")} aria-hidden="true" />}
    </button>
  );
}

/** Plays a media element or pauses it. */
const toggle = (m: HTMLMediaElement | null) => {
  if (!m) return;
  if (m.paused) void m.play().catch(() => undefined);
  else m.pause();
};

function Video({ d, large, onBroken }: { d: Dropped; large: boolean; onBroken(): void }) {
  const url = useFileUrl(d.file);
  const video = useRef<HTMLVideoElement>(null);
  const [playing, setPlaying] = useState(false);
  const [started, setStarted] = useState(false);
  const [muted, setMuted] = useState(false);
  const [time, setTime] = useState(0);
  const [length, setLength] = useState(0);
  if (!url) return null;
  return (
    <>
      {/* "#t=0.1" has the browser show a frame, not black, before it plays. */}
      <video
        ref={video}
        src={`${url}#t=0.1`}
        playsInline
        preload="metadata"
        muted={muted}
        onError={onBroken}
        onPlay={() => {
          setPlaying(true);
          setStarted(true);
        }}
        onPause={() => setPlaying(false)}
        onTimeUpdate={(e) => setTime(e.currentTarget.currentTime)}
        onLoadedMetadata={(e) => setLength(e.currentTarget.duration)}
        className="absolute inset-0 size-full object-cover"
      />
      <PlayButton playing={playing} large={large} name={d.name} onToggle={() => toggle(video.current)} />
      {/* Its sound, where it is and how long it runs: on a large card always, on a smaller one once started. */}
      {(large || started) && (
        <div
          className={cn(
            "nodrag nopan absolute left-1.5 flex items-center gap-1.5 rounded bg-black/65 px-1.5 py-1 font-mono text-[10px] text-white/85 tabular-nums backdrop-blur-sm",
            large ? "right-1.5 bottom-[64px]" : "top-1.5 right-8",
          )}
          onClick={own}
          onDoubleClick={own}
        >
          <button type="button" aria-label={muted ? "Sound on" : "Sound off"} className="shrink-0 hover:text-white" onClick={() => setMuted(!muted)}>
            {muted ? <VolumeX className="size-3.5" aria-hidden="true" /> : <Volume2 className="size-3.5" aria-hidden="true" />}
          </button>
          <input
            type="range"
            aria-label={`Where in ${d.name}`}
            min={0}
            max={length || 0}
            step="any"
            value={time}
            className="h-1 min-w-0 flex-1 cursor-pointer accent-white"
            onChange={(e) => {
              const v = video.current;
              if (v) v.currentTime = Number(e.target.value);
            }}
          />
          {large && (
            <span className="shrink-0">
              {clock(time)} / {clock(length)}
            </span>
          )}
        </div>
      )}
    </>
  );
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

function Recording({ d, large }: { d: Dropped; large: boolean }) {
  const url = useFileUrl(d.file);
  const audio = useRef<HTMLAudioElement>(null);
  const [playing, setPlaying] = useState(false);
  const color = GROUP.audio.color;
  return (
    <div className="absolute inset-0 grid place-content-center" style={{ background: `radial-gradient(120% 100% at 20% 10%, ${color}30, transparent 60%), linear-gradient(160deg, #141b33, #0a0f1f)` }}>
      <div className={cn("flex items-center opacity-80", large ? "h-20 gap-[3px] px-6" : "h-10 gap-[2px] px-3")} aria-hidden="true">
        {bars(d.name, large ? 40 : 24).map((b, i) => (
          <span key={i} className={cn("rounded-full", large ? "w-1" : "w-0.5")} style={{ height: `${b * 100}%`, background: color }} />
        ))}
      </div>
      {url && <audio ref={audio} src={url} preload="none" onPause={() => setPlaying(false)} onPlay={() => setPlaying(true)} />}
      <PlayButton playing={playing} large={large} name={d.name} onToggle={() => toggle(audio.current)} />
    </div>
  );
}

/** How much of a text is read to show its start. */
const HEAD = 4096;

/** A text's first lines, or a table's first rows under its columns. */
function Excerpt({ d, large }: { d: Dropped; large: boolean }) {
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
      <div
        className={cn(
          "absolute inset-x-0 top-0 bottom-[36%] overflow-hidden font-mono leading-[1.5] text-white/70 [mask-image:linear-gradient(to_bottom,black_60%,transparent)]",
          large ? "px-3 pt-2.5 text-[10.5px]" : "px-2 pt-1.5 text-[8px]",
        )}
      >
      {table ? (
        // A picture of the file's first lines on its card, not a list of rows to sort or page.
        // ast-grep-ignore: raw-table
        <table className="w-full table-fixed border-collapse">
          <tbody>
            {lines.filter(Boolean).map((line, i) => (
              <tr key={i} className={cn("border-b border-white/[0.06]", i === 0 && "text-white/90")}>
                {cells(line).map((c, j) => (
                  <td key={j} className="truncate py-0.5 pr-2">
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
function Face({ d, large }: { d: Dropped; large: boolean }) {
  const color = GROUP[d.group].color;
  return (
    <div
      className="absolute inset-0 grid place-content-center justify-items-center gap-2 pb-[18%]"
      style={{ background: `radial-gradient(120% 100% at 25% 15%, ${color}2e, transparent 60%), linear-gradient(160deg, #121a31, #0a0f1f)` }}
    >
      <GroupIcon group={d.group} color={color} className={large ? "size-11" : "size-7"} />
      {large && <span className="text-xs text-white/60">{d.kind}</span>}
    </div>
  );
}
