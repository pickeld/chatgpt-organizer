import { ExternalLink } from "lucide-react";

import { Button } from "@/components/ui/button";
import { safeChatgptLink } from "@/lib/links";
import { cn } from "@/lib/utils";

/** Deep link to chatgpt.com (only chatgpt.com URLs are rendered). */
export function OpenInChatGPT({
  href,
  label = "Open in ChatGPT",
  variant = "outline",
  size = "sm",
  className,
  iconOnly,
}: {
  href: string | null | undefined;
  label?: string;
  variant?: "outline" | "ghost" | "default" | "link" | "secondary";
  size?: "sm" | "default" | "icon-sm";
  className?: string;
  iconOnly?: boolean;
}) {
  const safe = safeChatgptLink(href);
  if (!safe) return null;
  return (
    <Button asChild variant={variant} size={iconOnly ? "icon-sm" : size} className={cn(className)}>
      <a href={safe} target="_blank" rel="noreferrer noopener" aria-label={iconOnly ? label : undefined} title={iconOnly ? label : undefined}>
        <ExternalLink />
        {!iconOnly && label}
      </a>
    </Button>
  );
}
