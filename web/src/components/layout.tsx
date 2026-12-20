import * as React from "react";

import { cn } from "@/lib/utils";

/** The screen title: big and bold, on a dark rule that runs the width of the page. */
export function PageHeader({ title, description, actions }:
  { title: React.ReactNode; description?: React.ReactNode; actions?: React.ReactNode }) {
  return (
    <header className="flex flex-wrap items-end justify-between gap-4 border-b-2 border-rule pb-4">
      <div className="min-w-0">
        <h1 className="flex flex-wrap items-center gap-3 text-3xl font-bold tracking-tight">{title}</h1>
        {description && <div className="mt-1.5 text-sm text-muted-foreground">{description}</div>}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-4">{actions}</div>}
    </header>
  );
}

export type StatTone = "accent" | "light" | "dark";

const BAR: Record<StatTone, string> = {
  accent: "border-accent",
  light: "border-neutral-light",
  dark: "border-neutral-dark",
};

/** A headline number with a small caps label under it and a bar on its left. */
export function Stat({ value, label, note, tone = "light", className }:
  { value: React.ReactNode; label: React.ReactNode; note?: React.ReactNode; tone?: StatTone; className?: string }) {
  return (
    <div className={cn("flex flex-col gap-0.5 border-l-[3px] pl-3", BAR[tone], className)}>
      <span className="text-2xl font-semibold leading-tight tabular">{value}</span>
      <span className="label-caps text-muted-foreground">{label}</span>
      {note && <span className="mt-1 text-xs text-muted-foreground">{note}</span>}
    </div>
  );
}

/** The FocusTrigger mark: a yellow square with an F. */
export function BrandMark({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 32 32" className={className} aria-hidden>
      <rect x="1" y="1" width="30" height="30" rx="3" fill="var(--accent)" stroke="var(--rule)" strokeWidth="2" />
      <path d="M11 8h11v3.6h-7v3.6h6v3.6h-6V24h-4z" fill="var(--accent-foreground)" />
    </svg>
  );
}
