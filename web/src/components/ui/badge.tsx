import { cva, type VariantProps } from "class-variance-authority";
import * as React from "react";

import { cn } from "@/lib/utils";

/** Small uppercase tags: yellow for what wants attention, plain for the rest. */
const badgeVariants = cva(
  "label-caps inline-flex items-center gap-1 rounded-sm px-1.5 py-0.5 whitespace-nowrap",
  {
    variants: {
      variant: {
        default: "bg-accent text-accent-foreground",
        outline: "ring-1 ring-inset ring-foreground/70 text-foreground",
        muted: "text-muted-foreground",
      },
    },
    defaultVariants: { variant: "default" },
  },
);

export function Badge({
  className,
  variant,
  ...props
}: React.HTMLAttributes<HTMLSpanElement> & VariantProps<typeof badgeVariants>) {
  return <span className={cn(badgeVariants({ variant }), className)} {...props} />;
}
