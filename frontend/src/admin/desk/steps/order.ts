// What has to run before a card's step: the cards it is made from that are out of date themselves, each after its own.
import type { Making } from "../session";

/** ``id`` and the stale cards it is made from, in the order to run them. */
export function runOrder(making: ReadonlyMap<string, Making>, id: string): string[] {
  const out: string[] = [];
  const visit = (card: string, asked: boolean) => {
    const m = making.get(card);
    if (!m || out.includes(card) || !(asked || m.stale)) return;
    for (const s of m.sources) visit(s, false);
    out.push(card);
  };
  visit(id, true);
  return out;
}
