"use client";

import { FormEvent, useState } from "react";
import { Card } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import DeleteConfirmationModal from "@/components/ui/delete-confirmation-modal";
import { toast } from "@/components/ui/use-toast";
import { EmptyState } from "@/components/self-hosted/empty-state";
import { useApiQuery } from "@/hooks/use-api-query";
import { getErrorMessage } from "@/lib/error-message";
import { api } from "@/utils/api";
import { ProjectMemories } from "./project-memories";

type SyncStatus = {
  status: "succeeded" | "failed";
  at: string;
  commit?: string;
  files?: number;
  error?: string;
};

type Project = {
  id: string;
  name: string;
  description: string;
  instructions: string;
  repository: string;
  branch: string;
  paths: string[];
  last_sync: SyncStatus | null;
  memory_count: number;
};

export default function ProjectsPage() {
  const {
    data: projects,
    isLoading,
    error,
    refetch,
  } = useApiQuery<Project[]>(async () => (await api.get("/projects")).data);
  const [selectedId, setSelectedId] = useState("");
  const [creating, setCreating] = useState(false);
  const [busy, setBusy] = useState(false);
  const [createError, setCreateError] = useState("");
  const selected =
    projects?.find((project) => project.id === selectedId) ?? projects?.[0];

  async function createProject(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    setBusy(true);
    setCreateError("");
    try {
      const { data } = await api.post<Project>("/projects", {
        name: fields.get("name"),
        description: fields.get("description"),
        id: fields.get("id") || null,
      });
      setSelectedId(data.id);
      setCreating(false);
      await refetch();
      toast({ title: "Project created", variant: "success" });
    } catch (error) {
      setCreateError(getErrorMessage(error));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-5">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="font-fustat text-xl font-semibold">Projects</h1>
        <Button
          onClick={() => {
            setCreateError("");
            setCreating(true);
          }}
        >
          New project
        </Button>
      </header>

      {error && (
        <p role="alert" className="text-sm">
          {error}{" "}
          <Button variant="link" onClick={refetch}>
            Retry
          </Button>
        </p>
      )}
      {isLoading && !projects && <p role="status">Loading projects…</p>}
      {!isLoading && !error && !selected && (
        <EmptyState
          title="No projects yet"
          description="Create a project to organize its memories, instructions, and GitHub documentation."
        />
      )}
      {selected && (
        <>
          <Select value={selected.id} onValueChange={setSelectedId}>
            <SelectTrigger
              aria-label="Switch project"
              className="w-full max-w-sm"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {projects?.map((project) => (
                <SelectItem key={project.id} value={project.id}>
                  {project.name} · {project.memory_count}{" "}
                  {project.memory_count === 1 ? "memory" : "memories"}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          {selected.description && (
            <p className="max-w-3xl whitespace-pre-wrap text-sm text-onSurface-default-secondary">
              {selected.description}
            </p>
          )}
          <ProjectPanel
            key={selected.id}
            project={selected}
            refresh={refetch}
          />
        </>
      )}

      <Dialog
        open={creating}
        onOpenChange={(open) => {
          if (!busy) setCreating(open);
        }}
      >
        <DialogContent>
          <DialogTitle>New project</DialogTitle>
          <DialogDescription>
            Give the project a name. Enter an existing Mem0 scope ID to include
            its memories.
          </DialogDescription>
          <form onSubmit={createProject} className="space-y-4">
            <fieldset disabled={busy} className="space-y-4">
              <div className="space-y-1">
                <Label htmlFor="create-name">Name</Label>
                <Input id="create-name" name="name" required maxLength={100} />
              </div>
              <div className="space-y-1">
                <Label htmlFor="create-description">
                  Description (optional)
                </Label>
                <Textarea
                  id="create-description"
                  name="description"
                  rows={2}
                  maxLength={2000}
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="create-id">
                  Existing project ID (optional)
                </Label>
                <Input
                  id="create-id"
                  name="id"
                  placeholder="default"
                  pattern={"[a-z0-9][a-z0-9_\\-]{0,47}"}
                  maxLength={48}
                />
              </div>
              {createError && (
                <p role="alert" className="text-sm text-destructive">
                  {createError}
                </p>
              )}
              <Button type="submit">
                {busy ? "Creating…" : "Create project"}
              </Button>
            </fieldset>
          </form>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function ProjectPanel({
  project,
  refresh,
}: {
  project: Project;
  refresh: () => Promise<void>;
}) {
  const path = `/projects/${project.id}`;
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [confirm, setConfirm] = useState<"keep" | "purge" | null>(null);
  const [memoryVersion, setMemoryVersion] = useState(0);

  async function run(action: string, operation: () => Promise<void>) {
    setError("");
    setBusy(action);
    try {
      await operation();
      await refresh();
    } catch (error) {
      setError(getErrorMessage(error));
    } finally {
      setBusy("");
    }
  }

  function saveSettings(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    void run("save", async () => {
      await api.put(path, {
        name: fields.get("name"),
        description: fields.get("description"),
        instructions: fields.get("instructions"),
        repository: fields.get("repository"),
        branch: fields.get("branch"),
        paths: String(fields.get("paths"))
          .split("\n")
          .map((line) => line.trim())
          .filter(Boolean),
      });
      toast({ title: "Project saved", variant: "success" });
    });
  }

  function sync() {
    void run("sync", async () => {
      const { data } = await api.post<SyncStatus>(`${path}/sync`);
      setMemoryVersion((version) => version + 1);
      if (data.status === "succeeded")
        toast({ title: "GitHub sync completed", variant: "success" });
    });
  }

  function deleteProject() {
    const purge = confirm === "purge";
    setConfirm(null);
    void run("delete", async () => {
      await api.delete(path, { params: { delete_memories: purge } });
      toast({
        title: purge ? "Project and memories deleted" : "Project deleted",
        variant: "success",
      });
    });
  }

  return (
    <Tabs defaultValue="memories" className="space-y-4">
      <TabsList>
        <TabsTrigger value="memories">Memories</TabsTrigger>
        <TabsTrigger value="settings">Project settings</TabsTrigger>
      </TabsList>
      <TabsContent value="memories">
        <ProjectMemories key={memoryVersion} path={path} refresh={refresh} />
      </TabsContent>
      <TabsContent value="settings" className="max-w-3xl space-y-4">
        <Card className="p-4 sm:p-5">
          <form onSubmit={saveSettings}>
            <fieldset disabled={Boolean(busy)} className="space-y-4">
              <div className="space-y-1">
                <Label htmlFor="project-name">Name</Label>
                <Input
                  id="project-name"
                  name="name"
                  defaultValue={project.name}
                  required
                  maxLength={100}
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="project-description">Description</Label>
                <Textarea
                  id="project-description"
                  name="description"
                  defaultValue={project.description}
                  maxLength={2000}
                  rows={2}
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="project-instructions">
                  Instructions (Markdown)
                </Label>
                <Textarea
                  id="project-instructions"
                  name="instructions"
                  defaultValue={project.instructions}
                  maxLength={32768}
                  rows={8}
                  className="font-mono"
                />
              </div>
              <div className="space-y-3 border-t border-memBorder-primary pt-4">
                <h2 className="font-semibold">GitHub repository</h2>
                <div className="grid gap-3 sm:grid-cols-2">
                  <div className="space-y-1">
                    <Label htmlFor="project-repo">Repository</Label>
                    <Input
                      id="project-repo"
                      name="repository"
                      defaultValue={project.repository}
                      placeholder="owner/repository"
                      maxLength={140}
                    />
                  </div>
                  <div className="space-y-1">
                    <Label htmlFor="project-branch">Branch</Label>
                    <Input
                      id="project-branch"
                      name="branch"
                      defaultValue={project.branch}
                      placeholder="main"
                      maxLength={200}
                    />
                  </div>
                </div>
                <div className="space-y-1">
                  <Label htmlFor="project-paths">Files and directories</Label>
                  <Textarea
                    id="project-paths"
                    name="paths"
                    defaultValue={project.paths.join("\n")}
                    placeholder={"README.md\ndocs"}
                    rows={3}
                  />
                  <p className="text-xs text-onSurface-default-secondary">
                    Enter one repository-relative path per line. Private
                    repositories use credentials configured on the server.
                  </p>
                </div>
              </div>
              <Button type="submit">
                {busy === "save" ? "Saving…" : "Save project"}
              </Button>
            </fieldset>
          </form>
        </Card>
        <Card className="space-y-3 p-4 sm:p-5">
          <h2 className="font-semibold">Repository sync</h2>
          <p role="status" className="text-sm text-onSurface-default-secondary">
            {project.last_sync
              ? `${project.last_sync.status === "succeeded" ? `Synced ${project.last_sync.files} files at commit ${project.last_sync.commit?.slice(0, 8)}` : project.last_sync.error} · ${new Date(project.last_sync.at).toLocaleString()}`
              : "No sync recorded for these settings."}
          </p>
          <Button
            variant="outline"
            type="button"
            onClick={sync}
            disabled={Boolean(busy) || !project.repository}
          >
            {busy === "sync" ? "Syncing…" : "Sync saved repository"}
          </Button>
        </Card>
        <Card className="space-y-3 p-4 sm:p-5">
          <h2 className="font-semibold">Delete project</h2>
          <div className="flex flex-wrap gap-2">
            <Button
              variant="outline"
              onClick={() => setConfirm("keep")}
              disabled={Boolean(busy)}
            >
              Delete project only
            </Button>
            <Button
              variant="destructive"
              onClick={() => setConfirm("purge")}
              disabled={Boolean(busy)}
            >
              Delete project and memories
            </Button>
          </div>
          <p className="text-xs text-onSurface-default-secondary">
            Project ID <code>{project.id}</code>
          </p>
        </Card>
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
        <DeleteConfirmationModal
          isOpen={Boolean(confirm)}
          onClose={() => setConfirm(null)}
          onConfirm={deleteProject}
          title={
            confirm === "purge"
              ? "Permanently delete project and memories?"
              : "Delete project and keep its memories?"
          }
          description={
            confirm === "purge"
              ? "This deletes the project settings and permanently removes its stored memories, including linked scopes and imported copies."
              : "This deletes the project settings. You can reconnect the retained memories by creating a project with the same project ID."
          }
          itemName={project.name}
        />
      </TabsContent>
    </Tabs>
  );
}
