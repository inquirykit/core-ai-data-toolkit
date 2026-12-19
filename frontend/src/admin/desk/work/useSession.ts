// The open desk's state (session.ts), with the newest of it at hand for work that outlives a drawing of the page: a step
// that waited for a model writes to the desk as it is then.
import { useCallback, useRef, useState, type Dispatch, type RefObject } from "react";
import { session as reduce, type Action, type Session } from "../session";

export function useSession(start: () => Session): [Session, Dispatch<Action>, RefObject<Session>] {
  const [state, setState] = useState(start);
  const latest = useRef(state);
  const dispatch = useCallback((action: Action) => {
    latest.current = reduce(latest.current, action);
    setState(latest.current);
  }, []);
  return [state, dispatch, latest];
}
