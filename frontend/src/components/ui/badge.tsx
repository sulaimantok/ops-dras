import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const badgeVariants = cva(
  "inline-flex items-center whitespace-nowrap rounded-full border border-solid px-2 py-0.5 text-[12px] font-medium leading-[1.35]",
  {
    variants: {
      variant: {
        default: "border-action bg-action-soft text-action",
        secondary: "border-line bg-raised text-ink",
        success: "border-ok-line bg-ok-bg text-ok",
        warning: "border-wait-line bg-wait-bg text-wait",
        destructive: "border-bad-line bg-bad-bg text-bad",
        info: "border-info-line bg-info-bg text-info",
        muted: "border-line bg-raised text-muted",
      },
    },
    defaultVariants: {
      variant: "secondary",
    },
  },
);

export interface BadgeProps
  extends React.HTMLAttributes<HTMLSpanElement>,
    VariantProps<typeof badgeVariants> {}

function Badge({ className, variant, ...props }: BadgeProps) {
  return <span className={cn(badgeVariants({ variant }), className)} {...props} />;
}

export { Badge, badgeVariants };
