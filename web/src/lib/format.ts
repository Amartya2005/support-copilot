export function pct(v: number | null | undefined, digits = 0): string {
  return v == null ? "–" : `${(v * 100).toFixed(digits)}%`;
}

export function duration(seconds: number | null | undefined): string {
  if (seconds == null) return "–";
  const s = Math.abs(seconds);
  if (s < 60) return `${Math.round(s)}s`;
  if (s < 3600) return `${Math.round(s / 60)}m`;
  if (s < 86400) {
    const h = Math.floor(s / 3600);
    const m = Math.round((s % 3600) / 60);
    return m ? `${h}h ${m}m` : `${h}h`;
  }
  const d = Math.floor(s / 86400);
  const h = Math.round((s % 86400) / 3600);
  return h ? `${d}d ${h}h` : `${d}d`;
}

export function ms(v: number | null | undefined): string {
  if (v == null) return "–";
  return v < 1000 ? `${Math.round(v)} ms` : `${(v / 1000).toFixed(1)} s`;
}

export function usd(v: number | null | undefined): string {
  if (v == null) return "–";
  if (v === 0) return "$0";
  // Notional model costs are often fractions of a cent: keep two significant figures.
  if (Math.abs(v) < 0.01) return `$${Number(v.toPrecision(2)).toFixed(Math.min(10, 1 - Math.floor(Math.log10(Math.abs(v)))))}`;
  return `$${v.toFixed(2)}`;
}

export function int(v: number | null | undefined): string {
  return v == null ? "–" : Math.round(v).toLocaleString();
}

export function when(iso: string | null | undefined): string {
  if (!iso) return "–";
  return new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

export function words(s: string | null | undefined): string {
  return (s ?? "").replaceAll("_", " ");
}
