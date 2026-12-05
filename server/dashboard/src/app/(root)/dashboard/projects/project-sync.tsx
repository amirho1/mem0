"use client";

import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { getErrorMessage } from "@/lib/error-message";
import { api } from "@/utils/api";

export type SyncStatus = {
  status: "succeeded" | "failed";
  at: string;
  commit?: string;
  files?: number;
  assets?: number;
  skipped?: number;
  error?: string;
  code?: string;
};

type Job = {
  job_id: string;
  status: "queued" | "running" | "retrying" | "succeeded" | "failed";
  phase: "queued" | "discovering" | "indexing" | "finalizing" | "complete";
  progress: { completed?: number; total?: number };
  commit: string | null;
  error: string | null;
  retry_at: string | null;
  result: SyncStatus | null;
};

type Asset = {
  id: string;
  name: string;
  path: string;
  type: "image" | "font" | "design";
  mime_type: string;
  size: number;
  repository: string;
  commit: string;
  blob: string;
};

type Skipped = { path: string; reason: string };

const phaseLabels: Record<Job["phase"], string> = {
  queued: "Queued",
  discovering: "Checking repository files",
  indexing: "Indexing knowledge",
  finalizing: "Removing stale knowledge and saving assets",
  complete: "Synchronization completed",
};

function syncMessage(job: Job) {
  if (job.status === "retrying") {
    const time = job.retry_at && new Date(job.retry_at).toLocaleTimeString();
    return [job.error, time && `Retry scheduled for ${time}`]
      .filter(Boolean)
      .join(" · ");
  }
  const { completed, total } = job.progress;
  const count = total ? ` (${completed} of ${total})` : "";
  return `${phaseLabels[job.phase]}${count}`;
}

export function ProjectSync({
  path,
  canSync,
  lastSync,
  onActive,
  onFinished,
}: {
  path: string;
  canSync: boolean;
  lastSync: SyncStatus | null;
  onActive: (active: boolean) => void;
  onFinished: () => Promise<void>;
}) {
  const [job, setJob] = useState<Job | null>(null);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState("");
  const active = Boolean(
    job && ["queued", "running", "retrying"].includes(job.status),
  );
  const jobId = active ? job?.job_id : undefined;
  const displayedSync =
    job?.result &&
    (!lastSync || new Date(job.result.at) >= new Date(lastSync.at))
      ? job.result
      : lastSync;

  useEffect(() => {
    const request = new AbortController();
    void api
      .get<Job | null>(`${path}/sync`, { signal: request.signal })
      .then(({ data }) => setJob((current) => current ?? data))
      .catch((cause) => {
        if (!request.signal.aborted) setError(getErrorMessage(cause));
      });
    return () => request.abort();
  }, [path]);

  useEffect(() => onActive(active || starting), [active, starting, onActive]);

  useEffect(() => {
    if (!jobId) return;
    const request = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const { data } = await api.get<Job>(`${path}/sync/${jobId}`, {
          signal: request.signal,
        });
        if (request.signal.aborted) return;
        setError("");
        if (data.status === "succeeded" || data.status === "failed") {
          await onFinished();
          if (!request.signal.aborted) setJob(data);
          return;
        }
        setJob(data);
      } catch (cause) {
        if (request.signal.aborted) return;
        setError(getErrorMessage(cause));
      }
      timer = setTimeout(poll, 2000);
    }
    timer = setTimeout(poll, 1000);
    return () => {
      request.abort();
      clearTimeout(timer);
    };
  }, [jobId, onFinished, path]);

  async function start() {
    setStarting(true);
    setError("");
    try {
      const { data } = await api.post<Job>(`${path}/sync`);
      setJob(data);
    } catch (cause) {
      setError(getErrorMessage(cause));
    } finally {
      setStarting(false);
    }
  }

  return (
    <Card className="space-y-4 p-4 sm:p-5">
      <h2 className="font-semibold">Repository sync</h2>
      <div role="status" className="space-y-1 text-sm">
        {active && job ? (
          <p>
            {syncMessage(job)}
            {job.commit && (
              <>
                {" "}
                · <code>{job.commit.slice(0, 8)}</code>
              </>
            )}
          </p>
        ) : displayedSync?.status === "succeeded" ? (
          <>
            <p className="font-medium">Synchronization completed</p>
            <p>
              {displayedSync.files} knowledge{" "}
              {displayedSync.files === 1 ? "file" : "files"} indexed
              {displayedSync.assets !== undefined &&
                ` · ${displayedSync.assets} ${displayedSync.assets === 1 ? "asset" : "assets"} registered`}
              {displayedSync.skipped !== undefined &&
                ` · ${displayedSync.skipped} files skipped`}
            </p>
            <p className="text-onSurface-default-secondary">
              Commit <code>{displayedSync.commit?.slice(0, 8)}</code>
              {" · "}
              {new Date(displayedSync.at).toLocaleString()}
            </p>
          </>
        ) : displayedSync ? (
          <>
            <p className="font-medium text-destructive">
              Synchronization failed
            </p>
            <p className="text-destructive">
              {displayedSync.error || "Synchronization failed."}
            </p>
            <p className="text-onSurface-default-secondary">
              {displayedSync.commit && (
                <>
                  Last commit <code>{displayedSync.commit.slice(0, 8)}</code>
                  {" · "}
                </>
              )}
              {new Date(displayedSync.at).toLocaleString()}
            </p>
          </>
        ) : (
          <p className="text-onSurface-default-secondary">
            No sync recorded for these settings.
          </p>
        )}
      </div>
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      <Button
        variant="outline"
        disabled={starting || active || !canSync}
        onClick={() => void start()}
      >
        {starting ? "Queuing sync…" : "Sync saved repository"}
      </Button>
      <AssetCatalog
        key={displayedSync?.at ?? path}
        path={path}
        hasSkips={Boolean(displayedSync?.skipped)}
      />
    </Card>
  );
}

