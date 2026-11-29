// How making files smaller is shown and chosen on the board: a chip on a group's head saying how much smaller its
// files are, the choices in the panel a click opens (for every file of a kind, or one file), sending the original
// too, and an image before and after.
import { useEffect, useState } from "react";
import { Loader2, Minimize2 } from "lucide-react";
import { cn } from "@/lib/utils";
import { fmtBytes, plural } from "../../../shared/format";
import type { Dropped } from "../read/sniff";
import { useEncodable } from "../shrink/encoders";
import {
  FORMAT_HINT,
  FORMAT_WORD,
  FORMATS,
  LEVEL_LABEL,
  NOUN,
  ORIGINAL,
  PRESETS,
  SAYS,
  sentSize,
  settingOf,
  settingWords,
  squeezable,
  type Level,
  type Setting,
  type Squeezable,
  type Squeezed,
} from "../shrink/targets";
import { useUpload } from "./context";

/** What files come to: before, after, and how far the ones being made smaller are. */
function tally(items: Dropped[], shrunk: ReadonlyMap<string, Squeezed>) {
  const its = items.filter((d) => squeezable(d));
  const working = its.map((d) => shrunk.get(d.id)).filter((s) => s?.state === "working");
  return {
    count: its.length,
    before: its.reduce((s, d) => s + d.size, 0),
    after: its.reduce((s, d) => s + sentSize(d, shrunk.get(d.id)), 0),
    working: working.length,
    progress: working.length ? working.reduce((s, w) => s + (w?.progress ?? 0), 0) / working.length : 0,
  };
}

/** "−74%" on a group's head when its files are made smaller, "Original" when not. */
export function SqueezeChip({ items, big }: { items: Dropped[]; big?: boolean }) {
  const { defaults, session, shrunk } = useUpload();
  const its = items.filter((d) => squeezable(d));
  if (!its.length) return null;
  const t = tally(its, shrunk);
  const levels = new Set(its.map((d) => settingOf(defaults, session.sizes, d).level));
  const level: Level | "mixed" = levels.size === 1 ? [...levels][0] : "mixed";
  const saved = t.before ? 1 - t.after / t.before : 0;
  const on = level !== "original";
  return (
    <span
      className={cn(
        "ml-auto flex shrink-0 items-center gap-1 rounded-full px-1.5 py-px whitespace-nowrap tabular-nums ring-1",
        big ? "text-base" : "text-[10.5px]",
        on && saved > 0.005 ? "bg-emerald-400/15 text-emerald-200 ring-emerald-300/40" : "text-white/55 ring-white/15",
      )}
      title={on ? `${fmtBytes(t.before)} → ${fmtBytes(t.after)}` : "Sent as they are: click to make them smaller"}
    >
      {t.working ? <Loader2 className="size-3 animate-spin" aria-hidden="true" /> : <Minimize2 className="size-3" aria-hidden="true" />}
      {t.working ? `${Math.round(t.progress * 100)}%` : !on ? "Original" : saved > 0.005 ? `−${Math.round(saved * 100)}%` : level === "mixed" ? "Mixed" : LEVEL_LABEL[level]}
    </span>
  );
}

const SELECT = "w-full rounded-lg bg-white/8 px-2 py-1 text-xs text-white ring-1 ring-white/15 outline-none focus:ring-sky-400/70";
const SIDES = [0, 4096, 2560, 1600, 1024, 512];
const HEIGHTS = [0, 2160, 1080, 720, 480, 360];
const VIDEO_KBPS = [12000, 8000, 5000, 2500, 1800, 1000, 600];
const AUDIO_KBPS = [192, 160, 128, 96, 64, 32, 24, 16];

/**
 * The size choices for a kind of file (``value`` its choice) or for one file (``inherit`` its kind's, which the file
 * follows while ``value`` is null), with what they come to and, folded, the settings underneath.
 */
