// The formats this browser can make, asked of the worker once: images by trying one, videos and recordings by asking
// the browser's own encoders. The size settings say which formats are out of reach here.
import { useEffect, useState } from "react";
import { shrinkQueue } from "./queue";

let asked: Promise<Record<string, boolean>> | null = null;

/** Format ("webp", "h264", "opus"...) to whether this browser makes it; null until known. */
export function useEncodable(): Record<string, boolean> | null {
  const [can, setCan] = useState<Record<string, boolean> | null>(null);
  useEffect(() => {
    let on = true;
    asked ??= shrinkQueue().probe();
    void asked.then((r) => on && setCan(r));
    return () => {
      on = false;
    };
  }, []);
  return can;
}
