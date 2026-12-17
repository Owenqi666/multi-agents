import type { Stage, Workspace } from '../api/types';
import { useWorkspacePending } from '../api/workspace';
import { requestFrom } from '../components/RoleModel';
import { tx } from '../i18n';
import { NextNote } from './common';

/** The split's original instruction survives even after every leaf has been claimed. */
export function StageNextNote({ stage, ws, home = false }: { stage: Stage | null; ws: Workspace | null; home?: boolean }) {
  const pending = useWorkspacePending();
  const fallback = home ? tx('打开阶段查看当前状态。') : undefined;
  const planned = stage?.planning.next_action;
  if (stage?.mode !== 'delegate' || (planned && planned.kind !== 'project_stage')) {
    const next = home && stage?.mode === 'direct' ? stage.implementation?.next_action ?? planned : planned;
    return <NextNote next={next} fallback={fallback} />;
  }

  const integration = stage.integration;
  if (integration?.integration_id) {
    // A retained receipt can outlive the evidence that supported delivery.
    const text = integration.evidence?.acceptance?.acceptance_id
      ? tx('打开集成查看接受收据。') : tx('打开集成查看当前状态。');
    return <span className="next-note">{text}</span>;
  }
  if (!integration && !pending && ws?.read_only === false && !stage.scratch_workspace_id && !stage.dispatch_error && stage.split_verified) {
    if (stage.can_integrate) return <span className="next-note">{tx('可以合并子卡，创建集成候选。')}</span>;
    const executor = stage.topology === 'two-tier' ? 'middle_executor' : 'leaf_executor';
    if (planned && !stage.leaf_dispatch_blocked && requestFrom(ws, executor) && requestFrom(ws, 'review')
      && stage.leaves.some((leaf) => !leaf.planning && !leaf.planning_run_id && !leaf.task_run_id
        && !leaf.candidate_verified && !leaf.blocked_reason && !leaf.unmet_dependencies.length)) {
      return <NextNote next={planned} />;
    }
  }
  return <NextNote next={null} fallback={fallback} />;
}
