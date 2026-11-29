// The upload board's small pieces: a group's icon, the button to pick files, and the look of a field.
import { useRef, type ReactNode } from "react";
import { Archive, Box, Database, FileQuestion, FileText, FileType2, FolderOpen, FolderTree, Image, Music, Video } from "lucide-react";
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

/** A text field or a list on the board's dark panels. */
export const FIELD = "w-full rounded-lg bg-white/8 px-2 py-1.5 text-[13px] text-white ring-1 ring-white/15 outline-none focus:ring-sky-400/70 disabled:opacity-50";

export function GroupIcon({ group, className, color }: { group: GroupKey; className?: string; color?: string }) {
  const Icon = ICONS[group];
  return <Icon className={cn("size-4 shrink-0", className)} style={color ? { color } : undefined} aria-hidden="true" />;
}

/** The browser's folder picker, which React's input does not name. */
const FOLDER = { webkitdirectory: "" } as Record<string, string>;

/** Pick files from disk, or a folder's (each its path: read/dropped.ts's folderOf, its hidden files left out); ``onFiles`` gets them with no drop point. */
export function PickButtons({ onFiles, className, children }: { onFiles(files: File[]): void; className?: string; children?: ReactNode }) {
  const picker = useRef<HTMLInputElement>(null);
  const folder = useRef<HTMLInputElement>(null);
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
      <input
        ref={folder}
        type="file"
        {...FOLDER}
        className="hidden"
        aria-label="A folder to upload"
        onChange={(e) => {
          const files = [...(e.target.files ?? [])].filter((f) => !f.webkitRelativePath.split("/").some((part) => part.startsWith(".")));
          e.target.value = "";
          if (files.length) onFiles(files);
        }}
      />
      <Button type="button" size="sm" variant="secondary" className="bg-white/10 text-white hover:bg-white/20" onClick={() => picker.current?.click()}>
        <FolderOpen aria-hidden="true" /> Choose files
      </Button>
      <Button type="button" size="sm" variant="secondary" className="bg-white/10 text-white hover:bg-white/20" title="Choose a folder" aria-label="Choose a folder" onClick={() => folder.current?.click()}>
        <FolderTree aria-hidden="true" />
      </Button>
      {children}
    </div>
  );
}
