import { useEffect, useState } from "react";

/** Hash routes, so the console works from any static host with no rewrite rules:
 *  #/queue, #/approvals, #/tickets/T-000123, #/analytics */
export type Route =
  | { screen: "queue" }
  | { screen: "approvals" }
  | { screen: "ticket"; key: string }
  | { screen: "analytics" };

export function parse(hash: string): Route {
  const parts = hash.replace(/^#\/?/, "").split("/");
  if (parts[0] === "tickets" && parts[1]) return { screen: "ticket", key: decodeURIComponent(parts[1]) };
  if (parts[0] === "approvals") return { screen: "approvals" };
  if (parts[0] === "analytics") return { screen: "analytics" };
  return { screen: "queue" };
}

export function useRoute(): Route {
  const [route, setRoute] = useState(() => parse(location.hash));
  useEffect(() => {
    const on = () => setRoute(parse(location.hash));
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}

export const href = {
  queue: "#/queue",
  approvals: "#/approvals",
  analytics: "#/analytics",
  ticket: (ref: string) => `#/tickets/${encodeURIComponent(ref)}`,
};
