import { demoScenario } from '../api/client';
import type { RoleRequest, Workspace } from '../api/types';
import { useJobs } from '../api/jobs';
import { ActionButton } from './Action';
import { tx } from '../i18n';

export type RoleId = 'advisor' | 'planner' | 'stage_lead' | 'stage_splitter' | 'top_level_splitter' | 'leaf_executor' | 'middle_executor' | 'implementation' | 'fallback' | 'review';

/** Derive each request from the current role catalog. A stale workspace cannot
 * substitute a different model, provider or effort for a missing capability. */
export function requestFrom(ws: Workspace | null, role: RoleId): RoleRequest | null {
  const candidates = ws?.presets.roles.find((item) => item.id === role)?.candidates;
  const candidate = candidates?.find((item) => item.provider === 'codex'
    && item.model === 'gpt-6.3-astra' && item.efforts?.includes('ultra'));
  if (candidate) return { provider: candidate.provider, model: candidate.model, effort: 'ultra' };
  // Recorded demos replay historical actions entirely in the browser.
  const recorded = demoScenario() ? candidates?.[0] : null;
  if (recorded?.efforts?.length) {
    const { provider, model, efforts } = recorded;
    return { provider, model, effort: efforts[0]! };
  }
  return null;
}

/** Label requests separately from the runtime evidence shown after a job. */
export function RoleModel({ request, label }: { request: RoleRequest | null; label: string }) {
  return (
    <div className="picker" role="group" aria-label={label}>
      <span className="picker-label">{label}</span>
      {request
        ? <span className="stamp">{tx('请求')} <code>{request.model}</code> · {request.effort}</span>
        : <span className="action-why">{tx('未确认')}</span>}
    </div>
  );
}

/** Codex candidates appear only after a successful environment check; offer it, never run it
 *  on page load. */
export function EnvironmentHint({ ws }: { ws: Workspace | null }) {
  // A check that has not ended, started here or found again after a reload, holds its button:
  // the service takes one check per provider at a time.
  const { environment } = useJobs();
  if (!ws || ws.read_only) return null;
  if (requestFrom(ws, 'advisor')) return null;
  return (
    <div className="hint">
      <p>{tx('工作流需要 Codex 支持 GPT-6.3 Astra 的 ultra 档位。')}</p>
      <span className="row">
        <ActionButton action="environment.refresh" args={() => ({ provider: 'codex' })} label={tx('检查 {0} 环境', 'Codex')}
          disabled={!!environment.codex} reason={tx('正在检查 {0} 环境…', 'Codex')} />
      </span>
    </div>
  );
}
