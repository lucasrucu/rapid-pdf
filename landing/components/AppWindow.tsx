import Image from "next/image";

import { cn } from "@/lib/utils";

export function AppWindow({
  src,
  alt,
  priority = false,
  className,
}: {
  src: string;
  alt: string;
  priority?: boolean;
  className?: string;
}) {
  return (
    <div
      className={cn(
        "overflow-hidden rounded-xl border border-border bg-card",
        "shadow-[0_1px_2px_rgba(25,20,12,0.04),0_12px_28px_-8px_rgba(25,20,12,0.18),0_2px_8px_-2px_rgba(25,20,12,0.10)]",
        className,
      )}
    >
      <Image
        src={src}
        alt={alt}
        width={1400}
        height={925}
        preload={priority}
        className="h-auto w-full"
      />
    </div>
  );
}
