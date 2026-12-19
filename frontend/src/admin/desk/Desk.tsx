// One desk, open: its state (work/useSession.ts) and what works on it, each a part of its own (reading files, steps,
// sending, saving), given to the board, the panel and the header through the contexts (context.ts).
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { toast } from "sonner";
import { ReactFlowProvider } from "@xyflow/react";
import { useApi } from "../../shared/api";
import { plural } from "../../shared/format";
import { Board, type BoardView } from "./board/Board";
import { beside, near, spread } from "./board/layout";
import { ActsContext, DeskContext, type Acts, type Ask, type Desk as OpenDesk } from "./context";
import { Header } from "./Header";
import { onIncoming, taken } from "./incoming";
import { NewBucketDialog } from "./panel/bucket";
import { Panel } from "./panel/Panel";
import { newId, type Dropped } from "./read/sniff";
import { useKnown } from "./route/known";
import { NOWHERE, plan as makePlan } from "./route/rules";
import { stemOf } from "./send/names";
import { settingsOf, type At } from "./session";
import { useShrink } from "./shrink/queue";
import { readDefaults, writeDefaults, type Defaults } from "./shrink/targets";
import { fromSpec, senders, toSpec, type DeskInfo } from "./spec";
import { inputOf, modelFor } from "./steps/inputs";
import { missing, type StepType } from "./steps/steps";
import { useFiles } from "./work/useFiles";
import { useSaved } from "./work/useSaved";
import { useSending } from "./work/useSending";
import { useSession } from "./work/useSession";
import { useSteps } from "./work/useSteps";

export type ChatLink = DeskInfo["chat"];

interface Props {
  desk: DeskInfo;
  /** The chat about the desk, drawn in the section's own column (it needs the open desk). */
  beside(chat: ChatLink, onChat: (chat: ChatLink) => void): ReactNode;
}

const NO_CATALOG: OpenDesk["catalog"] = [];

