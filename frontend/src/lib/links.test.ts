import { parseProjectUrl, safeChatgptLink, safeNext } from "./links";
import { validateThresholds } from "./settings";

const ID = "g-p-6a1f0c2e9b7d4e3fa1c2d3e4f5a6b7c8";

describe("parseProjectUrl", () => {
  it("extracts the project id from chatgpt.com project URLs", () => {
    expect(parseProjectUrl(`https://chatgpt.com/g/${ID}-finance/project`)).toBe(ID);
    expect(parseProjectUrl(`https://chatgpt.com/g/${ID}/project?tab=chats`)).toBe(ID);
    expect(parseProjectUrl(`  https://chatgpt.com/g/${ID.toUpperCase().replace("G-P-", "g-p-")}-x/project `)).toBe(ID);
  });

  it("rejects other URLs", () => {
    expect(parseProjectUrl("https://chatgpt.com/c/abc")).toBeNull();
    expect(parseProjectUrl("https://chatgpt.com/g/g-p-123/project")).toBeNull();
    expect(parseProjectUrl("not a url")).toBeNull();
  });
});

describe("safeNext", () => {
  it("only allows same-app paths", () => {
    expect(safeNext("/review?x=1")).toBe("/review?x=1");
    expect(safeNext(null)).toBe("/");
    expect(safeNext("https://evil.example")).toBe("/");
    expect(safeNext("//evil.example")).toBe("/");
    expect(safeNext("/\\evil.example")).toBe("/");
    expect(safeNext("/login?next=/")).toBe("/");
  });
});

describe("safeChatgptLink", () => {
  it("accepts chatgpt.com links only", () => {
    expect(safeChatgptLink("https://chatgpt.com/c/abc")).toBe("https://chatgpt.com/c/abc");
    expect(safeChatgptLink("javascript:alert(1)")).toBeNull();
    expect(safeChatgptLink("https://chatgpt.com.evil.example/c/abc")).toBeNull();
    expect(safeChatgptLink(null)).toBeNull();
  });
});

describe("validateThresholds", () => {
  const ok = { auto_move_threshold: "0.92", review_threshold: "0.7", minimum_candidate_margin: "0.15", interval_minutes: "60" };

  it("accepts valid values", () => {
    expect(validateThresholds(ok)).toEqual({});
  });

  it("never allows an auto-move threshold below the 0.90 hard minimum", () => {
    expect(validateThresholds({ ...ok, auto_move_threshold: "0.89" }).auto_move_threshold).toMatch(/hard minimum/);
    expect(validateThresholds({ ...ok, auto_move_threshold: "0.9" })).toEqual({});
  });

  it("checks ranges and ordering", () => {
    const e = validateThresholds({ auto_move_threshold: "abc", review_threshold: "0.95", minimum_candidate_margin: "2", interval_minutes: "1" });
    expect(Object.keys(e).sort()).toEqual(["auto_move_threshold", "interval_minutes", "minimum_candidate_margin"]);
    expect(validateThresholds({ ...ok, review_threshold: "0.95" }).review_threshold).toMatch(/below the auto-move/);
  });
});
