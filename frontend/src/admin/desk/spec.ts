// A desk as the service keeps it (desks/spec.py), from the open one (session.ts) and back. A file's bytes are not in it:
// they come from this browser's store, or the bucket it was sent to (bytes.ts), after the desk is open.
import type { Schemas } from "../../shared/api";
import { kindByName, type Dropped } from "./read/sniff";
import { NOWHERE, place, placeOf, type Plan } from "./route/rules";
import { EMPTY, type At, type Making, type Sent, type Session, type TextCard, type Versions } from "./session";
import type { Setting } from "./shrink/targets";

export type DeskSpec = Schemas["DeskSpec"];
export type DeskInfo = Schemas["DeskInfo"];
type Node = DeskInfo["nodes"][number];
type DeskFile = Extract<Node, { kind: "file" }>;

/** ``plan``: where each card goes, when the admin has not chosen: the rules' place is kept too, so it does not change under them. */
export function toSpec(s: Session, plan: Plan, chat: DeskInfo["chat"]): DeskSpec {
  const places = new Map(plan.places.map((p) => [p.id, p]));
  const shared = (id: string, name: string) => {
    const p = placeOf(s.chosen.get(id) ?? "") ?? (s.chosen.has(id) ? undefined : places.get(plan.routes.get(id)?.place ?? ""));
    const sent = s.sent.get(id);
    const m = s.making.get(id);
    return {
      id,
      ...rounded(s.at.get(id)),
      name,
      target: p ? { workspace: p.workspace, name: p.name, kind: p.kind } : null,
      sent: sent?.state === "done" ? { ...sent.at, note: sent.note } : null,
      step: m?.step ?? null,
      sources: m?.sources ?? [],
      // A step still running has not made it: closed now, the desk opens again with the card out of date.
      stale: Boolean(m?.stale || (m && s.runs.get(id)?.state === "running")),
    };
  };
  return {
    title: s.title.trim() || "Untitled",
    chat,
    nodes: [
      ...s.files.map((d) => {
        const v = s.versions.get(d.id);
        return {
          kind: "file" as const,
          ...shared(d.id, d.name),
          dropped_as: d.file.name.slice(0, 255),
          media_type: d.file.type,
          size: d.size,
          sha256: d.sha256 ?? null,
          folder: d.folder ?? null,
          fields: d.fields ?? {},
          versions: (v?.list ?? []).map((x) => ({ name: x.name, settings: { ...x.setting } })),
          open: v?.open ?? 0,
          keep_original: s.keep.get(d.id) ?? null,
        };
      }),
      ...s.texts.map((t) =>
        t.kind === "text"
          ? { kind: "text" as const, ...shared(t.id, t.name), text: t.text, edited: Boolean(s.making.get(t.id)?.edited) }
          : { kind: "note" as const, id: t.id, ...rounded(s.at.get(t.id)), text: t.text },
      ),
    ],
  };
}

const rounded = (at: At | undefined) => ({ x: Math.round(at?.x ?? 0), y: Math.round(at?.y ?? 0) });

/** The desk opened: its files without their bytes yet (``away``). */
export function fromSpec(desk: Pick<DeskInfo, "title" | "nodes">): Session {
  const files: Dropped[] = [];
  const texts: TextCard[] = [];
  const at = new Map<string, At>();
  const making = new Map<string, Making>();
  const versions = new Map<string, Versions>();
  const chosen = new Map<string, string>();
  const sent = new Map<string, Sent>();
  const keep = new Map<string, boolean>();
  for (const n of desk.nodes) {
    at.set(n.id, { x: n.x, y: n.y });
    if (n.kind === "note") {
      texts.push({ id: n.id, kind: "note", name: "Note", text: n.text ?? "" });
      continue;
    }
    if (n.step) {
      const step = { action: n.step.action, model: n.step.model ?? "", prompt: n.step.prompt ?? "" };
      making.set(n.id, { step, sources: n.sources ?? [], stale: n.stale ?? false, ...(n.kind === "text" && n.edited && { edited: true }) });
    }
    if (n.target) chosen.set(n.id, place(n.target.kind ?? "bucket", n.target.workspace, n.target.name).id);
    if (n.sent) sent.set(n.id, { state: "done", note: n.sent.note || "Sent", at: { workspace: n.sent.workspace, name: n.sent.name, file_id: n.sent.file_id ?? null } });
    if (n.kind === "text") {
      texts.push({ id: n.id, kind: "text", name: n.name, text: n.text ?? "" });
      continue;
    }
    if (!n.target) chosen.set(n.id, NOWHERE);
    files.push(awayFile(n));
    if (typeof n.keep_original === "boolean") keep.set(n.id, n.keep_original);
    if (n.versions?.length) versions.set(n.id, { list: n.versions.map((v) => ({ name: v.name, setting: v.settings as unknown as Setting })), open: n.open ?? 0 });
  }
  return { ...EMPTY, title: desk.title, files, texts, at, making, versions, chosen, sent, keep };
}

/** A saved file before its bytes are found: what the desk says of it. */
function awayFile(n: DeskFile): Dropped {
  const name = n.dropped_as || n.name;
  return {
    id: n.id,
    file: new File([], name, { type: n.media_type }),
    name: n.name,
    size: n.size ?? 0,
    told: "extension",
    facts: [],
    ready: true,
    away: "reading",
    ...kindByName(name, n.media_type ?? ""),
    ...(n.sha256 && { sha256: n.sha256 }),
    ...(n.folder && { folder: n.folder }),
    ...(Object.keys(n.fields ?? {}).length > 0 && { fields: n.fields }),
  };
}
