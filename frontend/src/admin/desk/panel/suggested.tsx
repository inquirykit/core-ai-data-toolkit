// What is suggested for cards that go nowhere yet, taken with one press: nothing is sent to a place nobody chose.
import { Check } from "lucide-react";
import { Button } from "@/components/ui/button";
import { plural } from "../../../shared/format";
import { useDesk } from "../context";
import { placeLabel, placeOf, suggestedFor } from "../route/rules";

/** A button for each place suggested for ``ids``, and one that takes them all. */
export function Suggested({ ids }: { ids: string[] }) {
  const { plan, dispatch, sending } = useDesk();
  const by = [...suggestedFor(plan, ids)];
  const take = (some: typeof by) => some.forEach(([place, cards]) => dispatch({ type: "choose", ids: cards, place }));
  if (!by.length) return null;
  return (
    <div className="grid justify-items-start gap-1.5">
      <span className="text-xs text-muted-foreground">{ids.length === 1 ? `Suggested: ${plan.routes.get(ids[0])?.why}` : "Suggested"}</span>
      {by.map(([place, cards]) => (
        <Button key={place} type="button" variant="outline" size="sm" className="max-w-full" disabled={sending} onClick={() => take([[place, cards]])}>
          <Check aria-hidden="true" />
          <span className="truncate">Use {placeLabel(placeOf(place)!)}</span>
          {ids.length > 1 && <span className="font-normal text-muted-foreground">{plural(cards.length, "card")}</span>}
        </Button>
      ))}
      {by.length > 1 && (
        <Button type="button" size="sm" disabled={sending} onClick={() => take(by)}>
          Use them all
        </Button>
      )}
    </div>
  );
}
