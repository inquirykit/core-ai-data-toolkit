// What the editors of a spec saved by name share (an alert rule, a remote, an enricher): its form made from the API's
// schema of it, whether it is edited, Save (checked, then PUT whole), Delete, and the footer that holds them.
import { useRef, useState, type FormEvent, type ReactNode } from "react";
import type { QueryKey } from "@tanstack/react-query";
import { CardFooter } from "@/components/ui/card";
import { useAction } from "../shared/action";
import { Notice, SubmitButton } from "../shared/components";
import { formValue, valueKey } from "../shared/form-schema";
import { SchemaForm, useApiSchema, type FormSchema, type SchemaFormHandle, type UiSchema } from "../shared/schema-form";
import { DetailSkeleton } from "./layout";

/**
 * One spec's form, from the API's schema named ``schema``: it starts from ``loaded`` (``fresh`` for a new one) once
 * the schema has loaded, and starts over from it after a save, once the ``list`` it is shown from has loaded again;
 * a new one then opens at ``hash``. ``remove`` deletes the saved one and goes elsewhere.
 */
export function useSpecEditor<V, S extends { name: string }>(opts: {
  schema: string;
  loaded: ({ name: string } & Record<string, unknown>) | null;
  fresh(schema: FormSchema): V;
  put(value: V): Promise<S>;
  list: QueryKey;
  /** What else a save or a delete changes */
  also?: QueryKey[];
  hash(name: string): string;
  remove?(name: string): Promise<void>;
}) {
  const { schema, error } = useApiSchema(opts.schema);
  const { loaded } = opts;
  const isNew = !loaded;
  const start = (s: FormSchema): V => (loaded ? (formValue(s, loaded) as V) : opts.fresh(s));
  const [value, setValue] = useState<V | null>(null);
  if (schema && value === null) setValue(start(schema));
  const form = useRef<SchemaFormHandle>(null);
  const dirty = schema !== null && value !== null && valueKey(value) !== valueKey(start(schema));

  /** The value, once the form says it can be sent; throws what to do when it cannot. */
  const checked = (): V => {
    if (!value || !form.current?.validate()) throw new Error("Some fields need fixing: see under each");
    return value;
  };
  const save = useAction(
    async (event: FormEvent) => {
      event.preventDefault();
      return opts.put(checked());
    },
    { notice: true, success: (saved) => `Saved ${saved.name}.`, invalidates: [opts.list, ...(opts.also ?? [])] },
  );
  const submit = async (event: FormEvent) => {
    const saved = await save.run(event);
    if (!saved) return;
    setValue(null);
    if (isNew) location.hash = opts.hash(saved.name);
  };
  const remove = useAction(
    async () => {
      if (loaded) await opts.remove?.(loaded.name);
    },
    { success: () => `Deleted ${loaded?.name}.`, failed: () => `Could not delete ${loaded?.name}`, invalidates: [opts.list, ...(opts.also ?? [])] },
  );

  const fields = (uiSchema: UiSchema) =>
    schema && value ? (
      <SchemaForm ref={form} schema={schema} uiSchema={uiSchema} value={value} onChange={setValue} />
    ) : error ? (
      <Notice notice={{ text: error, kind: "error" }} />
    ) : (
      <DetailSkeleton />
    );
  return { isNew, value, dirty, checked, save, submit, remove, restart: () => setValue(null), fields };
}

/** Under a spec's form: ``children`` (Delete, a reset, a note) on the left; whether it is edited and Save, or Create for a new one, on the right. */
export function SpecFooter({ editor, children }: { editor: { isNew: boolean; dirty: boolean; save: { busy: boolean } }; children?: ReactNode }) {
  return (
    <CardFooter className="mt-6 flex flex-wrap items-center gap-3 border-t pt-4 [.border-t]:pt-4">
      {children}
      <div className="ml-auto flex items-center gap-3">
        {editor.dirty && <span className="text-xs text-muted-foreground">Unsaved changes</span>}
        <SubmitButton busy={editor.save.busy} disabled={!editor.isNew && !editor.dirty}>
          {editor.isNew ? "Create" : "Save"}
        </SubmitButton>
      </div>
    </CardFooter>
  );
}
