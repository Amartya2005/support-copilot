import { useEffect, useState } from "react";

/** Now, ticking every `everyMs`, corrected by the server's clock so SLA countdowns agree
 *  with the API rather than with the viewer's computer. */
let skewMs = 0;

export function syncClock(serverIso: string) {
  skewMs = new Date(serverIso).getTime() - Date.now();
}

export function useNow(everyMs = 1000): number {
  const [now, setNow] = useState(() => Date.now() + skewMs);
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now() + skewMs), everyMs);
    return () => clearInterval(id);
  }, [everyMs]);
  return now;
}
