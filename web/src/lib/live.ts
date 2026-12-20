import { useCallback, useEffect, useRef, useState } from "react";

import { subscribe, type ConsoleEvent } from "@/lib/api";

/** Load something, and load it again whenever the server says it may have changed. Bursts
 *  of events (a run touching a ticket several times) are folded into one reload. */
export function useLive<T>(
  load: () => Promise<T>,
  relevant: (e: ConsoleEvent) => boolean = () => true,
  deps: unknown[] = [],
) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [live, setLive] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const loadRef = useRef(load);
  loadRef.current = load;
  const relevantRef = useRef(relevant);
  relevantRef.current = relevant;

  const reload = useCallback(async () => {
    try {
      setData(await loadRef.current());
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, []);

  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => void reload(), [reload, ...deps]);

  useEffect(() => {
    return subscribe(
      (e) => {
        if (e.kind !== "reload" && !relevantRef.current(e)) return;
        if (timer.current) clearTimeout(timer.current);
        timer.current = setTimeout(() => void reload(), 300);
      },
      setLive,
    );
  }, [reload]);

  return { data, error, live, reload };
}

