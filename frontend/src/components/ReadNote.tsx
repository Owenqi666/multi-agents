import { createContext, useContext, type ReactNode } from 'react';
import { useJobs } from '../api/jobs';
import type { ReadState } from '../api/reads';
import { errorText, UnrecordedRead } from '../api/transport';
import { readTime } from './LogBlock';
import { EmptyState } from './EmptyState';
import { getLang, tx } from '../i18n';

const PendingRead = createContext(false);

export function usePendingRead() {
  return useContext(PendingRead);
}

// The record name appears mid-sentence.
function inlineLabel(label: string) {
  return getLang() === 'en' ? label.charAt(0).toLowerCase() + label.slice(1) : label;
}

export function recordingGap(error: unknown, label: string) {
  if (!import.meta.env.DEV || !(error instanceof UnrecordedRead)) return null;
  return <p className="muted">{error.localMessage?.() ?? tx('这段回放没有录制{0}。', inlineLabel(label))}</p>;
}

function RetryRead({ read }: { read: ReadState<unknown> }) {
  const { active, submitting } = useJobs();
  if (!read.reload || (read.stale && !read.error && (active || submitting))) return null;
  return <button type="button" className="btn small quiet" disabled={read.loading} onClick={read.reload}>{tx('重新读取')}</button>;
}

// Only a job this page tracks will trigger a read when it finishes. Another
// client can hold the lock without this page learning when it released it.
function BusyRecord({ read, what, empty }: { read: ReadState<unknown>; what: string; empty?: boolean }) {
  const { active } = useJobs();
  if (empty || !read.readAt) {
    return active
      ? <EmptyState compact title={tx('作业运行中，结束后可读')} body={tx('{0}和作业抢同一把仓库锁，作业结束后自动读取。', what)} />
      : <EmptyState compact title={tx('上次读取时仓库正忙')} body={tx('请稍后重新读取{0}。', what)} action={<RetryRead read={read} />} />;
  }
  const when = readTime(read.readAt);
  const note = active
    ? tx('作业运行中，下面是 {0} 读到的{1}。', when, what)
    : tx('上次读取时仓库正忙。下面是 {0} 读到的{1}。', when, what);
  return <p className="stale-note">{note} <RetryRead read={read} /></p>;
}

export function ReadWarning({ read, what, showLoading }: { read: ReadState<unknown>; what: string; showLoading?: boolean }) {
  if (read.error) {
    return recordingGap(read.error, what) ?? <p className="stale-note problem" role="alert">
      {tx('刷新{0}失败：{1}', what, errorText(read.error))}{' '}
      {read.readAt ? tx('上次成功读取于 {0}。', readTime(read.readAt)) : null}{' '}
      <RetryRead read={read} />
    </p>;
  }
  if (showLoading && read.loading && !read.readAt) return <p role="status" className="loading">{tx('正在读取{0}…', inlineLabel(what))}</p>;
  if (!read.stale) return null;
  if (!read.readAt) return <p role="status" className="stale-note">
    {tx('暂时无法读取{0}。', inlineLabel(what))} <RetryRead read={read} />
  </p>;
  return <BusyRecord read={read} what={what} />;
}

/** Keep the last content while a read is held. Stale content cannot enable actions. */
export function ReadFrame<T>({ read, children, what: label }: { read: ReadState<T>; children: (data: T) => ReactNode; what: string }) {
  const inherited = usePendingRead();
  const what = inlineLabel(label);
  if (read.data === null) {
    if (read.error) return recordingGap(read.error, label) ?? <EmptyState compact title={tx('读不到{0}', what)} body={errorText(read.error)} action={<RetryRead read={read} />} />;
    if (read.stale) return <BusyRecord read={read} what={what} empty />;
    return <p className="loading">{tx('正在读取{0}…', what)}</p>;
  }
  return (
    <>
      <ReadWarning read={read} what={what} />
      <PendingRead.Provider value={inherited || read.loading || read.stale || !!read.error}>
        {children(read.data)}
      </PendingRead.Provider>
    </>
  );
}
