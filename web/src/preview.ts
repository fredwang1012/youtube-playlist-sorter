// The Preview response, read per node: which of the tested videos pass or drop there, and why.
import type { GraphDoc } from "./graphModel";

export interface TraceEntry {
  node: string;
  outcome: "pass" | "drop" | "file";
  reason: string;
}

export interface PreviewVideo {
  id: string;
  title: string;
  published_at: string;
  duration_seconds: number;
  new: boolean; // no run has handled it yet
  trace: TraceEntry[];
}

export interface PreviewResponse {
  per_channel: number;
  channels: number;
  units: number;
  videos: PreviewVideo[];
  held: { id: string; title: string }[]; // premieres and live streams that have not aired
  notes: string[];
}

export interface NodeVideo {
  video: PreviewVideo;
  reason: string;
}

export interface NodeResult {
  passed: NodeVideo[]; // at a playlist: the videos that match its rules
  dropped: NodeVideo[];
}

export function nodeResult(preview: PreviewResponse, nodeId: string): NodeResult {
  const out: NodeResult = { passed: [], dropped: [] };
  for (const video of preview.videos) {
    for (const t of video.trace) {
      if (t.node === nodeId) (t.outcome === "drop" ? out.dropped : out.passed).push({ video, reason: t.reason });
    }
  }
  return out;
}

/** The rules without the canvas positions: equal keys mean a preview of one still holds for the other. */
export function rulesKey(doc: GraphDoc): string {
  return JSON.stringify({ ...doc, nodes: doc.nodes.map(({ ui: _ui, ...rest }) => rest) });
}
