// Making a desk, with the + over the list or by dropping files on another page: it opens once it is made.
import { useAction } from "../../shared/action";
import { key, useApi } from "../../shared/api";
import { datedTitle, deskHash } from "./address";

/** The key of the list of desks. */
export const DESKS = key("/desks");

export function useNewDesk() {
  const client = useApi();
  return useAction(
    async () => {
      const desk = await client.post("/desks", { body: { title: datedTitle(), nodes: [], chat: { conversation: null, model: "" } } });
      location.hash = deskHash(desk.id);
    },
    { invalidates: [DESKS], failed: "The desk could not be made" },
  );
}
