// A file's Size tab in the panel: what each choice makes of it, measured on samples made of it (shrink/samples.ts),
// and the original beside one of them to see what changes. Each choice is a card with what it comes to (its size in
// pixels, its format, its bytes, how much smaller); the picture above compares the original with the choice under
// the pointer, else the one chosen: an image wiped across, or a video's first seconds, both playing together; full
// screen, the picture takes the whole window with the choices under it. The choice is this file's own; a button makes
// it every file's of its kind.
import { useEffect, useRef, useState, type PointerEvent, type ReactNode } from "react";
import { Check, Loader2, Maximize2, Pause, Play, Search, X } from "lucide-react";
import { Dialog, DialogClose, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { cn } from "@/lib/utils";
import { fmtBytes, fmtInt, plural } from "../../../shared/format";
import type { Dropped } from "../read/sniff";
import { CLIP_SECONDS, sampleKey, useSamples, type Sample } from "../shrink/samples";
import { FORMAT_WORD, LEVEL_LABEL, NOUN, ORIGINAL, PRESETS, SAYS, settingOf, type Setting, type Squeezable } from "../shrink/targets";
import { useUpload } from "./context";
import { KeepOriginal, MoreSettings } from "./sizes";

/** An object URL for a blob while it is shown; none for none. */
function useUrl(blob: Blob | undefined): string | undefined {
  const [url, setUrl] = useState<string>();
  useEffect(() => {
    if (!blob) return setUrl(undefined);
    const made = URL.createObjectURL(blob);
    setUrl(made);
    return () => URL.revokeObjectURL(made);
  }, [blob]);
  return url;
}

const fact = (d: Dropped, label: string) => d.facts.find(([l]) => l === label)?.[1];

export function SizeTab({ d, kind }: { d: Dropped; kind: Squeezable }) {
  const { defaults, setDefaults, session, dispatch, shrunk, keep, sending } = useUpload();
  const own = session.sizes.get(d.id) ?? null;
  const shown = own ?? defaults[kind] ?? ORIGINAL;
  const levels: Setting[] = [ORIGINAL, PRESETS[kind].smaller, PRESETS[kind].smallest, ...(shown.level === "custom" ? [shown] : [])];
  const samples = useSamples(d, kind, levels);
  const [hovered, setHovered] = useState<Setting | null>(null);
  // The original is compared with the choice under the pointer, else the chosen one, else the first that changes it.
  const changes = (s: Setting) => !["same", "failed"].includes(samples.get(sampleKey(s))?.state ?? "");
  const against = hovered ?? (shown.level !== "original" ? shown : ([PRESETS[kind].smaller, PRESETS[kind].smallest].find(changes) ?? PRESETS[kind].smaller));
  // A choice here is this file's alone, so the others of its kind are not made again; one button makes it theirs too.
  const choose = (s: Setting) => dispatch({ type: "size", id: d.id, setting: s });
  const ofKind = session.files.filter((f) => f.group === d.group);
  const alike = ofKind.every((f) => sampleKey(settingOf(defaults, session.sizes, f)) === sampleKey(shown));
  const forEvery = () => {
    setDefaults({ ...defaults, [kind]: shown });
    for (const f of ofKind) if (session.sizes.has(f.id)) dispatch({ type: "size", id: f.id, setting: null });
  };
  const sq = shrunk.get(d.id);
  const [big, setBig] = useState(false);
  const compared = { d, kind, against, sample: samples.get(sampleKey(against)) };
  // The choices, under the picture in the panel and full screen alike.
  const cards = (
    <div className="grid grid-cols-3 gap-1.5" onMouseLeave={() => setHovered(null)}>
      {levels.map((s) => (
        <LevelCard
          key={sampleKey(s)}
          d={d}
          kind={kind}
          s={s}
          sample={samples.get(sampleKey(s))}
          chosen={sampleKey(s) === sampleKey(shown)}
          onHover={() => setHovered(s.level === "original" ? null : s)}
          onChoose={() => choose(s)}
        />
      ))}
    </div>
  );
  const says = (
    <p className="text-xs text-white/60">
      <span className="text-white/85">{LEVEL_LABEL[against.level]}:</span> {SAYS[kind][against.level]}
      {kind === "image" && against.level !== "original" && ". Where and when it was taken, and the camera's other notes, are left out"}
    </p>
  );
  return (
    <fieldset disabled={sending} className="grid gap-2.5 disabled:opacity-60">
      <Comparison {...compared} onBig={kind === "audio" ? undefined : () => setBig(true)} />
      {cards}
      {says}
      {big && (
        <FullScreen name={d.name} onClose={() => setBig(false)}>
          <Comparison {...compared} big />
          <fieldset disabled={sending} className="mx-auto grid w-full max-w-3xl shrink-0 gap-2 disabled:opacity-60">
            {cards}
            {says}
          </fieldset>
        </FullScreen>
      )}
      {ofKind.length > 1 && (
        <p className="flex items-center gap-2 text-xs text-white/50">
          {alike ? `Every ${NOUN[kind]} here is sent this way.` : `For this ${NOUN[kind]} only.`}
          {!alike && (
            <button type="button" className="text-sky-300 hover:underline" onClick={forEvery}>
              Use it for all {plural(ofKind.length, NOUN[kind])}
            </button>
          )}
        </p>
      )}
      {sq?.state === "working" && (
        <p className="flex items-center gap-1.5 text-xs text-emerald-200">
          <Loader2 className="size-3 animate-spin" aria-hidden="true" /> Making the file to send… {Math.round((sq.progress ?? 0) * 100)}%
        </p>
      )}
      {(sq?.state === "same" || sq?.state === "failed") && <p className="text-xs text-white/55">{sq.note}</p>}
      <MoreSettings kind={kind} shown={shown} onChange={choose} />
      {shown.level !== "original" && <KeepOriginal checked={keep(d)} onChange={(k) => dispatch({ type: "keep", id: d.id, keep: k })} />}
    </fieldset>
  );
}

/** What a choice makes of the file, in numbers: its size in pixels (or its rate), its format and bytes, how much smaller. */
function LevelCard({ d, kind, s, sample, chosen, onHover, onChoose }: { d: Dropped; kind: Squeezable; s: Setting; sample?: Sample; chosen: boolean; onHover(): void; onChoose(): void }) {
  // A choice that leaves it as it is shows the file as it is.
  const asIs = s.level === "original" || sample?.state === "same";
  const original = s.level === "original";
  const [w, h] = asIs ? [d.media?.width, d.media?.height] : [sample?.width, sample?.height];
  const shape = kind === "audio" ? (asIs ? (fact(d, "Bitrate") ?? "") : `${s.kbps} kbit/s${s.mono ? " · mono" : ""}`) : w && h ? `${fmtInt(w)} × ${fmtInt(h)}` : "";
  const format = asIs ? d.kind.replace(/ (image|video|audio|recording)$/i, "") : (FORMAT_WORD[s.format ?? ""] ?? "");
  const bytes = original ? d.size : sample?.bytes;
  const saved = bytes ? 1 - bytes / d.size : 0;
  return (
    <button
      type="button"
      aria-pressed={chosen}
      title={SAYS[kind][s.level]}
      className={cn(
        "grid gap-0.5 rounded-md p-2 text-left ring-1 transition-colors",
        s.level === "custom" && "col-span-3",
        chosen ? "bg-emerald-400/12 ring-emerald-300/70" : "bg-white/[0.03] ring-white/10 hover:bg-white/[0.08]",
      )}
      onMouseEnter={onHover}
      onFocus={onHover}
      onClick={onChoose}
    >
      <span className="flex items-center justify-between gap-1 text-[12.5px] font-medium">
        {LEVEL_LABEL[s.level]}
        {chosen && <Check className="size-3.5 text-emerald-300" aria-hidden="true" />}
      </span>
      <span className="truncate font-mono text-[10.5px] text-white/55 tabular-nums">{shape || " "}</span>
      <span className="truncate font-mono text-[10.5px] text-white/80 tabular-nums">
        {format}
        {format && " · "}
        {bytes ? `${sample?.reckoned ? "≈ " : ""}${fmtBytes(bytes)}` : sample?.state === "same" ? fmtBytes(d.size) : "…"}
      </span>
      <span className="text-[11px] tabular-nums">
        {original ? (
          <span className="text-white/45">as it is</span>
        ) : !sample || sample.state === "working" ? (
          <span className="flex items-center gap-1 text-white/55">
            <Loader2 className="size-3 animate-spin" aria-hidden="true" />
            {Math.round((sample?.progress ?? 0) * 100)}%
          </span>
        ) : sample.state === "same" ? (
          <span className="text-white/55" title={sample.note}>
            no smaller
          </span>
        ) : sample.state === "failed" ? (
          <span className="text-red-300" title={sample.note}>
            not here
          </span>
        ) : (
          <span className="font-medium text-emerald-300">−{Math.round(saved * 100)}%</span>
        )}
      </span>
    </button>
  );
}

/** The comparison over the whole window, the choices under it; Escape or the button puts it back in the panel. */
function FullScreen({ name, onClose, children }: { name: string; onClose(): void; children: ReactNode }) {
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent
        showCloseButton={false}
        aria-describedby={undefined}
        className="inset-3 z-[80] flex w-auto max-w-none translate-x-0 translate-y-0 flex-col gap-3 border-white/12 bg-[#0a0f1f] p-4 text-white shadow-[0_20px_60px_rgba(0,0,0,0.6)] sm:max-w-none"
        overlayClassName="z-[80] bg-black/70"
      >
        <header className="flex shrink-0 items-center gap-3">
          <DialogTitle className="min-w-0 truncate text-sm font-medium">{name}</DialogTitle>
          <DialogClose className="ml-auto flex shrink-0 items-center gap-1 rounded-md px-2 py-1 text-xs text-white/70 hover:bg-white/10 hover:text-white">
            <X className="size-3.5" aria-hidden="true" /> Back to the panel
          </DialogClose>
        </header>
        {children}
      </DialogContent>
    </Dialog>
  );
}

