import { cn } from "@/lib/utils";

/** A one-row choice of a few options (tabs, date ranges): a dark, ruled toggle. */
export function Segmented<T extends string | number>({
  value,
  options,
  onChange,
  label,
  className,
}: {
  value: T;
  options: { value: T; label: string }[];
  onChange: (v: T) => void;
  label: string;
  className?: string;
}) {
  return (
    <div role="radiogroup" aria-label={label}
         className={cn("inline-flex rounded-sm ring-[1.5px] ring-inset ring-foreground", className)}>
      {options.map((o) => (
        <button
          key={String(o.value)}
          role="radio"
          aria-checked={o.value === value}
          onClick={() => onChange(o.value)}
          className={cn(
            "h-7 flex-1 rounded-[2px] px-3 text-xs font-medium cursor-pointer whitespace-nowrap",
            "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-foreground",
            o.value === value ? "bg-primary text-primary-foreground" : "text-foreground hover:bg-muted",
          )}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}
