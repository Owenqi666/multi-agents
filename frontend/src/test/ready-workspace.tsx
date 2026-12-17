import type { ReactElement } from 'react';
import { render } from '@testing-library/react';
import { useWorkspace, WorkspaceProvider } from '../api/workspace';

function ReadyWorkspace() {
  const { data, loading, stale, error } = useWorkspace();
  return data?.read_only === false && !loading && !stale && !error
    ? <span data-testid="workspace-ready" /> : null;
}

// Navigate within a mounted workspace. Wait only for its read, never for any
// content or action on the page whose first presentation is under test.
export async function renderWithReadyWorkspace(page: ReactElement) {
  const view = render(<ReadyWorkspace />, { wrapper: WorkspaceProvider });
  await view.findByTestId('workspace-ready');
  view.rerender(page);
}
