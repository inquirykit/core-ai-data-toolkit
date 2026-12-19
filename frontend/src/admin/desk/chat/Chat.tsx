// The chat about the desk that is open, under the list of desks: the model is told the desk's cards and the words of
// those selected, and what it proposes to do (chat/tools.ts) waits for the admin's Accept. It is kept as a conversation
// of the playground, which the desk names, so it can be opened there too.
import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowUp, Check, Loader2, MessageSquare, Square, StickyNote, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { message } from "../../../shared/errors";
import { useAction } from "../../../shared/action";
import { ApiError, key, useApi } from "../../../shared/api";
import { filterModels, CHAT_TASKS } from "../../../shared/model-browser/catalog";
import { plural } from "../../../shared/format";
import { Markdown } from "../../playground/Markdown";
import { ModelPicker } from "../../playground/ModelPicker";
import { useActs, useDesk } from "../context";
import type { Reply } from "../steps/run";
import { modelFor, rememberModel } from "../steps/inputs";
import { deskInWords, proposals, system, TOOLS, type Proposal } from "./tools";

interface Turn {
  role: "user" | "assistant";
  content: string;
  model?: string;
  proposals?: (Proposal & { done?: "accepted" | "left" })[];
}

const CONVERSATIONS = key("/playground/conversations");

export function Chat() {
  const client = useApi();
  const conversation = useDesk().chat.conversation ?? null;
  // The conversation the desk names, once; one deleted since is begun anew.
  const opened = useQuery({
    queryKey: ["desk", "chat", conversation],
    enabled: conversation !== null,
    staleTime: Infinity,
    gcTime: 0,
    queryFn: async () => {
      try {
        return await client.get("/playground/conversations/{conversation_id}", { params: { path: { conversation_id: conversation! } } });
      } catch (e) {
        if (e instanceof ApiError && e.status === 404) return null;
        throw e;
      }
    },
  });
  const begun = useRef(conversation);
  // A conversation made here is not loaded over the one shown.
  const waiting = begun.current !== null && opened.isPending;
  if (waiting) return <p className="p-3 text-xs text-muted-foreground">Reading the chat…</p>;
  const log = begun.current === null ? [] : (opened.data?.columns[0]?.log ?? []).map((e): Turn => ({ role: e.role, content: e.content, model: e.model ?? undefined }));
  return <Talk start={log} />;
}

