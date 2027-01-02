import * as React from "react";
import { Slot } from "@radix-ui/react-slot";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const buttonVariants = cva(
  "vol-ui-control inline-flex cursor-pointer items-center justify-center gap-1.5 whitespace-nowrap rounded-md border border-solid font-medium leading-none no-underline transition-colors hover:no-underline disabled:cursor-not-allowed disabled:opacity-60",
  {
    variants: {
      variant: {
        default: "border-action bg-action text-white hover:border-action-hover hover:bg-action-hover hover:text-white",
        secondary: "border-control bg-panel text-ink hover:bg-raised hover:text-ink",
        destructive: "border-bad bg-bad text-white hover:opacity-95 hover:text-white",
        outline: "border-line bg-transparent text-ink hover:bg-raised",
        ghost: "border-transparent bg-transparent text-ink hover:bg-raised",
        link: "border-transparent bg-transparent px-0 text-action hover:underline",
      },
      size: {
        default: "min-h-[36px] px-3.5 text-[14px]",
        sm: "min-h-[32px] px-3 text-[13px]",
        xs: "min-h-[28px] px-2.5 text-[13px]",
        icon: "h-8 w-8 p-0",
      },
    },
    defaultVariants: {
      variant: "default",
      size: "default",
    },
  },
);

export interface ButtonProps
  extends React.ButtonHTMLAttributes<HTMLButtonElement>,
    VariantProps<typeof buttonVariants> {
  asChild?: boolean;
}

const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant, size, asChild = false, ...props }, ref) => {
    const Comp = asChild ? Slot : "button";
    return (
      <Comp
        className={cn(buttonVariants({ variant, size }), className)}
        ref={ref}
        {...props}
      />
    );
  },
);
Button.displayName = "Button";

export { Button, buttonVariants };