export function Desk({ desk, beside: side }: Props) {
  const client = useApi();
  const [session, dispatch, latest] = useSession(() => fromSpec(desk));
  const [chat, setChat] = useState<ChatLink>(desk.chat);
  const [defaults, setDefaultsState] = useState<Defaults>(readDefaults);
  const setDefaults = useCallback((d: Defaults) => {
    setDefaultsState(d);
    writeDefaults(d);
  }, []);
  const newest = useRef(defaults);
  newest.current = defaults;
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [asking, setAsking] = useState<Ask | null>(null);
  const catalog = client.useQuery("get", "/models/catalog", undefined, { select: (c) => c.tasks, staleTime: 30_000 }).data ?? NO_CATALOG;
  const models = useRef(catalog);
  models.current = catalog;

  const files = useFiles(desk.id, latest, dispatch, newest);
  const settings = useMemo(() => settingsOf(session.versions), [session.versions]);
  const shrunk = useShrink(session.files, settings, files.kept);
  const made = useRef(shrunk);
  made.current = shrunk;

  // Where each card goes: the rules', or the admin's choice.
  const going = useMemo(() => senders(session), [session.files, session.texts, session.chosen]);
  const sentIds = useMemo(() => new Set([...session.sent].filter(([, s]) => s.state === "done").map(([id]) => id)), [session.sent]);
  const board = useMemo(() => ({ files: going, chosen: session.chosen, made: session.made }), [going, session.chosen, session.made]);
  const { known, loaded, error } = useKnown(board, sentIds);
  const plan = useMemo(() => makePlan(going, known, session.chosen), [going, known, session.chosen]);
  const keep = useCallback((d: Dropped) => session.keep.get(d.id) ?? Boolean(defaults.keep), [session.keep, defaults.keep]);

  const steps = useSteps(latest, made, dispatch, files.put);
  const { send, stop: stopSending } = useSending({ latest, plan, shrunk, keep, defaults, dispatch });

  // Saved as it is once the places are known: until then a file not yet sent would be saved without one.
  const spec = useMemo(() => (loaded ? toSpec(session, plan, chat) : null), [loaded, session, plan, chat]);
  const opened = useMemo(() => JSON.stringify(toSpec(fromSpec(desk), { places: [], routes: new Map() }, desk.chat)), [desk]);
  const saved = useSaved(desk.id, spec, opened);

  // The board hands this over when it is drawn.
  const view = useRef<BoardView>({ at: () => ({ x: 0, y: 0 }), reveal: () => undefined });
  const onReady = useCallback((drawn: BoardView) => {
    view.current = drawn;
  }, []);

  const select = useCallback((ids: string[]) => setSelected((was) => (was.size === ids.length && ids.every((id) => was.has(id)) ? was : new Set(ids))), []);
  const acts = useMemo<Acts>(
    () => ({
      dispatch,
      select,
      ask: setAsking,
      fetchSent: (id) => void files.fetchSent(id),
      run: steps.run,
      stop: steps.stop,
      add: async (list, how = {}) => {
        await files.add(list, (dropped) => spread(dropped, latest.current, how.at ?? view.current.at()), how);
      },
      write: (kind, at, text = "") => {
        const id = newId();
        dispatch({ type: "write", card: { id, kind, name: kind === "note" ? "Note" : "Text.txt", text }, at: near(at ?? view.current.at(), latest.current) });
        select([id]);
        return id;
      },
      remove: (ids) => {
        const before = latest.current;
        ids.forEach(steps.stop);
        dispatch({ type: "remove", ids });
        select([]);
        toast(`${plural(ids.length, "card")} taken off the desk`, { action: { label: "Put back", onClick: () => dispatch({ type: "back", ids, from: before }) } });
      },
      make: (step, ids, how = {}) => {
        const cards = (step.joins ? [ids] : ids.map((id) => [id])).map((sources, i) => makeCard(step, sources, how.prompt, how.at && { x: how.at.x, y: how.at.y + i * 240 }));
        select(cards);
        view.current.reveal(latest.current.at.get(cards[0])!);
      },
    }),
    [dispatch, select, files, steps, latest],
  );

  /** A step's card beside its sources, run when nothing is left to choose: a model is known, and there is something to ask. */
  function makeCard(step: StepType, sources: string[], asked: string | undefined, at: At | undefined): string {
    const s = latest.current;
    const id = newId();
    const inputs = sources.map((x) => inputOf(s, x)).filter((i) => i !== null);
    const prompt = asked ?? step.prompt?.start ?? "";
    const model = modelFor(step.tasks(inputs), models.current);
    const making = { step: { action: step.action, model, prompt }, sources, stale: true };
    const where = at ? near(at, s) : beside(sources, s);
    const of = [...s.files, ...s.texts].find((c) => c.id === sources[0]);
    const name = `${of ? stemOf(of.name) : "Desk"} ${step.made.toLowerCase()}`.slice(0, 240);
    if (step.gives === "image") {
      const file: Dropped = { id, file: new File([], `${name}.png`, { type: "image/png" }), name: `${name}.png`, ext: "png", size: 0, group: "image", kind: "PNG image", told: "extension", facts: [], ready: true, away: "gone" };
      dispatch({ type: "add", files: [file], at: [where], making });
      dispatch({ type: "choose", ids: [id], place: NOWHERE });
    } else dispatch({ type: "write", card: { id, kind: "text", name: `${name}.txt`, text: "" }, at: where, making });
    if (!missing(step, inputs, model, prompt)) steps.run(id);
    return id;
  }

  // Files dropped here, or on the page this desk was made from.
  useEffect(() => {
    const take = () => taken().forEach((drop) => void acts.add(drop.files, { folders: drop.folders, here: drop.here, at: drop.client && view.current.at(drop.client) }));
    take();
    return onIncoming(take);
  }, [acts]);

  const value: OpenDesk = { ...acts, id: desk.id, session, plan, known, catalog, defaults, setDefaults, shrunk, keep, selected, sending: send.busy };
  return (
    <ActsContext.Provider value={acts}>
      <DeskContext.Provider value={value}>
        {side(chat, setChat)}
        <div className="flex min-w-0 flex-1 flex-col">
          <Header saved={saved} readError={error} onSend={() => void send.run()} onStop={stopSending} />
          <div className="relative min-h-0 flex-1">
            <ReactFlowProvider>
              <Board onReady={onReady} />
            </ReactFlowProvider>
            {!session.at.size && <Empty />}
            <Panel />
          </div>
        </div>
        <NewBucketDialog ask={send.busy ? null : asking} onClose={() => setAsking(null)} />
      </DeskContext.Provider>
    </ActsContext.Provider>
  );
}

const Empty = () => (
  <div className="pointer-events-none absolute inset-0 grid place-content-center justify-items-center gap-1 text-center">
    <p className="text-lg font-semibold">Drop files here</p>
    <p className="max-w-sm text-sm text-muted-foreground">
      Make versions of them, read, transcribe or ask about them on cards of their own, and send what you want to keep to a bucket or a table. Nothing is sent until you do.
    </p>
  </div>
);
