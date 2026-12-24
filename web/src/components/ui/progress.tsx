import { cn } from "@/lib/utils"

interface ProgressBarProps {
  /** Fraction 0..1 as the server measured it. */
  value: number
  label: string
  /** Read out after the percentage, e.g. the current stage. */
  text?: string
  className?: string
}

/** A determinate bar. It shows the value it is given; the short transition only
 * joins two measurements and never runs ahead of them. */
export function ProgressBar({ value, label, text, className }: ProgressBarProps) {
  const pct = Math.floor(value * 100)
  return (
    <div
      className={cn("h-1.5 overflow-hidden rounded-full bg-muted", className)}
      role="progressbar"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={pct}
      aria-valuetext={text ? `${pct}%, ${text}` : `${pct}%`}
    >
      <div
        className="h-full rounded-full bg-foreground/70 transition-[width] duration-200 ease-linear"
        style={{ width: `${value * 100}%` }}
      />
    </div>
  )
}
