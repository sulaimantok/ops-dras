import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const alertVariants = cva(
  "flex flex-wrap items-start justify-between gap-3 rounded-md border border-solid px-4 py-3 text-[14px] leading-[1.45]",
  {
    variants: {
      variant: {
        default: "border-line bg-panel text-ink",
        info: "border-info-line bg-info-bg text-ink",
        success: "border-ok-line bg-ok-bg text-ok",
        warning: "border-wait-line bg-wait-bg text-ink",
        destructive: "border-bad-line bg-bad-bg text-ink",
      },
    },
    defaultVariants: {
      variant: "default",
    },
  },
);

const Alert = React.forwardRef<
  HTMLDivElement,
  React.HTMLAttributes<HTMLDivElement> & VariantProps<typeof alertVariants>
>(({ className, variant, ...props }, ref) => (
  <div ref={ref} className={cn(alertVariants({ variant }), className)} {...props} />
));
Alert.displayName = "Alert";

const AlertDescription = React.forwardRef<
  HTMLDivElement,
  React.HTMLAttributes<HTMLDivElement>
>(({ className, ...props }, ref) => (
  <div ref={ref} className={cn("min-w-0 flex-1 break-words", className)} {...props} />
));
AlertDescription.displayName = "AlertDescription";

export { Alert, AlertDescription, alertVariants };
