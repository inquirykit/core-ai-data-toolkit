// The desk's small pieces: a group's icon, the look of a field in the panel, and a section's frame.
import type { ReactNode } from "react";
import { Archive, Box, Database, FileQuestion, FileText, FileType2, Image, Music, Video } from "lucide-react";
import { cn } from "@/lib/utils";
import type { GroupKey } from "./read/sniff";

const ICONS: Record<GroupKey, typeof Image> = {
  image: Image,
  audio: Music,
  video: Video,
  document: FileText,
  data: Database,
  text: FileType2,
  archive: Archive,
  model: Box,
  other: FileQuestion,
};

/** A text field or a list in the desk's panel. */
export const FIELD =
  "w-full min-w-0 rounded-md border bg-background px-2 py-1 text-[13px] outline-none focus-visible:border-ring focus-visible:ring-[3px] focus-visible:ring-ring/50 disabled:opacity-50";

export function GroupIcon({ group, className, color }: { group: GroupKey; className?: string; color?: string }) {
  const Icon = ICONS[group];
  return <Icon className={cn("size-4 shrink-0", className)} style={color ? { color } : undefined} aria-hidden="true" />;
}

/** A section of the panel, under its name. */
export function Part({ title, icon, children }: { title: string; icon?: ReactNode; children: ReactNode }) {
  return (
    <section className="grid gap-2">
      <h4 className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
        {icon}
        {title}
      </h4>
      {children}
    </section>
  );
}
