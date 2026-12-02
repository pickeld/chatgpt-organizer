import { ChevronLeft, ChevronRight } from "lucide-react";

import { Button } from "@/components/ui/button";
import { fmtCount } from "@/lib/format";

export function Pagination({ total, limit, offset, onOffset }: { total: number; limit: number; offset: number; onOffset: (o: number) => void }) {
  if (total <= limit && offset === 0) {
    return <p className="px-1 text-xs text-muted-foreground">{fmtCount(total)} total</p>;
  }
  const from = total === 0 ? 0 : offset + 1;
  const to = Math.min(total, offset + limit);
  return (
    <nav className="flex items-center justify-between gap-2" aria-label="Pagination">
      <p className="text-xs text-muted-foreground">
        <span className="tabular">
          {fmtCount(from)}–{fmtCount(to)}
        </span>{" "}
        of <span className="tabular">{fmtCount(total)}</span>
      </p>
      <div className="flex gap-1">
        <Button variant="outline" size="sm" disabled={offset === 0} onClick={() => onOffset(Math.max(0, offset - limit))} aria-label="Previous page">
          <ChevronLeft /> Prev
        </Button>
        <Button variant="outline" size="sm" disabled={offset + limit >= total} onClick={() => onOffset(offset + limit)} aria-label="Next page">
          Next <ChevronRight />
        </Button>
      </div>
    </nav>
  );
}
