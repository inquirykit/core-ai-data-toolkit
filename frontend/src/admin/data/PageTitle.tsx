// The title of a workspace's page in the Data section: the workspace, a link back to it, then the page.
import type { ReactNode } from "react";
import { CardTitle } from "@/components/ui/card";
import { dataHash } from "./data";

export function PageTitle({ workspace, children }: { workspace: string; children: ReactNode }) {
  return (
    <CardTitle className="flex min-w-0 items-center gap-1.5 text-lg">
      <a className="min-w-0 truncate font-mono text-muted-foreground hover:text-foreground" href={dataHash({ workspace })} title={workspace}>
        {workspace}
      </a>
      <span className="text-muted-foreground">/</span>
      {children}
    </CardTitle>
  );
}
