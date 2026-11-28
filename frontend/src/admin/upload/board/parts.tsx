// The upload board's small pieces: a group's icon, and the button to pick files.
import { useRef, type ReactNode } from "react";
import { Archive, Box, Database, FileQuestion, FileText, FileType2, FolderOpen, Image, Music, Video } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type { GroupKey } from "../read/sniff";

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

export function GroupIcon({ group, className, color }: { group: GroupKey; className?: string; color?: string }) {
  const Icon = ICONS[group];
  return <Icon className={cn("size-4 shrink-0", className)} style={color ? { color } : undefined} aria-hidden="true" />;
}

/** Pick files from disk; ``onFiles`` gets them with no drop point. */
export function PickButtons({ onFiles, className, children }: { onFiles(files: File[]): void; className?: string; children?: ReactNode }) {
  const picker = useRef<HTMLInputElement>(null);
  return (
    <div className={cn("flex flex-wrap items-center gap-2", className)}>
      <input
        ref={picker}
        type="file"
        multiple
        className="hidden"
        aria-label="Files to upload"
        onChange={(e) => {
          const files = [...(e.target.files ?? [])];
          e.target.value = "";
          if (files.length) onFiles(files);
        }}
      />
      <Button type="button" size="sm" variant="secondary" className="bg-white/10 text-white hover:bg-white/20" onClick={() => picker.current?.click()}>
        <FolderOpen aria-hidden="true" /> Choose files
      </Button>
      {children}
    </div>
  );
}
