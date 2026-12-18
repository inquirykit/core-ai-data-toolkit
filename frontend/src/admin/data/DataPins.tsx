// The tables pinned in the Data section: kept in this browser, listed first in
// the workspace switcher, and pinned or unpinned on the workspace's Overview or
// in the table's ⋯ menu.
import { useEffect, useState } from "react";
import { Pin } from "lucide-react";
import { Toggle } from "@/components/ui/toggle";
import { cn } from "@/lib/utils";
import { readLocal, writeLocal } from "../../shared/storage";
import { pinKey } from "./data";

const STORAGE = "ai-toolkit.data.pins";

export interface Pins {
  /** "workspace/table", in the order pinned */
  keys: string[];
  has(workspace: string, table: string): boolean;
  toggle(workspace: string, table: string): void;
}

export function usePins(): Pins {
  const [keys, setKeys] = useState(() => {
    const stored = readLocal<{ tables: unknown }>(STORAGE).tables;
    return Array.isArray(stored) ? stored.filter((k): k is string => typeof k === "string") : [];
  });
  useEffect(() => writeLocal(STORAGE, { tables: keys }), [keys]);
  return {
    keys,
    has: (workspace, table) => keys.includes(pinKey(workspace, table)),
    toggle: (workspace, table) => {
      const key = pinKey(workspace, table);
      setKeys((ks) => (ks.includes(key) ? ks.filter((k) => k !== key) : [...ks, key]));
    },
  };
}

/** Pins or unpins ``table`` of ``workspace``, a small icon in a row of a list, filled while it is pinned. A click goes no further, so a row that opens on a click stays put. */
export function PinToggle(props: { pins: Pins; workspace: string; table: string }) {
  const pinned = props.pins.has(props.workspace, props.table);
  return (
    <Toggle
      size="sm"
      pressed={pinned}
      // Not preventDefault: Radix's toggle then ignores the click.
      onClick={(e) => e.stopPropagation()}
      onPressedChange={() => props.pins.toggle(props.workspace, props.table)}
      aria-label={`Pin ${props.table}`}
      title={pinned ? `Pinned in the workspace switcher, in this browser. Click to unpin ${props.table}.` : `Pin ${props.table} in the workspace switcher, in this browser`}
      className="size-6 min-w-6 p-0 text-muted-foreground hover:bg-muted hover:text-foreground data-[state=on]:bg-transparent data-[state=on]:text-foreground [&_svg]:size-3.5"
    >
      <Pin className={cn(pinned && "fill-current")} aria-hidden="true" />
    </Toggle>
  );
}
