// Display only. Execution, verification, a reviewer's opinion and permission to accept
// are separate facts. The bridge determines which actions are available.
import { commitOf, type DelegateStage, type IntegrationRecord, type ReviewRound, type TaskView } from '../api/types';
import { ASSESSMENT_LABEL } from '../app/labels';
import { tx } from '../i18n';

/** The bridge verifies the frozen package independently of the original leaf directories. */
export function scratchAcceptance(stage: DelegateStage): string | null {
  const hash = stage.scratch_acceptance_sha256;
  return stage.scratch_workspace_id === stage.stage_run_id && !stage.scratch_acceptance_problem
    && typeof hash === 'string' && /^[a-f0-9]{64}$/.test(hash) ? hash : null;
}

export function scratchLeavesReady(stage: DelegateStage): boolean {
  return stage.scratch_workspace_id === stage.stage_run_id && stage.split_verified && stage.leaves.length > 0 && stage.leaves.every((leaf) =>
    leaf.review_ready && !leaf.scratch_delivery_unavailable && leaf.scratch_delivery?.verified === true);
}

export type TestResult = 'passed' | 'partial' | 'historical' | 'unverified' | 'failed' | 'cancelled' | 'running' | 'unknown';

export function integrationTestResult(test: NonNullable<IntegrationRecord['test']>, candidate: string | null,
  verified: boolean, historical: boolean): TestResult {
  if (test.status === 'succeeded') {
    if (!verified || !candidate || commitOf(test.candidate) !== candidate) return 'unverified';
    return historical ? 'historical' : 'passed';
  }
  if (test.status === 'failed' || test.status === 'cancelled' || test.status === 'running') return test.status;
  return 'unknown';
}

export function testLabel(result: TestResult): string {
  switch (result) {
    case 'passed': return tx('通过');
    case 'partial': return tx('已执行的命令通过，阶段测试条件尚未满足');
    case 'historical': return tx('历史测试成功');
    case 'unverified': return tx('曾运行成功，当前证据未核验');
    case 'failed': return tx('失败');
    case 'cancelled': return tx('已取消');
    case 'running': return tx('进行中');
    case 'unknown': return tx('未核验');
  }
}

export type ReviewContext = 'current' | 'historical' | 'frozen' | 'unverified' | 'blocked';

/** A later test or a newer round on the same test supersedes the recovery prompt. */
export function reviewToRestart(task: TaskView): ReviewRound | undefined {
  const next = task.next_action;
  if (next?.kind !== 'task_review' || next.test_attempt == null) return undefined;
  const matches = (r: ReviewRound) => r.metadata.kind === 'review'
    && r.implementation_attempt === task.implementation_attempt && r.test_attempt === next.test_attempt
    && r.candidate === task.candidate;
  const latest = task.reviews.findLast(matches);
  if (latest?.execution_incomplete) return latest;
  if (!latest?.confirmation_execution_incomplete || !latest.unresolved_confirmation_review_id) return undefined;
  return task.reviews.find((r) => r.round_id === latest.unresolved_confirmation_review_id
    && r.execution_incomplete && matches(r));
}

export function integrationReviewContext(round: ReviewRound, result: TestResult | null, historical: boolean,
  satisfied: boolean): ReviewContext {
  if (historical || round.source_current === false) return 'historical';
  if (result !== 'passed' || round.verification === 'unverified') return 'unverified';
  if (!satisfied && round.assessment?.status === 'ready') return 'blocked';
  return 'current';
}

export function verdictLabel(round: ReviewRound, context: ReviewContext): string {
  const status = round.assessment?.status ?? 'incomplete';
  const label = ASSESSMENT_LABEL[status] ?? status;
  if (context === 'historical') return tx('历史意见 · {0}', label);
  if (context === 'unverified') return tx('证据未核验 · {0}', label);
  if (context === 'blocked') return label + ' · ' + tx('接受条件尚未满足');
  return label;
}
