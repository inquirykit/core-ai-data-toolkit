// A desk's address (#/desk/<id>), and the name of one made by itself.
import { parseHash } from "../../shared/browser";

/** The desk open, by the hash; null on any other page, and on the list alone. */
export function deskFromHash(hash: string): string | null {
  const [section, id] = parseHash(hash).parts;
  return section === "desk" && /^[0-9a-f]{8,32}$/.test(id ?? "") ? id : null;
}
export const deskHash = (id: string | null) => (id ? `#/desk/${id}` : "#/desk");

export const datedTitle = (now = new Date()) => `${now.toLocaleDateString(undefined, { day: "numeric", month: "short" })}, ${now.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}`;
