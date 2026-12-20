import { cn } from "@/lib/utils";

export function LiveIndicator({ live }: { live: boolean }) {
  return (
    <span className="inline-flex items-center gap-1.5 text-xs text-muted-foreground" aria-live="polite">
      <span className={cn("h-2 w-2 rounded-full", live ? "bg-good" : "bg-muted-foreground/40")} aria-hidden />
      {live ? "Live" : "Reconnecting…"}
    </span>
  );
}
