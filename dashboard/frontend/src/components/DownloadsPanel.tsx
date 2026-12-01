import { useState } from "react";
import type { VideoEntry } from "../types";
import { fetchDownloadUrl } from "../api";

interface DownloadsPanelProps {
  video: VideoEntry;
}

// Labels for the files written by the MixAudioTracks step.
const LABELS: Record<string, string> = {
  "ad-script.vtt": "AD script (WebVTT)",
  "ad-script.dapt.ttml": "AD script (TTML2 DAPT)",
  "ad-stem.wav": "AD-only audio stem (WAV)",
  "mix-r128.wav": "Mixed audio, EBU R128 (WAV)",
  "manifest.json": "Manifest and loudness report (JSON)",
};

const ORDER = Object.keys(LABELS);

function formatSize(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  if (bytes >= 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${bytes} B`;
}

function DownloadsPanel({ video }: DownloadsPanelProps) {
  const [error, setError] = useState<string | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);

  const files = [
    { key: video.key, filename: video.filename, size_bytes: video.size_bytes, label: "Mixed video (MP4)" },
    ...[...(video.deliverables ?? [])]
      .sort((a, b) => {
        const ia = ORDER.indexOf(a.filename);
        const ib = ORDER.indexOf(b.filename);
        return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
      })
      .map((d) => ({ ...d, label: LABELS[d.filename] ?? d.filename })),
  ];

  const handleDownload = async (key: string) => {
    setError(null);
    setBusyKey(key);
    try {
      const url = await fetchDownloadUrl(key);
      const link = document.createElement("a");
      link.href = url;
      link.rel = "noopener";
      document.body.appendChild(link);
      link.click();
      link.remove();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Download failed");
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <div
      className="flex flex-col gap-2 p-3 bg-[var(--surface-container-low)] rounded-[var(--radius-lg)]"
      role="region"
      aria-label="Downloads"
    >
      <h2 className="font-semibold text-sm text-[var(--on-surface)]">Downloads</h2>
      <ul className="flex flex-wrap gap-2">
        {files.map((f) => (
          <li key={f.key}>
            <button
              type="button"
              onClick={() => void handleDownload(f.key)}
              disabled={busyKey === f.key}
              className="px-3 py-1.5 rounded-[var(--radius-md)] text-[13px] bg-[var(--surface-container-highest)] text-[var(--on-surface)] hover:brightness-110 disabled:opacity-60"
              title={f.filename}
            >
              {f.label}
              <span className="ml-1.5 text-[var(--on-surface-muted)]">
                {formatSize(f.size_bytes)}
              </span>
            </button>
          </li>
        ))}
      </ul>
      {(video.deliverables ?? []).length === 0 && (
        <p className="text-xs text-[var(--on-surface-muted)]">
          This run predates the AD script, stem and R128 deliverables; only the
          mixed video is available.
        </p>
      )}
      {error && <p className="text-xs text-[var(--error)]">{error}</p>}
    </div>
  );
}

export default DownloadsPanel;