function Talk({ start }: { start: Turn[] }) {
  const client = useApi();
  const desk = useDesk();
  const { catalog, session, selected, chat: link, setChat } = desk;
  const acts = useActs();
  const [turns, setTurns] = useState<Turn[]>(start);
  const [text, setText] = useState("");
  const [failed, setFailed] = useState<string | null>(null);
  const ctrl = useRef<AbortController | null>(null);
  const foot = useRef<HTMLDivElement>(null);
  // One that writes before one that sees, which was last used to read a scan perhaps: only the first can propose.
  const model = link.model || (CHAT_TASKS.map((t) => modelFor([t], catalog)).find(Boolean) ?? "");
  const proposes = !catalog.find((c) => c.task === "vision-language")?.models.some((m) => m.id === model);
  const most = client.useQuery("get", "/tasks", undefined, { staleTime: Infinity }).data?.limits.max_generation_length ?? 512;
  // In braces: a browser may answer scrollIntoView with a promise, which React would take for the effect's cleanup.
  useEffect(() => {
    void foot.current?.scrollIntoView({ block: "nearest" });
  }, [turns]);
  useEffect(() => () => ctrl.current?.abort(), []);

  const save = useAction(
    async (log: Turn[], asked: string) => {
      const body = {
        title: `${session.title || "Desk"} (desk)`.slice(0, 200),
        settings: { system: "", temperature: 0.3, max_tokens: most },
        columns: [{ model: asked, log: log.map(({ role, content, model }) => ({ role, content, ...(model && { model }) })) }],
      };
      if (link.conversation) {
        try {
          await client.put("/playground/conversations/{conversation_id}", { params: { path: { conversation_id: link.conversation } }, body });
          return;
        } catch (e) {
          if (!(e instanceof ApiError && e.status === 404)) throw e;
        }
      }
      const made = await client.post("/playground/conversations", { body });
      setChat({ conversation: made.id, model: asked });
    },
    { invalidates: [CONVERSATIONS], failed: "The chat was not saved" },
  );

  const ask = useAction(
    async (asked: string, log: Turn[]) => {
      ctrl.current = new AbortController();
      setFailed(null);
      try {
        const reply = await client.with({ "X-Trace-Tag": "desk" }).post("/v1/chat/completions", {
          body: {
            model: asked,
            messages: [{ role: "system", content: `${system(proposes)}\n\n${deskInWords(desk)}` }, ...log.map(({ role, content }) => ({ role, content }))],
            ...(proposes && { tools: TOOLS }),
            temperature: 0.3,
            max_tokens: most,
          },
          signal: ctrl.current.signal,
        });
        const message = (reply as Reply).choices[0]?.message;
        const proposed = proposals(message?.tool_calls, desk);
        // A reply of proposals alone is kept as what it proposed, so the next turn and the saved chat have it.
        const content = (message?.content ?? "").trim() || proposed.map((p) => `Proposed: ${p.says}${p.refused ? ` (not possible: ${p.refused})` : ""}`).join("\n") || "(no answer)";
        const next: Turn[] = [...log, { role: "assistant", content, model: asked, proposals: proposed }];
        setTurns(next);
        void save.run(next, asked);
      } catch (e) {
        if (!(e instanceof DOMException && e.name === "AbortError")) setFailed(message(e));
      }
    },
    { failed: "The model did not answer" },
  );

  const send = () => {
    const words = text.trim();
    if (!words || !model || ask.busy) return;
    const log: Turn[] = [...turns, { role: "user", content: words }];
    setTurns(log);
    setText("");
    void ask.run(model, log);
  };
  const settle = (turn: number, at: number, done: "accepted" | "left") =>
    setTurns((ts) => ts.map((t, i) => (i === turn ? { ...t, proposals: t.proposals?.map((p, j) => (j === at ? { ...p, done } : p)) } : t)));

  const entries = CHAT_TASKS.flatMap((task) => filterModels(catalog.find((c) => c.task === task)?.models ?? [], { query: "", status: "all", tag: "" }).map((m) => ({ id: m.id, task, status: m.status })));
  return (
    <section aria-label="Chat" className="flex min-h-0 flex-1 flex-col border-t">
      <h3 className="flex items-center gap-1.5 px-3 pt-2.5 pb-1 text-xs font-medium text-muted-foreground">
        <MessageSquare className="size-3 shrink-0" aria-hidden="true" /> Chat
        <span className="ml-auto truncate font-normal">{session.title}</span>
      </h3>
      <div className="grid min-h-0 flex-1 content-start gap-3 overflow-y-auto px-3 py-2 text-[13px]">
        {!turns.length && <p className="text-xs text-muted-foreground">Ask about the cards here, or say what to do with them: each thing it proposes waits for you.</p>}
        {turns.map((t, i) =>
          t.role === "user" ? (
            <p key={i} className="max-w-[90%] justify-self-end rounded-lg bg-muted px-2.5 py-1.5 whitespace-pre-wrap">
              {t.content}
            </p>
          ) : (
            <div key={i} className="grid min-w-0 gap-2">
              {!t.proposals?.length || !t.content.startsWith("Proposed: ") ? <Markdown text={t.content} writing={false} /> : null}
              {t.proposals?.map((p, j) => (
                <div key={j} className="grid gap-1.5 rounded-md border px-2.5 py-2 text-xs">
                  <span>{p.says}</span>
                  {p.refused ? (
                    <span className="text-muted-foreground">Not possible: {p.refused}</span>
                  ) : p.done ? (
                    <span className="text-muted-foreground">{p.done === "accepted" ? "Done" : "Left"}</span>
                  ) : (
                    <span className="flex gap-1.5">
                      <Button
                        type="button"
                        size="sm"
                        className="h-7"
                        onClick={() => {
                          p.accept?.(acts);
                          settle(i, j, "accepted");
                        }}
                      >
                        <Check aria-hidden="true" /> Accept
                      </Button>
                      <Button type="button" size="sm" variant="ghost" className="h-7" onClick={() => settle(i, j, "left")}>
                        <X aria-hidden="true" /> Leave it
                      </Button>
                    </span>
                  )}
                </div>
              ))}
              {!t.content.startsWith("Proposed: ") && (
                <button type="button" className="flex items-center gap-1 justify-self-start text-xs text-muted-foreground hover:text-foreground" onClick={() => acts.write("text", undefined, t.content)}>
                  <StickyNote className="size-3" aria-hidden="true" /> Put it on the desk
                </button>
              )}
            </div>
          ),
        )}
        {ask.busy && (
          <span className="flex items-center gap-1.5 text-xs text-muted-foreground" role="status">
            <Loader2 className="size-3 animate-spin" aria-hidden="true" /> Thinking…
          </span>
        )}
        {failed && <p className="text-xs text-critical-text">{failed}</p>}
        <div ref={foot} />
      </div>
      <form
        className="grid gap-1.5 border-t p-2"
        onSubmit={(e) => {
          e.preventDefault();
          send();
        }}
      >
        {selected.size > 0 && <span className="px-1 text-[11px] text-muted-foreground">About {plural(selected.size, "selected card")}</span>}
        <div className="relative">
          <Textarea
            aria-label="Message"
            placeholder={model ? "Ask about this desk" : "Choose a model below first"}
            rows={2}
            className="max-h-32 min-h-0 resize-none pr-10 text-[13px]"
            value={text}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing) return;
              e.preventDefault();
              send();
            }}
          />
          {ask.busy ? (
            <Button type="button" size="icon-sm" variant="outline" aria-label="Stop" className="absolute right-1.5 bottom-1.5 size-7" onClick={() => ctrl.current?.abort()}>
              <Square aria-hidden="true" />
            </Button>
          ) : (
            <Button type="submit" size="icon-sm" aria-label="Send the message" disabled={!text.trim() || !model} className="absolute right-1.5 bottom-1.5 size-7">
              <ArrowUp aria-hidden="true" />
            </Button>
          )}
        </div>
        <ModelPicker
          entries={entries}
          tasks={CHAT_TASKS}
          value={model ? (entries.find((e) => e.id === model) ?? { id: model }) : null}
          pickLabel="Use it in the chat"
          label="The chat's model"
          onChange={(e) => {
            rememberModel(e.task ?? CHAT_TASKS[0], e.id);
            setChat({ ...link, model: e.id });
          }}
        />
        {model && !proposes && <p className="px-1 text-[11px] text-muted-foreground">This model answers only. Choose a text model to have things proposed.</p>}
      </form>
    </section>
  );
}
