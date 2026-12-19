// The settings under a version of a file (format, quality, size; the part of a recording kept; an image turned or without
// its colours), and two choices for what is sent: the original beside the version, and where a photo was taken.
import { useEffect, useState } from "react";
import { RotateCw } from "lucide-react";
import { useDesk } from "../context";
import { FIELD } from "../parts";
import { placeWords } from "../read/exif";
import type { Dropped } from "../read/sniff";
import { useEncodable } from "../shrink/encoders";
import { edits, FORMAT_HINT, FORMAT_WORD, FORMATS, PRESETS, type Setting, type Squeezable } from "../shrink/targets";

const SIDES = [0, 4096, 2560, 1600, 1024, 512];
const HEIGHTS = [0, 2160, 1080, 720, 480, 360];
const VIDEO_KBPS = [12000, 8000, 5000, 2500, 1800, 1000, 600];
const AUDIO_KBPS = [192, 160, 128, 96, 64, 32, 24, 16];

/** The settings underneath a choice, folded: changing one makes the choice Custom. */
export function MoreSettings({ d, kind, shown, onChange }: { d: Dropped; kind: Squeezable; shown: Setting; onChange(s: Setting): void }) {
  const can = useEncodable();
  const base = shown.level === "original" ? PRESETS[kind].smaller : shown;
  const tweak = (patch: Partial<Setting>) => onChange({ ...base, ...patch, level: "custom" });
  return (
    <details open={edits(shown) || undefined}>
      <summary className="cursor-pointer text-xs text-primary select-none hover:underline">More settings</summary>
      <div className="mt-2 grid grid-cols-[auto_1fr] items-center gap-x-3 gap-y-2 text-xs">
        <span className="text-muted-foreground">Format</span>
        <select className={FIELD} value={base.format} onChange={(e) => tweak({ format: e.target.value })}>
          {FORMATS[kind].map((f) => (
            <option key={f} value={f} disabled={can !== null && !can[f]}>
              {FORMAT_WORD[f]}: {FORMAT_HINT[f]}
              {can !== null && !can[f] ? " (not in this browser)" : ""}
            </option>
          ))}
        </select>
        {kind !== "image" && <Trim d={d} shown={base} onChange={tweak} />}
        {kind === "image" && (
          <>
            <span className="text-muted-foreground">Turned</span>
            <span className="flex items-center gap-3">
              <button type="button" className="flex items-center gap-1 rounded-md border px-2 py-1 hover:bg-muted" onClick={() => tweak({ turn: ((base.turn ?? 0) + 90) % 360 || undefined })}>
                <RotateCw className="size-3" aria-hidden="true" /> {base.turn ? `${base.turn}°` : "Not turned"}
              </button>
              <label className="flex items-center gap-1.5">
                <input type="checkbox" className="accent-primary" checked={Boolean(base.grey)} onChange={(e) => tweak({ grey: e.target.checked || undefined })} /> Black and white
              </label>
            </span>
            <span className="text-muted-foreground">Quality</span>
            <span className="flex items-center gap-2">
              <input
                type="range"
                min={40}
                max={95}
                step={5}
                value={Math.round((base.quality ?? 0.85) * 100)}
                onChange={(e) => tweak({ quality: Number(e.target.value) / 100 })}
                className="min-w-0 flex-1 accent-primary"
                aria-label="Quality"
              />
              <span className="w-6 text-right tabular-nums">{Math.round((base.quality ?? 0.85) * 100)}</span>
            </span>
            <span className="text-muted-foreground">Longest side</span>
            <select className={FIELD} value={base.maxSide ?? 0} onChange={(e) => tweak({ maxSide: Number(e.target.value) })}>
              {SIDES.map((n) => (
                <option key={n} value={n}>
                  {n ? `${n.toLocaleString("en-US")} pixels at most` : "Keep its size"}
                </option>
              ))}
            </select>
          </>
        )}
        {kind === "video" && (
          <>
            <span className="text-muted-foreground">Frame</span>
            <select className={FIELD} value={base.height ?? 0} onChange={(e) => tweak({ height: Number(e.target.value) })}>
              {HEIGHTS.map((n) => (
                <option key={n} value={n}>
                  {n ? `${n}p at most` : "Keep its frame"}
                </option>
              ))}
            </select>
            <span className="text-muted-foreground">Bitrate</span>
            <select className={FIELD} value={base.kbps} onChange={(e) => tweak({ kbps: Number(e.target.value) })}>
              {VIDEO_KBPS.map((n) => (
                <option key={n} value={n}>
                  {(n / 1000).toFixed(1)} Mbit/s
                </option>
              ))}
            </select>
          </>
        )}
        {kind === "audio" && (
          <>
            <span className="text-muted-foreground">Bitrate</span>
            <select className={FIELD} value={base.kbps} onChange={(e) => tweak({ kbps: Number(e.target.value) })}>
              {AUDIO_KBPS.map((n) => (
                <option key={n} value={n}>
                  {n} kbit/s
                </option>
              ))}
            </select>
            <span className="text-muted-foreground">Channels</span>
            <label className="flex items-center gap-2">
              <input type="checkbox" className="accent-primary" checked={Boolean(base.mono)} onChange={(e) => tweak({ mono: e.target.checked })} />
              One (enough for speech)
            </label>
          </>
        )}
      </div>
    </details>
  );
}

