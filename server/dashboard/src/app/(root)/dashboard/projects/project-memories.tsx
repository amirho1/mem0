"use client";

import { FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import DeleteConfirmationModal from "@/components/ui/delete-confirmation-modal";
import { DataTable } from "@/components/shared/data-table";
import { TableSkeleton } from "@/components/shared/table-skeleton";
import { EmptyState } from "@/components/self-hosted/empty-state";
import { toast } from "@/components/ui/use-toast";
import { useApiQuery } from "@/hooks/use-api-query";
import { getErrorMessage } from "@/lib/error-message";
import { Memory } from "@/types/api";
import { api } from "@/utils/api";

type GitSource = {
  repository: string;
  branch: string;
  path: string;
  commit: string;
};

type ProjectMemory = Memory & {
  metadata?: Record<string, unknown> & { git_source?: GitSource };
  score?: number;
};

export function ProjectMemories({
  path,
  refresh,
}: {
  path: string;
  refresh: () => Promise<void>;
}) {
  const [offset, setOffset] = useState(0);
  const [query, setQuery] = useState("");
  const [draftQuery, setDraftQuery] = useState("");
  const [version, setVersion] = useState(0);
  const [adding, setAdding] = useState(false);

  function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setOffset(0);
    setQuery(draftQuery.trim());
    setVersion((value) => value + 1);
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap gap-2">
        <form className="flex min-w-0 flex-wrap gap-2" onSubmit={search}>
          <Input
            aria-label="Search project memories"
            placeholder="Search project memories"
            value={draftQuery}
            onChange={(event) => setDraftQuery(event.target.value)}
            maxLength={2048}
            className="w-full sm:w-64"
          />
          <Button variant="outline" type="submit">
            Search
          </Button>
          {query && (
            <Button
              variant="ghost"
              type="button"
              onClick={() => {
                setOffset(0);
                setDraftQuery("");
                setQuery("");
              }}
            >
              Clear search
            </Button>
          )}
        </form>
        <Button onClick={() => setAdding(true)}>Add memory</Button>
      </div>
      <MemoryResults
        key={JSON.stringify([query, offset, version])}
        path={path}
        offset={offset}
        query={query}
        setOffset={setOffset}
        refresh={refresh}
      />
      {adding && (
        <MemoryDialog
          path={path}
          close={() => setAdding(false)}
          saved={async () => {
            setOffset(0);
            setQuery("");
            setDraftQuery("");
            setVersion((value) => value + 1);
            await refresh();
          }}
        />
      )}
    </div>
  );
}

function MemoryResults({
  path,
  query,
  offset,
  setOffset,
  refresh,
}: {
  path: string;
  query: string;
  offset: number;
  setOffset: (offset: number) => void;
  refresh: () => Promise<void>;
}) {
  const [selected, setSelected] = useState<ProjectMemory>();
  const { data, isLoading, error, refetch } = useApiQuery<{
    results: ProjectMemory[];
    has_more?: boolean;
  }>(async () =>
    query
      ? (await api.post(`${path}/search`, { query })).data
      : (await api.get(`${path}/memories`, { params: { offset } })).data,
  );

  return (
    <>
      {isLoading ? (
        <TableSkeleton rows={5} columns={2} />
      ) : error ? (
        <p role="alert" className="text-sm">
          {error}{" "}
          <Button variant="link" onClick={refetch}>
            Retry
          </Button>
        </p>
      ) : data?.results.length ? (
        <Card className="overflow-hidden border-memBorder-primary">
          <DataTable<ProjectMemory>
            data={data.results}
            getRowKey={(row) => row.id}
            columns={[
              {
                key: "memory",
                label: "Memory",
                width: 400,
                render: (_, row) => (
                  <button
                    type="button"
                    onClick={() => setSelected(row)}
                    className="line-clamp-2 w-full text-left hover:underline"
                  >
                    {row.memory}
                  </button>
                ),
              },
              {
                key: "metadata",
                label: "Source",
                width: 160,
                render: (_, row) => (
                  <span className="block truncate">
                    {row.metadata?.git_source
                      ? row.metadata.git_source.path
                      : row.user_id || "Dashboard"}
                  </span>
                ),
              },
            ]}
          />
        </Card>
      ) : (
        <EmptyState
          title={query ? "No matching memories" : "No memories yet"}
          description={
            query
              ? "Try a different search."
              : "Add a memory or sync documentation from GitHub."
          }
        />
      )}

      {!query && (offset > 0 || data?.has_more) && (
        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            disabled={!offset || isLoading}
            onClick={() => setOffset(offset - 20)}
          >
            Previous
          </Button>
          <span className="text-sm">Page {offset / 20 + 1}</span>
          <Button
            variant="outline"
            disabled={!data?.has_more || isLoading}
            onClick={() => setOffset(offset + 20)}
          >
            Next
          </Button>
        </div>
      )}

      {selected && (
        <MemoryDialog
          path={path}
          memory={selected}
          close={() => setSelected(undefined)}
          saved={async () => {
            await Promise.all([refetch(), refresh()]);
          }}
        />
      )}
    </>
  );
}

