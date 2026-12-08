import { useEffect, useMemo } from 'react';
import type { Candidate, RoleRequest, Workspace } from '../api/types';
import { tx } from '../i18n';

/** Families the web offers at all; Luna and Haiku never appear even if a catalog lists them. */
export const ALLOWED_FAMILIES = new Set(['Astra', 'Sol', 'Terra', 'Fable', 'Opus', 'Sonnet']);
const PROVIDER_EFFORTS: Record<string, string[]> = {
  codex: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'],
  claude: ['low', 'medium', 'high', 'xhigh', 'max'],
};

export type RoleId = 'advisor' | 'planner' | 'stage_lead' | 'stage_splitter' | 'top_level_splitter' | 'leaf_executor' | 'middle_executor' | 'implementation' | 'fallback' | 'review';

export interface PickerChoice {
  model: string;
  effort: string;
}

/** The reported catalog determines each role. Callers can narrow families and exclude the card author. */
export function candidatesFor(ws: Workspace | null, role: RoleId, only?: string[], exclude?: string | null): Candidate[] {
  const roles = ws?.presets.roles;
  let list = roles?.find((x) => x.id === role)?.candidates;
  // Older catalogs supported Sol splitting and Terra/Sonnet execution.
  if (!list && role === 'stage_splitter') list = candidatesFor(ws, 'stage_lead', ['Sol']);
  if (!list && role === 'leaf_executor') list = candidatesFor(ws, 'implementation', ['Terra', 'Sonnet']);
  return (list ?? []).filter((c) =>
    ALLOWED_FAMILIES.has(c.family) && (!only || only.includes(c.family)) && c.model !== exclude);
}

export function effortsFor(c: Candidate | undefined): string[] {
  if (!c) return [];
  const accepted = PROVIDER_EFFORTS[c.provider === 'claude-code' ? 'claude' : c.provider] ?? [];
  return c.efforts == null ? accepted : c.efforts.filter((effort) => accepted.includes(effort));
}

function preferredEffort(efforts: string[], previous?: string): string {
  if (previous && efforts.includes(previous)) return previous;
  return efforts.includes('high') ? 'high' : efforts[0] ?? '';
}

/** The request the action expects. Implementation, fallback and leaf executors use the
 *  dispatch provider name claude-code; the others use claude. */
export function toRequest(c: Candidate, effort: string, role: RoleId): RoleRequest {
  const dispatch = role === 'implementation' || role === 'fallback' || role === 'leaf_executor' || role === 'middle_executor';
  const provider = dispatch && c.provider === 'claude' ? 'claude-code' : c.provider;
  return { provider, model: c.model, effort };
}

export function ModelPicker({ ws, role, value, onChange, only, exclude, label }: {
  ws: Workspace | null;
  role: RoleId;
  value: PickerChoice | null;
  onChange: (v: PickerChoice | null) => void;
  only?: string[];
  exclude?: string | null;
  label: string;
}) {
  const list = useMemo(() => candidatesFor(ws, role, only, exclude), [ws, role, only, exclude]);
  const current = list.find((c) => c.model === value?.model);
  const efforts = useMemo(() => effortsFor(current), [current]);

  useEffect(() => {
    if (!list.length) { if (value) onChange(null); return; }
    if (!current) {
      const c = list[0]!;
      onChange({ model: c.model, effort: preferredEffort(effortsFor(c)) });
    } else if (value) {
      const effort = preferredEffort(efforts, value.effort);
      if (effort !== value.effort) onChange({ model: current.model, effort });
    }
  }, [list, current, efforts, value, onChange]);

  if (!list.length) {
    return <div className="picker empty-picker"><span className="picker-label">{label}</span><span className="action-why">{tx('没有可选的模型。Codex 的候选要先检查一次环境才会出现。')}</span></div>;
  }
  return (
    <div className="picker">
      <label className="picker-label">{label}</label>
      <select aria-label={tx('{0}：模型', label)} value={value?.model ?? ''} onChange={(e) => {
        const c = list.find((x) => x.model === e.target.value);
        if (c) onChange({ model: c.model, effort: preferredEffort(effortsFor(c), value?.effort) });
      }}>
        {list.map((c) => <option key={c.model} value={c.model}>{c.family} · {c.model}</option>)}
      </select>
      <select aria-label={tx('{0}：档位', label)} value={value?.effort ?? ''} disabled={!efforts.length} onChange={(e) => value && onChange({ model: value.model, effort: e.target.value })}>
        {!efforts.length && <option value="">{tx('没有可选的推理档位')}</option>}
        {efforts.map((e) => <option key={e} value={e}>{e}</option>)}
      </select>
    </div>
  );
}

export function requestFrom(ws: Workspace | null, role: RoleId, v: PickerChoice | null): RoleRequest | null {
  if (!v) return null;
  const c = candidatesFor(ws, role).find((x) => x.model === v.model);
  return c && effortsFor(c).includes(v.effort) ? toRequest(c, v.effort, role) : null;
}
