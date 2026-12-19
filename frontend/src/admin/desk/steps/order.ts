// What has to run before a card's step: the cards it is made from that are out of date themselves, or running, each
// after its own. One whose words were changed by hand is read as it is: running it would write over them, which only
// the admin does, on that card.
import type { Making } from "../session";

/** ``id`` and the cards it is made from that are stale or still ``running``, in the order to run or wait for them. */
export function runOrder(making: ReadonlyMap<string, Making>, id: string, running: (card: string) => boolean = () => false): string[] {
  const out: string[] = [];
  const visit = (card: string, asked: boolean) => {
    const m = making.get(card);
    if (!m || out.includes(card) || !(asked || running(card) || (m.stale && !m.edited))) return;
    for (const s of m.sources) visit(s, false);
    out.push(card);
  };
  visit(id, true);
  return out;
}
