import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import '../fonts';
import '../styles/tokens.css';
import '../styles/ui.css';
import './app.css';
import { setTransport } from '../api/client';
import { App } from './App';
import { replaceReplayPosition, replayPosition } from './router';

/** Mock mode needs no bridge: `pnpm mock`, or ?mock=<scenario> on the dev server. It only
 *  replays recorded samples and a fixed job timeline; it implements no business rules. */
async function start(): Promise<void> {
  if (import.meta.env.DEV) {
    const params = new URLSearchParams(window.location.search);
    const scenario = params.get('mock') ?? (import.meta.env.MODE === 'mock' ? 'accept' : null);
    if (scenario) {
      const { MockTransport } = await import('../mock/transport');
      const replay = new MockTransport(scenario, replayPosition(), replaceReplayPosition);
      setTransport(replay);
      // History may predate a judgement. Reopen that step with its own reads and jobs.
      window.addEventListener('popstate', () => {
        if (replayPosition() !== replay.demoPosition) window.location.reload();
      });
    }
  }
  createRoot(document.getElementById('root')!).render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
}

void start();
