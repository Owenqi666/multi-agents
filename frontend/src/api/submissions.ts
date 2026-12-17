import { ApiError, http, type Transport } from './transport';

type Receipt = { job_id: string; state: string };
const pending = new Map<string, string>();

/** A random token for one outstanding user action. Persist only a fingerprint
 *  and the token in the tab, so a reload can recover an unknown outcome. */
async function reserve(repository: string, body: unknown) {
  const canonical = JSON.stringify([repository, body], (_, v) =>
    v && typeof v === 'object' && !Array.isArray(v)
      ? Object.fromEntries(Object.keys(v).sort().map((k) => [k, v[k]]))
      : v);
  const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(canonical));
  const slot = 'multi-agent.pending:' + Array.from(new Uint8Array(hash), (b) => b.toString(16).padStart(2, '0')).join('');
  let token = pending.get(slot);
  if (!token) {
    try {
      const stored = sessionStorage.getItem(slot);
      if (stored && /^[a-f0-9-]{36}$/.test(stored)) token = stored;
    } catch { /* storage is optional */ }
    token ??= crypto.randomUUID();
    pending.set(slot, token);
    try { sessionStorage.setItem(slot, token); } catch { /* retry in this page */ }
  }
  return {
    token,
    clear() {
      if (pending.get(slot) !== token) return;
      pending.delete(slot);
      try { sessionStorage.removeItem(slot); } catch { /* storage is optional */ }
    },
  };
}

export async function submitJob(transport: Transport, action: string, args: Record<string, unknown>, repository = ''): Promise<Receipt> {
  if (transport !== http) return transport.post<Receipt>('/jobs', { action, args });
  // Freeze the JSON before hashing so an edit cannot change the outgoing body.
  const body = JSON.parse(JSON.stringify({ action, args }));
  const intent = await reserve(repository, body);
  try {
    const receipt = await transport.post<Receipt>('/jobs', body, intent.token);
    if (!receipt || typeof receipt.job_id !== 'string' || !receipt.job_id || receipt.state !== 'queued') {
      throw new ApiError(0, 'confirmation_unknown', 'Invalid job receipt');
    }
    intent.clear();
    return receipt;
  } catch (error) {
    if (error instanceof ApiError && !error.retryable) {
      intent.clear();
      throw error;
    }
    // Never resubmit in the background. Only another explicit, matching click
    // can recover this receipt or start the action if it never reached the API.
    throw new ApiError(0, 'confirmation_unknown', 'Job receipt not confirmed');
  }
}
