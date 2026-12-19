// Work done a few at a time: a drop of hundreds of files is read so, and the steps run so.

/** Runs each ``work`` handed to it, at most ``n`` at once and the rest in their order. */
export function limited(n: number): <T>(work: () => Promise<T>) => Promise<T> {
  let busy = 0;
  const waiting: (() => void)[] = [];
  return async (work) => {
    if (busy >= n) await new Promise<void>((go) => waiting.push(go));
    busy++;
    try {
      return await work();
    } finally {
      busy--;
      waiting.shift()?.();
    }
  };
}
