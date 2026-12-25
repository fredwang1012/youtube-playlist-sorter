import { describe, expect, it } from "vitest";
import type { GraphDoc } from "./graphModel";
import { nodeResult, rulesKey, type PreviewResponse } from "./preview";

const video = (id: string, ...trace: [string, "pass" | "drop" | "file", string][]) => ({
  id, title: `title ${id}`, published_at: "2026-12-24T12:00:00+00:00", duration_seconds: 600, new: false,
  trace: trace.map(([node, outcome, reason]) => ({ node, outcome, reason })),
});

const preview: PreviewResponse = {
  per_channel: 10, channels: 1, units: 3, held: [], notes: [],
  videos: [
    video("a", ["src", "pass", "channel"], ["kw", "pass", "include term 'x' in title"], ["pl", "file", "filed"]),
    video("b", ["src", "pass", "channel"], ["kw", "drop", "no include term matched"]),
  ],
};

describe("preview", () => {
  it("lists what passes and drops at a node, with the reason", () => {
    const kw = nodeResult(preview, "kw");
    expect(kw.passed.map((r) => [r.video.id, r.reason])).toEqual([["a", "include term 'x' in title"]]);
    expect(kw.dropped.map((r) => [r.video.id, r.reason])).toEqual([["b", "no include term matched"]]);
  });

  it("counts a filed video as passing at its playlist, and nothing at an unreached node", () => {
    expect(nodeResult(preview, "pl").passed.map((r) => r.video.id)).toEqual(["a"]);
    expect(nodeResult(preview, "new_node")).toEqual({ passed: [], dropped: [] });
  });

  it("keeps the rules key when a node only moves, and changes it when a rule changes", () => {
    const doc = (x: number, include: string[]): GraphDoc => ({
      version: 1, settings: { multi_match: "all" }, edges: [],
      nodes: [{ id: "kw", type: "filter.keyword", params: { include }, ui: { x, y: 0 } }],
    });
    expect(rulesKey(doc(0, ["a"]))).toBe(rulesKey(doc(50, ["a"])));
    expect(rulesKey(doc(0, ["a"]))).not.toBe(rulesKey(doc(0, ["b"])));
  });
});
