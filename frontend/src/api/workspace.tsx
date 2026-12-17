import { createContext, useContext, type ReactNode } from 'react';
import { api } from './client';
import { useRead } from './reads';
import type { Workspace } from './types';

function useWorkspaceRead(enabled = true) {
  return useRead<Workspace>('workspace', () => api.workspace(), { locking: false, enabled });
}

const WorkspaceContext = createContext<ReturnType<typeof useWorkspaceRead> | null>(null);

export function WorkspaceProvider({ children }: { children: ReactNode }) {
  const workspace = useWorkspaceRead();
  return <WorkspaceContext.Provider value={workspace}>{children}</WorkspaceContext.Provider>;
}

export function useWorkspace() {
  const shared = useContext(WorkspaceContext);
  const local = useWorkspaceRead(shared === null);
  return shared ?? local;
}

/** Only reuse the shell's workspace when offering advice. Never start a read for a hint. */
export function useSharedWorkspace() {
  return useContext(WorkspaceContext)?.data ?? null;
}

export function useArchiveMode() {
  return useContext(WorkspaceContext)?.data?.read_only === true;
}

export function useWorkspaceRepository() {
  return useContext(WorkspaceContext)?.data?.repository;
}

export function useWorkspaceWritesAllowed() {
  const workspace = useContext(WorkspaceContext);
  return workspace === null || workspace.data?.read_only === false;
}

/** Keep drafts mounted while the service rechecks a previously writable workspace. */
export function useWorkspacePending() {
  const workspace = useContext(WorkspaceContext);
  return workspace !== null && (workspace.loading || workspace.stale || !!workspace.error);
}
