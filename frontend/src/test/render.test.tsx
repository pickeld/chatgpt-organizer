import { screen } from "@testing-library/react";

import { Text } from "@/components/Text";

import { renderWithProviders } from "./render";

describe("RTL / bidi rendering", () => {
  it("renders user content with dir=auto and bidi isolation", () => {
    renderWithProviders(
      <p>
        Project: <Text value="משכנתא לדירה" /> (3)
      </p>,
    );
    const el = screen.getByText("משכנתא לדירה");
    expect(el.tagName).toBe("BDI");
    expect(el).toHaveAttribute("dir", "auto");
    expect(el).toHaveClass("user-text");
  });

  it("renders mixed Hebrew/English text untouched inside an isolated block", () => {
    renderWithProviders(<Text as="p" value="תעזור לי עם ה-budget החודשי" />);
    const el = screen.getByText("תעזור לי עם ה-budget החודשי");
    expect(el.tagName).toBe("P");
    expect(el).toHaveAttribute("dir", "auto");
  });

  it("shows a muted fallback for unknown values instead of an empty string", () => {
    renderWithProviders(<Text value={null} fallback="Unknown" />);
    expect(screen.getByText("Unknown")).toHaveClass("text-muted-foreground");
  });
});
