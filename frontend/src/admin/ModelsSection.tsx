// /admin#/models: the model browser, every model the service can run, on its own script, loaded when the section is
// first opened. #/models?model=<id>&task=<task> opens on that model's details (a trained model's job links there).
import { Card } from "@/components/ui/card";
import { parseHash } from "../shared/browser";
import { modelFromParams } from "../shared/model-browser/catalog";
import { ModelBrowserPanel } from "../shared/model-browser/ModelBrowser";
import type { Stats } from "../shared/types";

/** The loaded models' keys, which change when one is loaded or unloaded. */
const loadedKeys = (stats: Stats | null) => (stats ? Object.keys(stats.cache.model_details).sort().join("|") : "");

export function ModelsSection({ stats }: { stats: Stats | null }) {
  const open = modelFromParams(parseHash(location.hash).params);
  return (
    <Card className="h-[calc(100svh-8rem)] min-h-[520px] gap-0 overflow-hidden py-0">
      <ModelBrowserPanel key={open ? `${open.id}\n${open.task}` : ""} startOn={open} load refreshKey={loadedKeys(stats)} />
    </Card>
  );
}
