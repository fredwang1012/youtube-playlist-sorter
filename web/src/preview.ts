// The Preview response, read per node: which of the tested videos pass, drop or wait there, and why.
import type { GraphDoc } from "./graphModel";

export interface TraceEntry {
  node: string;
  // "wait": a topic filter got no answer from the model, so a run would leave the video for later
  outcome: "pass" | "drop" | "file" | "wait";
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
  model_calls?: number; // videos this preview asked the model about; the answers are saved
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
  waiting: NodeVideo[]; // no answer from the model yet: neither filed nor dropped
}

export function nodeResult(preview: PreviewResponse, nodeId: string): NodeResult {
  const out: NodeResult = { passed: [], dropped: [], waiting: [] };
  const list = { pass: out.passed, file: out.passed, drop: out.dropped, wait: out.waiting };
  for (const video of preview.videos) {
    for (const t of video.trace) {
      if (t.node === nodeId) (list[t.outcome] ?? out.passed).push({ video, reason: t.reason });
    }
  }
  return out;
}

/** The rules without the canvas positions: equal keys mean a preview of one still holds for the other. */
export function rulesKey(doc: GraphDoc): string {
  return JSON.stringify({ ...doc, nodes: doc.nodes.map(({ ui: _ui, ...rest }) => rest) });
}
