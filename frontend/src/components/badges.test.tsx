import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/test/render";

import { ProvisionalBadge } from "./badges";

describe("ProvisionalBadge", () => {
  it("renders nothing for final, legacy and unclassified results", () => {
    renderWithProviders(
      <div data-testid="host">
        <ProvisionalBadge provisional={false} />
        <ProvisionalBadge provisional={undefined} />
        <ProvisionalBadge provisional={null} />
      </div>,
    );
    expect(screen.getByTestId("host")).toBeEmptyDOMElement();
  });

  it("uses theme colour tokens and no physical-direction spacing, so it holds in dark, light and right-to-left layouts", () => {
    renderWithProviders(
      <div dir="rtl" className="dark">
        <bdi dir="auto">שיחה חדשה</bdi>
        <ProvisionalBadge provisional />
      </div>,
    );
    const badge = screen.getByTestId("provisional-badge");
    expect(badge).toHaveTextContent("Provisional");
    expect(badge).toHaveClass("text-info", "bg-info/10", "border-dashed", "shrink-0");
    expect(badge.className).not.toMatch(/(^|\s)-?(ml|mr|pl|pr|left|right)-/);
    expect(badge.querySelector("svg")).toHaveAttribute("aria-hidden", "true");
  });
});