export function SizeChoices({ kind, items, value, inherit, onChange }: { kind: Squeezable; items: Dropped[]; value: Setting | null; inherit?: Setting; onChange(s: Setting | null): void }) {
  const { shrunk, sending } = useUpload();
  const can = useEncodable();
  const shown = value ?? inherit ?? ORIGINAL;
  const t = tally(items, shrunk);
  const base = shown.level === "original" ? PRESETS[kind].smaller : shown;
  const tweak = (patch: Partial<Setting>) => onChange({ ...base, ...patch, level: "custom" });
  const noun = t.count === 1 ? `this ${NOUN[kind]}` : `these ${t.count} ${NOUN[kind]}s`;
  const mine = value !== null || !inherit;
  const option = (key: string, label: string, says: string, pressed: boolean, pick: () => void) => (
    <button
      key={key}
      type="button"
      aria-pressed={pressed}
      className={cn("grid gap-0.5 rounded-lg px-2.5 py-1.5 text-left ring-1", pressed ? "bg-emerald-400/12 ring-emerald-300/60" : "ring-white/10 hover:bg-white/6")}
      onClick={pick}
    >
      <span className="text-[13px] font-medium">{label}</span>
      <span className="text-[11px] text-white/55">{says}</span>
    </button>
  );
  // Not to be changed while files go up: what is sent is what the card says.
  return (
    <fieldset disabled={sending} className="grid gap-1.5 rounded-xl bg-white/5 p-3 ring-1 ring-white/8 disabled:opacity-60">
      <h4 className="text-[11px] font-medium tracking-wide text-white/50 uppercase">Size before sending</h4>
      {inherit && option("same", `Same as the other ${NOUN[kind]}s`, `${LEVEL_LABEL[inherit.level]}: ${settingWords(kind, inherit)}`, value === null, () => onChange(null))}
      {(["original", "smaller", "smallest"] as const).map((level) =>
        option(level, LEVEL_LABEL[level], SAYS[kind][level], mine && shown.level === level, () => onChange(level === "original" ? ORIGINAL : PRESETS[kind][level])),
      )}
      {shown.level === "custom" && mine && option("custom", "Custom", settingWords(kind, shown), true, () => {})}
      <p className="pt-1 text-xs text-white/70 tabular-nums">
        {t.working ? (
          <span className="flex items-center gap-1.5">
            <Loader2 className="size-3 animate-spin" aria-hidden="true" /> Making {noun} smaller… {Math.round(t.progress * 100)}%
          </span>
        ) : t.after < t.before ? (
          <>
            {fmtBytes(t.before)} → <span className="text-emerald-300">{fmtBytes(t.after)}</span>, {Math.round((1 - t.after / t.before) * 100)}% smaller
          </>
        ) : (
          <>
            {plural(t.count, NOUN[kind])}, {fmtBytes(t.before)}, sent as {t.count === 1 ? "it is" : "they are"}
          </>
        )}
      </p>
      {kind === "image" && shown.level !== "original" && <p className="text-[11px] text-white/45">Where and when a photo was taken, and the camera's other notes, are left out.</p>}
      <details>
        <summary className="cursor-pointer text-xs text-sky-300 select-none hover:underline">More settings</summary>
        <div className="mt-2 grid grid-cols-[auto_1fr] items-center gap-x-3 gap-y-2 text-xs">
          <span className="text-white/50">Format</span>
          <select className={SELECT} value={base.format} onChange={(e) => tweak({ format: e.target.value })}>
            {FORMATS[kind].map((f) => (
              <option key={f} value={f} className="bg-slate-900" disabled={can !== null && !can[f]}>
                {FORMAT_WORD[f]}: {FORMAT_HINT[f]}
                {can !== null && !can[f] ? " (not in this browser)" : ""}
              </option>
            ))}
          </select>
          {kind === "image" && (
            <>
              <span className="text-white/50">Quality</span>
              <span className="flex items-center gap-2">
                <input
                  type="range"
                  min={40}
                  max={95}
                  step={5}
                  value={Math.round((base.quality ?? 0.85) * 100)}
                  onChange={(e) => tweak({ quality: Number(e.target.value) / 100 })}
                  className="min-w-0 flex-1 accent-emerald-400"
                  aria-label="Quality"
                />
                <span className="w-6 text-right tabular-nums">{Math.round((base.quality ?? 0.85) * 100)}</span>
              </span>
              <span className="text-white/50">Longest side</span>
              <select className={SELECT} value={base.maxSide ?? 0} onChange={(e) => tweak({ maxSide: Number(e.target.value) })}>
                {SIDES.map((n) => (
                  <option key={n} value={n} className="bg-slate-900">
                    {n ? `${n.toLocaleString("en-US")} pixels at most` : "Keep its size"}
                  </option>
                ))}
              </select>
            </>
          )}
          {kind === "video" && (
            <>
              <span className="text-white/50">Frame</span>
              <select className={SELECT} value={base.height ?? 0} onChange={(e) => tweak({ height: Number(e.target.value) })}>
                {HEIGHTS.map((n) => (
                  <option key={n} value={n} className="bg-slate-900">
                    {n ? `${n}p at most` : "Keep its frame"}
                  </option>
                ))}
              </select>
              <span className="text-white/50">Bitrate</span>
              <select className={SELECT} value={base.kbps} onChange={(e) => tweak({ kbps: Number(e.target.value) })}>
                {VIDEO_KBPS.map((n) => (
                  <option key={n} value={n} className="bg-slate-900">
                    {(n / 1000).toFixed(1)} Mbit/s
                  </option>
                ))}
              </select>
            </>
          )}
          {kind === "audio" && (
            <>
              <span className="text-white/50">Bitrate</span>
              <select className={SELECT} value={base.kbps} onChange={(e) => tweak({ kbps: Number(e.target.value) })}>
                {AUDIO_KBPS.map((n) => (
                  <option key={n} value={n} className="bg-slate-900">
                    {n} kbit/s
                  </option>
                ))}
              </select>
              <span className="text-white/50">Channels</span>
              <label className="flex items-center gap-2">
                <input type="checkbox" className="accent-emerald-400" checked={Boolean(base.mono)} onChange={(e) => tweak({ mono: e.target.checked })} />
                One (enough for speech)
              </label>
            </>
          )}
        </div>
      </details>
    </fieldset>
  );
}

/** Whether the original goes too, beside the smaller file, which then says what it was made from. */
export function KeepOriginal({ checked, onChange }: { checked: boolean; onChange(keep: boolean): void }) {
  const { sending } = useUpload();
  return (
    <label className="flex items-start gap-2 rounded-xl bg-white/5 p-3 text-xs ring-1 ring-white/8">
      <input type="checkbox" className="mt-0.5 accent-emerald-400" checked={checked} disabled={sending} onChange={(e) => onChange(e.target.checked)} />
      <span className="grid gap-0.5">
        <span className="text-[13px] font-medium">Send the original too</span>
        <span className="text-white/55">Both go to the bucket; the smaller one names the file it was made from.</span>
      </span>
    </label>
  );
}

/** An object URL of the file itself while the part showing it is there (a card shows only a small picture). */
export function useFileUrl(file: Blob): string | undefined {
  const [url, setUrl] = useState<string>();
  useEffect(() => {
    const made = URL.createObjectURL(file);
    setUrl(made);
    return () => URL.revokeObjectURL(made);
  }, [file]);
  return url;
}

/** An image before and after: drag across it to compare, and look closer to see what was lost. */
export function Compare({ d, r }: { d: Dropped; r: Squeezed }) {
  const before = useFileUrl(d.file);
  const [split, setSplit] = useState(50);
  const [close, setClose] = useState(false);
  const aspect = d.media?.width && d.media?.height ? d.media.width / d.media.height : 4 / 3;
  const zoom = close ? { transform: "scale(4)" } : undefined;
  return (
    <div className="grid gap-1">
      <div className="relative w-full overflow-hidden rounded-lg bg-black/40 ring-1 ring-white/10" style={{ aspectRatio: aspect }}>
        <img src={before} alt="" draggable={false} className="absolute inset-0 size-full object-contain" style={zoom} />
        <div className="absolute inset-0 overflow-hidden" style={{ clipPath: `inset(0 0 0 ${split}%)` }}>
          <img src={r.preview} alt="" draggable={false} className="absolute inset-0 size-full object-contain" style={zoom} />
        </div>
        <span className="pointer-events-none absolute inset-y-0 w-0.5 -translate-x-1/2 bg-white/90 shadow-[0_0_8px_rgba(0,0,0,0.6)]" style={{ left: `${split}%` }} />
        <span className="pointer-events-none absolute bottom-1.5 left-1.5 rounded bg-black/65 px-1.5 py-0.5 text-[10px] tabular-nums">Before · {fmtBytes(d.size)}</span>
        <span className="pointer-events-none absolute right-1.5 bottom-1.5 rounded bg-emerald-400/90 px-1.5 py-0.5 text-[10px] font-medium text-slate-950 tabular-nums">
          After · {fmtBytes(r.blob?.size ?? 0)}
        </span>
        <input
          type="range"
          min={0}
          max={100}
          value={split}
          onChange={(e) => setSplit(Number(e.target.value))}
          aria-label="Before and after"
          className="absolute inset-0 size-full cursor-ew-resize opacity-0"
        />
      </div>
      <div className="flex items-center justify-between gap-2 text-[11px]">
        <button type="button" className="shrink-0 text-sky-300 hover:underline" onClick={() => setClose(!close)}>
          {close ? "See all of it" : "Look closer (4×)"}
        </button>
        <span className="truncate text-white/45">{r.note}</span>
      </div>
    </div>
  );
}