/** The part of a video or a recording kept, in seconds: typed, and kept once it is left or Enter is pressed. */
function Trim({ d, shown, onChange }: { d: Dropped; shown: Setting; onChange(patch: Partial<Setting>): void }) {
  const whole = d.media?.duration;
  const field = (name: "start" | "end", label: string, empty: string) => (
    <input
      key={`${name}${shown[name]}`}
      type="number"
      min={0}
      max={whole}
      step={0.1}
      aria-label={label}
      placeholder={empty}
      defaultValue={shown[name] ?? ""}
      className={FIELD}
      onKeyDown={(e) => e.key === "Enter" && e.currentTarget.blur()}
      onBlur={(e) => {
        const value = e.target.value === "" ? undefined : Math.max(0, Number(e.target.value));
        if (value !== shown[name]) onChange({ [name]: value });
      }}
    />
  );
  return (
    <>
      <span className="text-muted-foreground">Keep</span>
      <span className="flex items-center gap-2">
        {field("start", "From this second", "0")} to {field("end", "To this second", whole ? whole.toFixed(1) : "its end")} <span className="text-muted-foreground">seconds</span>
      </span>
    </>
  );
}

/** Whether the original goes too, beside its version, which says what it was made from. */
export function KeepOriginal({ checked, onChange }: { checked: boolean; onChange(keep: boolean): void }) {
  const { sending } = useDesk();
  return (
    <label className="flex items-start gap-2 rounded-lg bg-muted/40 p-3 text-xs ring-1 ring-border">
      <input type="checkbox" className="mt-0.5 accent-primary" checked={checked} disabled={sending} onChange={(e) => onChange(e.target.checked)} />
      <span className="grid gap-0.5">
        <span className="text-[13px] font-medium">Send the original too</span>
        <span className="text-muted-foreground">Both go to the bucket; the version names the file it was made from.</span>
      </span>
    </label>
  );
}

/** Whether photos sent as they are leave out where they were taken (read/exif.ts): one choice for all, remembered. */
export function LeaveOutWhere({ items }: { items: Dropped[] }) {
  const { defaults, setDefaults, sending } = useDesk();
  const located = items.filter((d) => d.at);
  if (!located.length) return null;
  return (
    <label className="flex items-start gap-2 rounded-lg bg-muted/40 p-3 text-xs ring-1 ring-border">
      <input type="checkbox" className="mt-0.5 accent-primary" checked={!defaults.keepLocation} disabled={sending} onChange={(e) => setDefaults({ ...defaults, keepLocation: !e.target.checked })} />
      <span className="grid gap-0.5">
        <span className="text-[13px] font-medium">Leave out where photos were taken</span>
        <span className="text-muted-foreground">
          {items.length === 1 ? `It says ${placeWords(located[0].at!)}` : `${located.length} of these say where they were taken`}. The rest of the photo goes as it is;
          one made smaller never says it.
        </span>
      </span>
    </label>
  );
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
