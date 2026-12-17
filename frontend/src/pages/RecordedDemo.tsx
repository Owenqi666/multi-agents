import type { ReactNode } from 'react';
import { getTransport } from '../api/client';
import { useRead } from '../api/reads';
import type { Goal, Job, TaskView } from '../api/types';
import { Link, to } from '../app/router';
import { ReadFrame, ReadWarning } from '../components/ReadNote';
import { tx } from '../i18n';
import type { MockTransport } from '../mock/transport';

/** An earlier page may still contain a useful goal or report, but no current next step. */
export function recordedProgress(record: Goal | TaskView) {
  if (!import.meta.env.DEV) return null;
  const update = (getTransport() as MockTransport).outdated?.get(record);
  if (!update) return null;
  const { read, at, jobId } = update;
  return (
    <p className="demo-note" role="status">
      {'task_run_id' in record
        ? tx('第 {0} 步的实施记录已过时。第 {1} 步录有本次实施的测试结果。回放到这里还没有重新读取实施详情。', read, at)
        : tx('第 {0} 步的计划列表已过时。第 {1} 步已为这个目标生成计划。回放到这里还没有重新读取计划列表。', read, at)}
      {' '}<Link href={to('jobs', jobId)}>{tx('查看作业')}</Link>
    </p>
  );
}

/** Both panels are mounted only when the dev server has installed the mock transport. */
export function RecordedJobs({ recent, children }: { recent: Job[]; children: (items: Job[]) => ReactNode }) {
  const demo = getTransport() as MockTransport;
  const history = useRead(`recorded-jobs/${demo.recordingKey}`, () => demo.recordedJobs(), { locking: false });
  const visible = new Map(recent.map((job) => [job.job_id, job]));
  for (const job of history.data?.items ?? []) {
    if (!visible.has(job.job_id)) visible.set(job.job_id, job);
  }
  return (
    <>
      <ReadWarning read={history} what={tx('最近的作业')} />
      {history.data ? <p>{history.data.items
        ? tx('这里列出录制时已结束或中断的作业。同一作业以本页重放的状态为准。')
        : tx('当前回放位置没有录制作业列表。这里只显示在本页重放的作业。')}</p> : null}
      {history.loading && !history.data ? <p className="loading">{tx('正在读取作业…')}</p> : null}
      {visible.size ? children([...visible.values()]) : null}
    </>
  );
}

const titles = {
  beforeRetry: '补跑前',
  afterRetry: '补跑后',
  cancelled: '已取消的作业',
  interrupted: '重启时中断的作业',
  delivery: '交付摘要',
};

export function RecordedSteps() {
  const demo = getTransport() as MockTransport;
  const read = useRead(`recorded-steps/${demo.recordingKey}`, () => demo.recordedSteps(), { locking: false });
  const query = '?mock=' + encodeURIComponent(demo.demoScenario);
  return (
    <section className="home-card">
      <h2>{tx('录制片段')}</h2>
      <ReadFrame read={read} what={tx('录制片段')}>{({ steps, partial }) => (
        <>
          <p>{steps.length ? tx('样例未包含此时的运行列表。选择片段即可重新载入当时的记录。') : tx('录制到这里还没有运行列表或可查看的片段。')}</p>
          {/* A different position needs a fresh transport, so use a full page navigation. */}
          <ul className="plain-list">
            {steps.map(({ kind, path, at }) => (
              <li key={at}><a href={`${path}${query}&at=${at}`}>{tx(titles[kind])}</a></li>
            ))}
          </ul>
          {partial ? <a href={'/' + query}>{tx('打开完整样例')}</a> : null}
        </>
      )}</ReadFrame>
    </section>
  );
}
