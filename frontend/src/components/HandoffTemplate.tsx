import type { HandoffChoice, ImplementationAttempt } from '../api/types';
import { tx } from '../i18n';

const CHOICES: Record<HandoffChoice, string> = {
  auto: '自动选择', v1: 'v1 · 完整交接', v2: 'v2 · 短交接',
};

const REASONS: Record<string, string> = {
  explicit: '手动指定',
  legacy_direct: '沿用历史直接阶段的默认版本',
  auto_astra_v2: 'Astra 默认使用 v2 短交接',
  auto_opus_sonnet: '自动选择 v2：普通卡 Opus → Sonnet 已在两张卡上复现',
  auto_single_card_v2: '自动选择 v2：这条路线基于一张卡的对照结果暂定',
  auto_conservative: '自动采用保守版本',
  frozen_retry: '沿用首次实施版本',
  formal_rework: '正式返工模板',
};

export function handoffLabel(choice: HandoffChoice): string {
  return tx(CHOICES[choice] ?? choice);
}

export function handoffArgs(value?: HandoffChoice) {
  return value === undefined ? {} : { implementation_template: value };
}

export function HandoffPicker({ value, onChange, batch = false, inherit = false }: {
  value?: HandoffChoice; onChange: (choice?: HandoffChoice) => void; batch?: boolean; inherit?: boolean;
}) {
  return (
    <label>{batch ? tx('批量实施默认交接模板') : tx('实施交接模板')}
      <select className="field" value={value ?? (inherit ? '' : 'auto')} onChange={(event) => onChange(event.target.value as HandoffChoice || undefined)}>
        {inherit ? <option value="">{tx('单独实施时自动，批量实施时沿用批次选择')}</option> : null}
        {(['auto', 'v1', 'v2'] as const).map((choice) => <option key={choice} value={choice}>{handoffLabel(choice)}</option>)}
      </select>
    </label>
  );
}

export function HandoffEvidence({ request }: { request: ImplementationAttempt['request'] }) {
  const selection = request.template_selection;
  if (!request.prompt_template_version) return null;
  return <span className="row"><code>{request.prompt_template_version}</code>
    {selection ? <span className="stamp">{selection.request ? tx('请求 {0}', handoffLabel(selection.request)) + ' · ' : ''}
      {tx(REASONS[selection.reason] ?? selection.reason)}</span> : null}
  </span>;
}
