// A file itself on its card, as far as the browser can show it, in the version that is open: a picture; a video with its
// play button and, under it, its sound, place and time; a recording's bars and play button; the first lines of a text or
// the first rows of a table; an icon for the rest, and for what the browser cannot open (a HEIC photo in Chrome, say).
// The controls neither drag the card nor pick it.
import { useEffect, useRef, useState } from "react";
import { Pause, Play, Volume2, VolumeX } from "lucide-react";
import { cn } from "@/lib/utils";
import { GROUP, type Dropped } from "../read/sniff";
import { GroupIcon } from "../parts";

/** ``blob``: the open version's bytes. ``light``: many cards are shown, so a picture is its small one. */
export function Media({ d, blob, light }: { d: Dropped; blob: Blob; light: boolean }) {
  const [broken, setBroken] = useState(false);
  useEffect(() => setBroken(false), [blob]);
  if (broken) return <Face d={d} />;
  if (d.group === "image") return <Picture d={d} blob={blob} light={light} onBroken={() => setBroken(true)} />;
  if (d.group === "video") return <Video d={d} blob={blob} onBroken={() => setBroken(true)} />;
  if (d.group === "audio") return <Recording d={d} blob={blob} />;
  if (d.group === "text" || d.group === "data") return <Excerpt d={d} />;
  return <Face d={d} />;
}

function Picture({ d, blob, light, onBroken }: { d: Dropped; blob: Blob; light: boolean; onBroken(): void }) {
  const small = light && d.preview;
  const url = useFileUrl(small ? null : blob);
  const src = small || url;
  // A picture higher than it is wide is shown whole; a wide one fills its card.
  const tall = (d.media?.height ?? 0) > (d.media?.width ?? 0);
  return src ? <img src={src} alt="" draggable={false} onError={onBroken} className={cn("absolute inset-0 size-full", d.kind === "SVG drawing" ? "object-contain p-6" : tall ? "object-contain" : "object-cover")} /> : null;
}

/** A click on a control is the control's: it neither picks the card nor starts a drag (``nodrag``). */
const own = (e: React.SyntheticEvent) => e.stopPropagation();

const clock = (s: number) => (Number.isFinite(s) ? `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}` : "–:––");

/** Play or pause, in the middle of the card: shown while paused, and on hover while playing. */
function PlayButton({ playing, name, onToggle }: { playing: boolean; name: string; onToggle(): void }) {
  return (
    <button
      type="button"
      aria-label={playing ? `Pause ${name}` : `Play ${name}`}
      className={cn(
        "nodrag nopan absolute top-1/2 left-1/2 grid size-11 -translate-x-1/2 -translate-y-1/2 place-content-center rounded-full bg-white/90 text-slate-950 shadow-xl transition hover:scale-105 hover:bg-white",
        playing && "opacity-0 group-hover:opacity-100 focus-visible:opacity-100",
      )}
      onClick={(e) => {
        own(e);
        onToggle();
      }}
    >
      {playing ? <Pause className="size-5" aria-hidden="true" /> : <Play className="ml-0.5 size-5" aria-hidden="true" />}
    </button>
  );
}

/** Plays a media element or pauses it. */
const toggle = (m: HTMLMediaElement | null) => {
  if (!m) return;
  if (m.paused) void m.play().catch(() => undefined);
  else m.pause();
};