/**
 * The original and what a choice makes of it, one over the other, the slider wiping between them; closer, both are
 * magnified where the pointer is. A video's sample is its first seconds: both play together, again and again. In the
 * panel it is as wide as the panel; ``big``, it fills what the full screen leaves it.
 */
function Comparison({ d, kind, against, sample, big, onBig }: { d: Dropped; kind: Squeezable; against: Setting; sample?: Sample; big?: boolean; onBig?(): void }) {
  const before = useUrl(d.file);
  const after = useUrl(sample?.state === "done" ? sample.blob : undefined);
  const [split, setSplit] = useState(50);
  const [close, setClose] = useState(false);
  const [origin, setOrigin] = useState("50% 50%");
  const [playing, setPlaying] = useState(false);
  const a = useRef<HTMLVideoElement>(null);
  const b = useRef<HTMLVideoElement>(null);
  const aspect = d.media?.width && d.media?.height ? d.media.width / d.media.height : 16 / 9;

  // The two videos keep together, over the sample's seconds.
  useEffect(() => {
    const [x, y] = [a.current, b.current];
    if (!x || !y) return;
    const keep = () => {
      if (x.currentTime >= Math.min(CLIP_SECONDS, y.duration || CLIP_SECONDS)) {
        x.currentTime = 0;
        y.currentTime = 0;
      } else if (Math.abs(x.currentTime - y.currentTime) > 0.15) y.currentTime = x.currentTime;
    };
    x.addEventListener("timeupdate", keep);
    return () => x.removeEventListener("timeupdate", keep);
  }, [after]);
  useEffect(() => setPlaying(false), [after]);
  const play = () => {
    const [x, y] = [a.current, b.current];
    if (!x) return;
    if (x.paused) {
      void x.play().catch(() => undefined);
      void y?.play().catch(() => undefined);
      setPlaying(true);
    } else {
      x.pause();
      y?.pause();
      setPlaying(false);
    }
  };

  if (kind === "audio") {
    return (
      <div className="grid gap-1.5 rounded-md bg-white/[0.03] p-2.5 ring-1 ring-white/10 text-xs">
        <span className="text-white/55">Original</span>
        {before && <audio src={before} controls preload="metadata" className="h-8 w-full" />}
        <span className="text-white/55">
          {LEVEL_LABEL[against.level]} <span className="text-white/35">· its first {CLIP_SECONDS} seconds</span>
        </span>
        {after ? <audio src={after} controls className="h-8 w-full" /> : <Waiting sample={sample} level={against} />}
      </div>
    );
  }
  const look = close ? { transform: "scale(3)", transformOrigin: origin } : undefined;
  const media = (src: string | undefined, ref: React.RefObject<HTMLVideoElement | null>) =>
    kind === "image" ? (
      <img src={src} alt="" draggable={false} className="absolute inset-0 size-full object-contain" style={look} />
    ) : (
      <video ref={ref} src={src} muted playsInline preload="auto" className="absolute inset-0 size-full object-contain" style={look} />
    );
  return (
    <div className={big ? "flex min-h-0 flex-1 flex-col gap-1.5" : "grid gap-1"}>
      <div
        className={cn("relative w-full overflow-hidden rounded-md bg-black ring-1 ring-white/10", big && "min-h-0 flex-1")}
        style={big ? undefined : { aspectRatio: aspect, maxHeight: "55vh" }}
        onPointerMove={(e: PointerEvent<HTMLDivElement>) => {
          if (!close) return;
          const r = e.currentTarget.getBoundingClientRect();
          setOrigin(`${((e.clientX - r.left) / r.width) * 100}% ${((e.clientY - r.top) / r.height) * 100}%`);
        }}
      >
        {media(before, a)}
        {after && (
          <div className="absolute inset-0 overflow-hidden" style={{ clipPath: `inset(0 0 0 ${split}%)` }}>
            {media(after, b)}
          </div>
        )}
        {after ? (
          <>
            <span className="pointer-events-none absolute inset-y-0 w-0.5 -translate-x-1/2 bg-white/90 shadow-[0_0_8px_rgba(0,0,0,0.6)]" style={{ left: `${split}%` }} />
            <span className="pointer-events-none absolute top-1.5 left-1.5 rounded bg-black/70 px-1.5 py-0.5 text-[10px] tabular-nums">Original · {fmtBytes(d.size)}</span>
            <span className="pointer-events-none absolute top-1.5 right-1.5 rounded bg-emerald-400/90 px-1.5 py-0.5 text-[10px] font-medium text-slate-950 tabular-nums">
              {LEVEL_LABEL[against.level]} · {sample?.reckoned ? "≈ " : ""}
              {fmtBytes(sample?.bytes ?? 0)}
            </span>
            <input
              type="range"
              min={0}
              max={100}
              value={split}
              onChange={(e) => setSplit(Number(e.target.value))}
              aria-label="Original and the smaller one"
              className="absolute inset-0 size-full cursor-ew-resize opacity-0"
            />
          </>
        ) : (
          <div className="absolute inset-0 grid place-content-center bg-black/45 p-4 text-center">
            <Waiting sample={sample} level={against} />
          </div>
        )}
      </div>
      <div className="flex items-center gap-3 text-[11px]">
        {kind === "video" && after && (
          <button type="button" className="flex shrink-0 items-center gap-1 whitespace-nowrap text-sky-300 hover:underline" onClick={play}>
            {playing ? <Pause className="size-3" aria-hidden="true" /> : <Play className="size-3" aria-hidden="true" />}
            {playing ? "Pause" : "Play both"}
          </button>
        )}
        {after && (
          <button type="button" className="flex shrink-0 items-center gap-1 whitespace-nowrap text-sky-300 hover:underline" onClick={() => setClose(!close)}>
            <Search className="size-3" aria-hidden="true" />
            {close ? "See all of it" : "Look closer (3×)"}
          </button>
        )}
        {onBig && (
          <button type="button" className="flex shrink-0 items-center gap-1 whitespace-nowrap text-sky-300 hover:underline" onClick={onBig}>
            <Maximize2 className="size-3" aria-hidden="true" /> Full screen
          </button>
        )}
        <span className="ml-auto truncate text-white/45">
          {kind === "video" && after ? `Its first ${CLIP_SECONDS} seconds · ` : ""}drag across to compare
        </span>
      </div>
    </div>
  );
}

/** A sample not there yet, or not to be made: in words. */
function Waiting({ sample, level }: { sample?: Sample; level: Setting }) {
  if (sample?.state === "same") return <span className="text-xs text-white/70">{LEVEL_LABEL[level.level]} leaves it as it is: it is that small already.</span>;
  if (sample?.state === "failed") return <span className="text-xs text-red-200">{sample.note}</span>;
  return (
    <span className="flex items-center justify-center gap-1.5 text-xs text-white/75">
      <Loader2 className="size-3.5 animate-spin" aria-hidden="true" /> Making a sample of {LEVEL_LABEL[level.level]}… {Math.round((sample?.progress ?? 0) * 100)}%
    </span>
  );
}
