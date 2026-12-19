// A desk's name being typed anew, in the header or in the list of desks.
import { useRef, useState } from "react";
import { cn } from "@/lib/utils";
import { FIELD } from "./parts";

interface Props {
  title: string;
  className?: string;
  /** The name typed, when it is another one. */
  onKeep(title: string): void;
  /** The typing is over, kept or not. */
  onDone(): void;
}

/** Enter, or leaving the field, keeps the name; Escape, or nothing typed, leaves it as it was. */
export function TitleField({ title, className, onKeep, onDone }: Props) {
  const [typed, setTyped] = useState(title);
  // Once only: the field, gone, may still tell of its blur.
  const over = useRef(false);
  const end = (keep: boolean) => {
    if (over.current) return;
    over.current = true;
    const name = typed.trim();
    if (keep && name && name !== title) onKeep(name);
    onDone();
  };
  return (
    <input
      autoFocus
      aria-label="The desk's name"
      maxLength={200}
      className={cn(FIELD, className)}
      value={typed}
      onChange={(e) => setTyped(e.target.value)}
      onFocus={(e) => e.target.select()}
      onBlur={() => end(true)}
      onKeyDown={(e) => {
        if (e.key === "Enter") end(true);
        if (e.key === "Escape") end(false);
      }}
    />
  );
}
