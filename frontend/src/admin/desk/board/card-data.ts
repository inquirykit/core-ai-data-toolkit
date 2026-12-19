// What the board draws of each card, worked out from the open desk. A card's data stays the same object while nothing it
// shows changes, so on a desk of hundreds only the cards that changed are drawn again.
import { useRef } from "react";
import type { Desk } from "../context";
import type { Dropped } from "../read/sniff";
import type { Place, Route } from "../route/rules";
import type { Making, Run, Sent, TextCard, Versions } from "../session";
import type { Squeezed } from "../shrink/targets";

interface Shared {
  place?: Place;
  route?: Route;
  sent?: Sent;
  run?: Run;
  making?: Making;
  sending: boolean;
}
export interface FileData extends Shared, Record<string, unknown> {
  d: Dropped;
  versions?: Versions;
  sq?: Squeezed;
  light: boolean;
}
export interface TextData extends Shared, Record<string, unknown> {
  t: TextCard;
}

/** Past this many files, the board shows their pictures' small copies. */
const MANY = 60;

/** The same values under the same names; a place or a route by what it says, as the plan makes them anew. */
function same(a: Record<string, unknown>, b: Record<string, unknown>, deep = true): boolean {
  const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
  for (const k of keys) {
    const [x, y] = [a[k], b[k]];
    if (Object.is(x, y)) continue;
    if (!deep || (k !== "place" && k !== "route") || !x || !y) return false;
    if (!same(x as Record<string, unknown>, y as Record<string, unknown>, false)) return false;
  }
  return true;
}

type CardData = { type: "file"; data: FileData } | { type: "text" | "note"; data: TextData };

type Cards = ReadonlyMap<string, CardData>;

/** The cards as they are now, each one that is as it was in ``old`` the same object; ``old`` itself when they all are,
 * as the board lays each new map over its own copy and draws again. */
export function cardsOver(old: Cards, { session: s, plan, shrunk, sending }: Pick<Desk, "session" | "plan" | "shrunk" | "sending">): Cards {
  const places = new Map(plan.places.map((p) => [p.id, p]));
  const next = new Map<string, CardData>();
  const put = (id: string, card: CardData) => {
    const was = old.get(id);
    next.set(id, was && was.type === card.type && same(was.data, card.data) ? was : card);
  };
  const shared = (id: string): Shared => {
    const route = plan.routes.get(id);
    return { route, place: places.get(route?.place ?? ""), sent: s.sent.get(id), run: s.runs.get(id), making: s.making.get(id), sending };
  };
  const light = s.files.length > MANY;
  for (const d of s.files) put(d.id, { type: "file", data: { d, versions: s.versions.get(d.id), sq: shrunk.get(d.id), light, ...shared(d.id) } });
  for (const t of s.texts) put(t.id, { type: t.kind, data: { t, ...shared(t.id) } });
  return next.size === old.size && [...next].every(([id, card]) => old.get(id) === card) ? old : next;
}

export function useCards(desk: Desk): Cards {
  const last = useRef<Cards>(new Map());
  last.current = cardsOver(last.current, desk);
  return last.current;
}