function AssetCatalog({ path, hasSkips }: { path: string; hasSkips: boolean }) {
  const [assets, setAssets] = useState<Asset[]>([]);
  const [preview, setPreview] = useState<Asset | null>(null);
  const [image, setImage] = useState("");
  const [error, setError] = useState("");
  const [download, setDownload] = useState("");
  const [skipped, setSkipped] = useState<Skipped[]>([]);
  const [more, setMore] = useState(true);
  const [loadingSkips, setLoadingSkips] = useState(false);

  useEffect(() => {
    const request = new AbortController();
    void api
      .get<{ assets: Asset[] }>(`${path}/assets`, { signal: request.signal })
      .then(({ data }) => setAssets(data.assets))
      .catch((cause) => {
        if (!request.signal.aborted) setError(getErrorMessage(cause));
      });
    return () => request.abort();
  }, [path]);

  useEffect(() => {
    if (!preview) return;
    const request = new AbortController();
    let url = "";
    void api
      .get<Blob>(`${path}/assets/${preview.id}`, {
        responseType: "blob",
        params: { preview: true },
        signal: request.signal,
      })
      .then(({ data }) => {
        if (request.signal.aborted) return;
        url = URL.createObjectURL(data);
        setImage(url);
      })
      .catch((cause) => {
        if (!request.signal.aborted) setError(getErrorMessage(cause));
      });
    return () => {
      request.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [path, preview]);

  async function saveAsset(asset: Asset) {
    setError("");
    setDownload(asset.id);
    try {
      const { data } = await api.get<Blob>(`${path}/assets/${asset.id}`, {
        responseType: "blob",
      });
      const url = URL.createObjectURL(data);
      const link = document.createElement("a");
      link.href = url;
      link.download = asset.name;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (cause) {
      setError(getErrorMessage(cause));
    } finally {
      setDownload("");
    }
  }

  async function loadSkipped() {
    setLoadingSkips(true);
    setError("");
    try {
      const { data } = await api.get<{ results: Skipped[]; has_more: boolean }>(
        `${path}/sync/skipped`,
        { params: { offset: skipped.length } },
      );
      setSkipped((current) => [...current, ...data.results]);
      setMore(data.has_more);
    } catch (cause) {
      setError(getErrorMessage(cause));
    } finally {
      setLoadingSkips(false);
    }
  }

  return (
    <div className="space-y-4 border-t border-memBorder-primary pt-4">
      <h3 className="font-semibold">Project assets</h3>
      {assets.length ? (
        <ul className="divide-y divide-memBorder-primary">
          {assets.map((asset) => (
            <li key={asset.id} className="space-y-2 py-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="min-w-0">
                  <p className="break-all text-sm font-medium">{asset.name}</p>
                  <p className="break-all text-xs text-onSurface-default-secondary">
                    {asset.path} ·{" "}
                    {Math.ceil(asset.size / 1024).toLocaleString()} KiB
                  </p>
                </div>
                <div className="flex gap-2">
                  {asset.type === "image" && (
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => {
                        setError("");
                        setImage("");
                        setPreview(asset);
                      }}
                    >
                      Preview
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={Boolean(download)}
                    onClick={() => void saveAsset(asset)}
                  >
                    {download === asset.id ? "Downloading…" : "Download"}
                  </Button>
                </div>
              </div>
              <details className="break-all text-xs text-onSurface-default-secondary">
                <summary className="cursor-pointer">File metadata</summary>
                <p>
                  {asset.type} · {asset.mime_type} ·{" "}
                  {asset.size.toLocaleString()} bytes
                </p>
                <p>
                  {asset.repository} · Commit <code>{asset.commit}</code>
                </p>
                <p>
                  Blob <code>{asset.blob}</code>
                </p>
              </details>
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-sm text-onSurface-default-secondary">
          No registered assets.
        </p>
      )}
      {(hasSkips || skipped.length > 0) && (
        <div className="space-y-2 text-sm">
          {skipped.length > 0 && (
            <ul className="space-y-1">
              {skipped.map((item) => (
                <li key={item.path} className="break-all">
                  <code>{item.path}</code> · {item.reason}
                </li>
              ))}
            </ul>
          )}
          {more && (
            <Button
              size="sm"
              variant="outline"
              disabled={loadingSkips}
              onClick={() => void loadSkipped()}
            >
              {loadingSkips
                ? "Loading…"
                : skipped.length
                  ? "Load more skipped files"
                  : "Show skipped files"}
            </Button>
          )}
        </div>
      )}
      {error && !preview && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      <Dialog
        open={Boolean(preview)}
        onOpenChange={(open) => {
          if (!open) {
            setPreview(null);
            setImage("");
            setError("");
          }
        }}
      >
        <DialogContent>
          <DialogTitle className="break-all">{preview?.name}</DialogTitle>
          {error ? (
            <p role="alert">{error}</p>
          ) : image ? (
            /* eslint-disable-next-line @next/next/no-img-element -- An authenticated, local blob URL. */
            <img
              className="mx-auto max-h-[60vh] max-w-full object-contain"
              src={image}
              alt={preview?.name}
            />
          ) : (
            <p role="status">Loading preview…</p>
          )}
        </DialogContent>
      </Dialog>
    </div>
  );
}
