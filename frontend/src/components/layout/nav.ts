import {
  ClipboardCheck,
  FolderKanban,
  Gauge,
  GitCompareArrows,
  History,
  LayoutDashboard,
  ListChecks,
  type LucideIcon,
  MessagesSquare,
  PenLine,
  Settings,
  Upload,
} from "lucide-react";

import type { Stats } from "@/api/types";

export interface NavItem {
  to: string;
  label: string;
  icon: LucideIcon;
  /** Count shown next to the item (from /api/stats). */
  count?: (s: Stats) => number;
}

export const NAV_GROUPS: Array<{ label: string; items: NavItem[] }> = [
  {
    label: "Organize",
    items: [
      { to: "/", label: "Overview", icon: LayoutDashboard },
      { to: "/import", label: "Import", icon: Upload, count: (s) => s.projects_unnamed },
    ],
  },
  {
    label: "Understand",
    items: [
      { to: "/projects", label: "Projects", icon: FolderKanban },
      { to: "/conversations", label: "Conversations", icon: MessagesSquare },
      { to: "/overlaps", label: "Overlaps", icon: GitCompareArrows },
    ],
  },
  {
    label: "Decide",
    items: [
      { to: "/review", label: "Review queue", icon: ListChecks, count: (s) => s.review_open },
      { to: "/names", label: "Renames", icon: PenLine, count: (s) => s.rename_proposals },
      { to: "/plan", label: "Apply checklist", icon: ClipboardCheck, count: (s) => s.plan.pending },
    ],
  },
  {
    label: "Trust",
    items: [
      { to: "/history", label: "History", icon: History },
      { to: "/calibration", label: "Calibration", icon: Gauge },
      { to: "/settings", label: "Settings", icon: Settings },
    ],
  },
];