function Video({ d, blob, onBroken }: { d: Dropped; blob: Blob; onBroken(): void }) {
  const url = useFileUrl(blob);
  const video = useRef<HTMLVideoElement>(null);
  const [playing, setPlaying] = useState(false);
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
        onPlay={() => setPlaying(true)}
        onPause={() => setPlaying(false)}
        onTimeUpdate={(e) => setTime(e.currentTarget.currentTime)}
        onLoadedMetadata={(e) => setLength(e.currentTarget.duration)}
        className="absolute inset-0 size-full object-cover"
      />
      <PlayButton playing={playing} name={d.name} onToggle={() => toggle(video.current)} />
      <div className="nodrag nopan absolute inset-x-1.5 bottom-1.5 flex items-center gap-1.5 rounded bg-black/65 px-1.5 py-1 font-mono text-[10px] text-white tabular-nums backdrop-blur-sm" onClick={own} onDoubleClick={own}>
          <button type="button" aria-label={muted ? "Sound on" : "Sound off"} className="shrink-0 hover:opacity-80" onClick={() => setMuted(!muted)}>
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
          <span className="shrink-0">
            {clock(time)} / {clock(length)}
          </span>
        </div>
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

function Recording({ d, blob }: { d: Dropped; blob: Blob }) {
  const url = useFileUrl(blob);
  const audio = useRef<HTMLAudioElement>(null);
  const [playing, setPlaying] = useState(false);
  const color = GROUP.audio.color;
  return (
    <div className="absolute inset-0 grid place-content-center bg-muted/50">
      <div className="flex h-20 items-center gap-[3px] px-6 opacity-70" aria-hidden="true">
        {bars(d.name, 40).map((b, i) => (
          <span key={i} className="w-1 rounded-full" style={{ height: `${b * 100}%`, background: color }} />
        ))}
      </div>
      {url && <audio ref={audio} src={url} preload="none" onPause={() => setPlaying(false)} onPlay={() => setPlaying(true)} />}
      <PlayButton playing={playing} name={d.name} onToggle={() => toggle(audio.current)} />
    </div>
  );
}

/** How much of a text is read to show its start. */
const HEAD = 4096;

/** A text's first lines, or a table's first rows under its columns. */
function Excerpt({ d }: { d: Dropped }) {
  const text = useFileText(d.file, HEAD);
  const table = d.kind === "CSV table" || d.kind === "TSV table";
  const lines = (text ?? "").split(/\r?\n/).slice(0, 40);
  if (d.size > HEAD) lines.pop();
  const cells = (line: string) => line.split(d.kind === "TSV table" ? "\t" : /[,;|]/).slice(0, 8);
  return (
    <div className="absolute inset-0 overflow-hidden bg-muted/30 px-3 pt-2.5 font-mono text-[10.5px] leading-[1.5] text-muted-foreground [mask-image:linear-gradient(to_bottom,black_70%,transparent)]">
      {table ? (
        // A picture of the file's first lines on its card, not a list of rows to sort or page.
        // ast-grep-ignore: raw-table
        <table className="w-full table-fixed border-collapse">
          <tbody>
            {lines.filter(Boolean).map((line, i) => (
              <tr key={i} className={cn("border-b", i === 0 && "text-foreground")}>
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
  );
}

/** A file the browser cannot show: its kind's icon, in its colour. */
export function Face({ d }: { d: Dropped }) {
  return (
    <div className="absolute inset-0 grid place-content-center justify-items-center gap-2 bg-muted/50">
      <GroupIcon group={d.group} color={GROUP[d.group].color} className="size-10" />
      <span className="text-xs text-muted-foreground">{d.kind}</span>
    </div>
  );
}

/** A file's first ``most`` bytes as text: none while it is read, or for none. */
export function useFileText(file: Blob | null | undefined, most: number): string | undefined {
  const [text, setText] = useState<string>();
  useEffect(() => {
    let live = true;
    setText(undefined);
    void file
      ?.slice(0, most)
      .text()
      .then((t) => live && setText(t), () => live && setText(""));
    return () => {
      live = false;
    };
  }, [file, most]);
  return text;
}

/** An object URL of a file's bytes while the part showing them is there; none for none. */
export function useFileUrl(blob: Blob | null | undefined): string | undefined {
  const [url, setUrl] = useState<string>();
  useEffect(() => {
    if (!blob) return setUrl(undefined);
    const made = URL.createObjectURL(blob);
    setUrl(made);
    return () => URL.revokeObjectURL(made);
  }, [blob]);
  return url;
}
