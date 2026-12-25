// Display helpers shared by the tabs.

export function duration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) return "";
  const s = Math.floor(seconds);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${sec}` : `${m}:${sec}`;
}

/** How long a run took; "" while it is unfinished and for rows from before the end time was recorded (end = start). */
export function took(startedAt: string, finishedAt: string | null | undefined): string {
  if (!finishedAt || finishedAt === startedAt) return "";
  const ms = Date.parse(finishedAt) - Date.parse(startedAt);
  if (Number.isNaN(ms) || ms < 0) return "";
  if (ms < 1000) return "under 1 s";
  const s = Math.round(ms / 1000);
  const parts = [s >= 60 && `${Math.floor(s / 60)} min`, s % 60 > 0 && `${s % 60} s`];
  return parts.filter(Boolean).join(" ");
}

export function relative(iso: string | null | undefined, now: number = Date.now()): string {
  if (!iso) return "";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "";
  const s = Math.max(0, Math.round((now - t) / 1000));
  if (s < 60) return "just now";
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ago`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ago`;
  const d = Math.floor(h / 24);
  if (d < 30) return `${d}d ago`;
  return new Date(t).toLocaleDateString();
}

export function clock(iso: string | null | undefined): string {
  if (!iso) return "";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "";
  return new Date(t).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

const THUMBNAIL_HOSTS = ["ytimg.com", "ggpht.com"];

/** The thumbnail URL when it is https on one of YouTube's image hosts (matching the CSP img-src), else null. */
export function safeThumbnail(url: string | null | undefined): string | null {
  if (!url) return null;
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  if (parsed.protocol !== "https:") return null;
  const host = parsed.hostname.toLowerCase();
  return THUMBNAIL_HOSTS.some((h) => host === h || host.endsWith(`.${h}`)) ? url : null;
}
