// One desk, open: its state (work/useSession.ts) and what works on it, each a part of its own (reading files, steps,
// sending, saving), given to the board, the panel and the header through the contexts (context.ts).
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { toast } from "sonner";
import { ReactFlowProvider } from "@xyflow/react";
import { useApi } from "../../shared/api";
import { fmtInt, plural } from "../../shared/format";
import { Board, type BoardView } from "./board/Board";
import { beside, near, spread, under } from "./board/layout";
import { Chat } from "./chat/Chat";
import { ActsContext, DeskContext, type Acts, type Ask, type ChatLink, type Desk as OpenDesk } from "./context";
import { Header } from "./Header";
import { onIncoming, taken } from "./incoming";
import { NewBucketDialog } from "./panel/bucket";
import { Panel } from "./panel/Panel";
import { newId, type Dropped } from "./read/sniff";
import { useKnown } from "./route/known";
import { plan as makePlan } from "./route/rules";
import { senders } from "./send/senders";
import { MOST_CARDS, MOST_SOURCES, settingsOf } from "./session";
import { useShrink } from "./shrink/queue";
import { readDefaults, writeDefaults, type Defaults } from "./shrink/targets";
import { fromSpec, toSpec, type DeskInfo } from "./spec";
import { cardActions, copyable, copyActions } from "./steps/card";
import { inputOf, modelFor } from "./steps/inputs";
import { missing } from "./steps/steps";
import { useFiles } from "./work/useFiles";
import { useSaved } from "./work/useSaved";
import { useSending } from "./work/useSending";
import { useSession } from "./work/useSession";
import { useSteps } from "./work/useSteps";

interface Props {
  desk: DeskInfo;
  /** Where the chat about the desk is drawn: in the section's own column, under the desks. */
  chatAt: HTMLElement | null;
}

const NO_CATALOG: OpenDesk["catalog"] = [];

export function Desk({ desk, chatAt }: Props) {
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
  const { known, loaded, error, retry } = useKnown(board, sentIds);
  const plan = useMemo(() => makePlan(going, known, session.chosen), [going, known, session.chosen]);
  const keep = useCallback((d: Dropped) => session.keep.get(d.id) ?? Boolean(defaults.keep), [session.keep, defaults.keep]);

  const steps = useSteps(latest, made, dispatch, files.put);
  const { send, stop: stopSending } = useSending({ latest, plan, shrunk, keep, defaults, dispatch });

  // Saved as it is once the places are known: until then a file not yet sent would be saved without one.
  const spec = useMemo(() => (loaded ? toSpec(session, plan, chat) : null), [loaded, session, plan, chat]);
  const opened = useMemo(() => JSON.stringify(toSpec(fromSpec(desk), { places: [], routes: new Map() }, desk.chat)), [desk]);
  const saved = useSaved(desk.id, spec, opened, desk.updated);

  // The board hands this over when it is drawn.
  const view = useRef<BoardView>({ at: () => ({ x: 0, y: 0 }), reveal: () => undefined });
  const onReady = useCallback((drawn: BoardView) => {
    view.current = drawn;
  }, []);

  /** Whether the desk has room for ``n`` cards more; said when it has not. */
  const room = useCallback(
    (n: number) => {
      const fits = latest.current.at.size + n <= MOST_CARDS;
      if (!fits) toast.warning(`A desk holds ${fmtInt(MOST_CARDS)} cards`, { description: "Take some off, or go on with another desk" });
      return fits;
    },
    [latest],
  );
  const { add, fetchSent } = files;
  const { run, stop } = steps;
  const select = useCallback((ids: string[]) => setSelected((was) => (was.size === ids.length && ids.every((id) => was.has(id)) ? was : new Set(ids))), []);
  const acts = useMemo<Acts>(
    () => ({
      dispatch,
      select,
      ask: setAsking,
      fetchSent: (id) => void fetchSent(id),
      run,
      stop,
      add: async (list, how = {}) => {
        await add(list, (dropped) => spread(dropped, latest.current, how.at ?? view.current.at()), how);
      },
      write: (kind, at, text = "") => {
        if (!room(1)) return;
        const id = newId();
        dispatch({ type: "write", card: { id, kind, name: kind === "note" ? "Note" : "Text.txt", text }, at: near(at ?? view.current.at(), latest.current) });
        select([id]);
      },
      remove: (ids) => {
        const before = latest.current;
        ids.forEach(stop);
        dispatch({ type: "remove", ids });
        select([]);
        toast(`${plural(ids.length, "card")} taken off the desk`, { action: { label: "Put back", onClick: () => room(ids.length) && dispatch({ type: "back", ids, from: before }) } });
      },
      make: (step, asked, how = {}) => {
        // A proposal of the chat may come after its cards were taken off.
        const ids = asked.filter((id) => latest.current.at.has(id));
        if (!ids.length) return void toast.warning("The cards it is made from are not on the desk any more");
        const joined = step.joins && !how.each;
        if (joined && ids.length > MOST_SOURCES) return void toast.warning(`A step reads at most ${MOST_SOURCES} cards together`);
        const each = joined ? [ids] : ids.map((id) => [id]);
        if (!room(each.length)) return;
        const cards = each.map((sources, i) => {
          const s = latest.current;
          const id = newId();
          const inputs = sources.map((x) => inputOf(s, x)).filter((x) => x !== null);
          const prompt = how.prompt ?? step.prompt?.start ?? "";
          const model = modelFor(step.tasks(inputs), models.current);
          const at = how.at ? near({ x: how.at.x, y: how.at.y + i * 240 }, s) : beside(sources, s);
          cardActions(s, id, step, { step: { action: step.action, model, prompt }, sources, stale: true }, at).forEach(dispatch);
          // Run at once when nothing is left to choose: a model is known, and there is something to ask.
          if (!missing(step, inputs, model, prompt)) run(id);
          return id;
        });
        select(cards);
        view.current.reveal(latest.current.at.get(cards[0])!);
      },
      duplicate: (asked) => {
        const ids = asked.filter((id) => copyable(latest.current, id));
        if (!ids.length || !room(ids.length)) return;
        const to = new Map(ids.map((id) => [id, newId()]));
        for (const [id, copy] of to) copyActions(latest.current, id, copy, under(id, latest.current)).forEach(dispatch);
        // The copies of a chain are made from each other: joined once all are there.
        for (const [id, copy] of to) {
          for (const source of latest.current.making.get(id)?.sources ?? []) {
            if (!to.has(source)) continue;
            dispatch({ type: "link", from: source, to: copy, off: true });
            dispatch({ type: "link", from: to.get(source)!, to: copy });
          }
        }
        select([...to.values()]);
        view.current.reveal(latest.current.at.get(to.get(ids[0])!)!);
      },
    }),
    [dispatch, select, room, add, fetchSent, run, stop, latest],
  );

  // Files dropped here, or on the page this desk was made from.
  useEffect(() => {
    const take = () => taken().forEach((drop) => void acts.add(drop.files, { folders: drop.folders, here: drop.here, at: drop.client && view.current.at(drop.client) }));
    take();
    return onIncoming(take);
  }, [acts]);

  const value: OpenDesk = { ...acts, id: desk.id, session, plan, known, catalog, defaults, setDefaults, shrunk, keep, selected, sending: send.busy, chat, setChat };
  return (
    <ActsContext.Provider value={acts}>
      <DeskContext.Provider value={value}>
        {chatAt && createPortal(<Chat />, chatAt)}
        <div className="flex min-w-0 flex-1 flex-col">
          <Header saved={saved} readError={error} onReadAgain={retry} onSend={() => void send.run()} onStop={stopSending} />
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
