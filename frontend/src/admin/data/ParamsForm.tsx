// The params of a view, a dashboard or a table's action as a form made from their JSON Schema (SchemaForm), with
// its Run button.
import { useEffect, useMemo, useRef, useState } from "react";
import { Play } from "lucide-react";
import { SubmitButton } from "../../shared/components";
import { valueKey } from "../../shared/form-schema";
import { SchemaForm, type SchemaFormHandle } from "../../shared/schema-form";
import { paramNames, paramsForm, type ParamsSchema, type ParamValues } from "./views/views";

/**
 * The params as a form made from their JSON Schema, starting from ``values`` (the hash's)
 * and again whenever they change; ``onRun`` gets what is typed once it validates.
 */
export function ParamsForm(props: { schema: ParamsSchema | undefined; values: ParamValues; busy?: boolean; label?: string; onRun(values: ParamValues): void }) {
  const form = useRef<SchemaFormHandle>(null);
  const [draft, setDraft] = useState<ParamValues>(props.values);
  const key = valueKey(props.values);
  useEffect(() => setDraft(props.values), [key]);
  const schema = useMemo(() => paramsForm(props.schema), [props.schema]);
  if (!paramNames(props.schema).length) {
    return (
      <div>
        <SubmitButton type="button" size="sm" busy={props.busy} icon={<Play aria-hidden="true" />} onClick={() => props.onRun({})}>
          {props.label ?? "Run"}
        </SubmitButton>
      </div>
    );
  }
  return (
    <form
      noValidate
      className="grid gap-3 rounded-lg border bg-muted/30 p-3"
      aria-label="Params"
      onSubmit={(event) => {
        event.preventDefault();
        // A form still loading has said nothing yet: the server checks the values, and fills in the defaults.
        if (form.current && !form.current.validate()) return;
        props.onRun(draft);
      }}
    >
      <SchemaForm ref={form} schema={schema} value={draft} onChange={(v) => setDraft((v ?? {}) as ParamValues)} />
      <div>
        <SubmitButton size="sm" busy={props.busy} icon={<Play aria-hidden="true" />}>
          {props.label ?? "Run"}
        </SubmitButton>
      </div>
    </form>
  );
}