function MemoryDialog({
  path,
  memory,
  close,
  saved,
}: {
  path: string;
  memory?: ProjectMemory;
  close: () => void;
  saved: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [error, setError] = useState("");
  const source = memory?.metadata?.git_source;
  const memoryPath = `${path}/memories`;
  const sourceUrl =
    source &&
    `https://github.com/${source.repository}/blob/${source.commit}/${source.path.split("/").map(encodeURIComponent).join("/")}`;

  async function mutate(remove: boolean, text?: FormDataEntryValue | null) {
    setBusy(true);
    setError("");
    try {
      if (remove) await api.delete(`${memoryPath}/${memory!.id}`);
      else if (memory) await api.put(`${memoryPath}/${memory.id}`, { text });
      else await api.post(memoryPath, { text });
      toast({
        title: remove ? "Memory deleted" : "Memory saved",
        variant: "success",
      });
      close();
      await saved();
    } catch (error) {
      setError(getErrorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <Dialog
        open={!confirm}
        onOpenChange={(open) => {
          if (!open && !busy) close();
        }}
      >
        <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-2xl">
          <DialogTitle>
            {source ? "GitHub memory" : memory ? "Edit memory" : "Add memory"}
          </DialogTitle>
          <DialogDescription>
            {source
              ? "Edit the source in GitHub and sync the project to update this memory."
              : "Mem0 stores the text as entered."}
          </DialogDescription>
          <form
            className="space-y-4"
            onSubmit={(event) => {
              event.preventDefault();
              void mutate(false, new FormData(event.currentTarget).get("text"));
            }}
          >
            <div className="space-y-1">
              <Label htmlFor="project-memory-text">Memory</Label>
              <Textarea
                id="project-memory-text"
                name="text"
                defaultValue={memory?.memory}
                readOnly={Boolean(source)}
                disabled={busy}
                required
                maxLength={16384}
                rows={7}
              />
            </div>
            {source && sourceUrl && (
              <a
                href={sourceUrl}
                target="_blank"
                rel="noreferrer"
                className="block break-all text-sm underline"
              >
                {source.path} · {source.commit.slice(0, 8)}
              </a>
            )}
            {memory && (
              <details className="space-y-2 text-sm">
                <summary className="cursor-pointer">Metadata</summary>
                <pre className="max-h-48 overflow-auto whitespace-pre-wrap break-all rounded bg-surface-default-secondary p-3">
                  {JSON.stringify(
                    {
                      id: memory.id,
                      created_at: memory.created_at,
                      updated_at: memory.updated_at,
                      user_id: memory.user_id,
                      agent_id: memory.agent_id,
                      score: memory.score,
                      ...Object.fromEntries(
                        Object.entries(memory.metadata ?? {}).filter(
                          ([key]) => key !== "text_lemmatized",
                        ),
                      ),
                    },
                    null,
                    2,
                  )}
                </pre>
              </details>
            )}
            {error && (
              <p role="alert" className="text-sm text-destructive">
                {error}
              </p>
            )}
            {!source && (
              <div className="flex flex-wrap gap-2">
                <Button type="submit" disabled={busy}>
                  {busy ? "Saving…" : "Save memory"}
                </Button>
                {memory && (
                  <Button
                    type="button"
                    variant="destructive"
                    disabled={busy}
                    onClick={() => setConfirm(true)}
                  >
                    Delete memory
                  </Button>
                )}
              </div>
            )}
          </form>
        </DialogContent>
      </Dialog>
      {confirm && (
        <DeleteConfirmationModal
          isOpen
          onClose={() => setConfirm(false)}
          onConfirm={() => {
            setConfirm(false);
            void mutate(true);
          }}
          title="Permanently delete memory?"
          description="This removes the memory from the project and Mem0 search."
          itemName="DELETE"
        />
      )}
    </>
  );
}
