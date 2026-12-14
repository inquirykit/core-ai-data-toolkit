// The Custom nodes tab of Workflows: the custom nodes, a page at a time, on the left; on the right the chosen one's
// form (made from the CustomNode schema: its code in the code editor, its params' JSON Schema), or a new one's.

import type { ReactNode } from "react";
import { Puzzle, Trash2 } from "lucide-react";
import { ApiError, useApi } from "../../shared/api";
import { useHash } from "../../shared/browser";
import { ConfirmButton, EmptyCard, Notice } from "../../shared/components";
import { errorText } from "../../shared/query";
import type { UiSchema } from "../../shared/schema-form";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { DetailSkeleton, ListCard, MasterDetail, NavRow, NewLink, NoRows, Pager, useCursorPages } from "../layout";
import { SpecFooter, useSpecEditor } from "../spec-editor";
import { CUSTOM_NODE, CUSTOM_NODES, customNodeFromHash, customNodeHash, NEW_CUSTOM_NODE, PALETTE, type CustomNode, type CustomNodeInfo } from "./workflows";

/** The custom nodes a page of the list shows. */
const PAGE = 100;

export function CustomNodesSection() {
  const client = useApi();
  const loc = useHash(customNodeFromHash);
  const pages = useCursorPages(null);
  const list = client.useQuery("get", "/workflows/custom-nodes", { params: { query: { limit: PAGE, cursor: pages.cursor } } });
  const name = loc.view === "edit" ? loc.name : "";
  const one = client.useQuery("get", "/workflows/custom-nodes/{name}", { params: { path: { name } } }, { enabled: Boolean(name) });

  let view: ReactNode;
  if (loc.view === "new") view = <CustomNodeEditor key="new" loaded={null} />;
  else if (loc.view === "edit" && one.error instanceof ApiError && one.error.status === 404) {
    view = <EmptyCard icon={Puzzle} title={`No custom node named ${name}`} body="It may have been deleted. Pick one on the left." />;
  } else if (loc.view === "edit") {
    // A node is edited from its own load, not one asked for before (the cache keeps the last while loading).
    view = one.data?.name === name ? <CustomNodeEditor key={name} loaded={one.data} /> : one.error ? <Notice notice={{ text: errorText(one.error), kind: "error" }} /> : <DetailSkeleton />;
  } else {
    view = (
      <EmptyCard
        icon={Puzzle}
        title={list.data?.nodes.length ? "Pick a custom node" : "No custom nodes yet"}
        body="A custom node is a Script node saved by name: its code, the models it may ask, and the JSON Schema of its params. It is in the workflows' palette as a node of its own, with a form of its params. A run keeps the code it started with, so an edit changes later runs only."
      />
    );
  }
  const data = list.data;
  return (
    <MasterDetail
      list={
        <ListCard
          title="Custom nodes"
          description={data ? `${data.nodes.length}${data.next ? "+" : ""} saved` : "Loading…"}
          label="Custom nodes"
          onRefresh={list.refetch}
          action={<NewLink href={customNodeHash({ view: "new" })} />}
          loaded={Boolean(data)}
          error={errorText(list.error)}
          footer={data && (pages.hasPrevious || data.next) ? <Pager pages={pages} size={PAGE} shown={data.nodes.length} next={data.next} loading={list.isFetching} /> : undefined}
        >
          {data?.nodes.map((n) => (
            <NavRow key={n.name} href={customNodeHash({ view: "edit", name: n.name })} active={n.name === name} tall>
              <span className="truncate font-mono text-[13px]">{n.name}</span>
              <span className="truncate text-xs text-muted-foreground">{n.label || n.description || `${n.mode} · ${n.env}`}</span>
            </NavRow>
          ))}
          {data && !data.nodes.length && <NoRows>No custom nodes yet</NoRows>}
        </ListCard>
      }
    >
      {view}
    </MasterDetail>
  );
}

function nodeUi(isNew: boolean): UiSchema {
  return {
    "ui:layout": [
      { title: "About", rows: [["name", "label"], ["description"]] },
      { title: "Code", rows: [["code"]] },
      { title: "Params", hint: "What a workflow's node of it is given, drawn as its form there; run(rows, params) gets them.", rows: [["params"]] },
      { title: "How it runs", rows: [["mode", "env", "timeout_s"], ["fields"], ["models"]] },
    ],
    name: { "ui:readonly": !isNew, "ui:placeholder": "shout", "ui:description": isNew ? "Lower case letters, digits and _: what workflows name it by" : "Fixed once saved" },
  };
}

/** One custom node's form (``loaded`` null for a new one). Saving PUTs it whole; the palette loads again. */
function CustomNodeEditor({ loaded }: { loaded: CustomNodeInfo | null }) {
  const client = useApi();
  const editor = useSpecEditor({
    schema: "CustomNode",
    loaded,
    fresh: () => NEW_CUSTOM_NODE,
    put: (value) => {
      const node = value as CustomNode;
      return client.put("/workflows/custom-nodes/{name}", { params: { path: { name: node.name } }, body: node });
    },
    list: CUSTOM_NODES,
    also: [CUSTOM_NODE, PALETTE],
    hash: (name) => customNodeHash({ view: "edit", name }),
    remove: async (name) => {
      await client.delete("/workflows/custom-nodes/{name}", { params: { path: { name } } });
      location.hash = customNodeHash({ view: "list" });
    },
  });
  return (
    <Card className="gap-4">
      <CardHeader>
        <CardTitle className="font-mono text-lg">{loaded?.name ?? "New custom node"}</CardTitle>
        <CardDescription>Saved only while scripts are on (WORKFLOW_SCRIPTS); it runs sandboxed, as a Script node does.</CardDescription>
      </CardHeader>
      <form noValidate onSubmit={editor.submit}>
        <CardContent className="grid gap-6">
          <Notice notice={editor.save.notice} />
          {editor.fields(nodeUi(editor.isNew))}
        </CardContent>
        <SpecFooter editor={editor}>
          {loaded && (
            <ConfirmButton
              size="default"
              label="Delete"
              icon={<Trash2 aria-hidden="true" />}
              title={`Delete ${loaded.name}?`}
              body="Workflows that use it keep it until they no longer do: it cannot be deleted while one does. Runs that started with it keep its code."
              busy={editor.remove.busy}
              onConfirm={editor.remove.run}
            />
          )}
        </SpecFooter>
      </form>
    </Card>
  );
}
