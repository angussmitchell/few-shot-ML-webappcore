// JSON API client shared by the apps' front ends.

/**
 * Call a JSON endpoint. Throws an Error with the server's {error} message on a non-2xx answer.
 * On a password-protected site a 401 means the session ran out: pass onUnauthorized (e.g. go to /login).
 */
export async function request(method, path, body, { onUnauthorized, signal } = {}) {
  const opts = { method, headers: {}, signal };
  if (body !== undefined) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  if (res.status === 401 && onUnauthorized) onUnauthorized(res);
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = { error: pageError(res, text) }; }
  if (!res.ok) throw new Error((data && data.error) || `${res.status} ${res.statusText}`);
  return data;
}

/** A short message for an HTML error page (a proxy such as Cloudflare answering instead of the site). */
export function pageError(res, text) {
  if (!/^\s*</.test(text || '')) return (text || '').slice(0, 500);
  const title = /<title>([^<]*)<\/title>/i.exec(text);
  const what = title ? title[1].replace(/^[^|]*\|\s*/, '').trim() : `${res.status} ${res.statusText}`.trim();
  const later = [502, 503, 504, 520, 521, 522, 523, 524].includes(res.status)
    ? ' The site may be restarting, or the request took too long: try again in a minute.' : '';
  return `The site didn't answer (${what}).${later}`;
}

/** A request() bound to options, e.g. client({ onUnauthorized: () => location.assign('/login') }). */
export function client(options = {}) {
  const call = (method, path, body) => request(method, path, body, options);
  return {
    call,
    get: (path) => call('GET', path),
    post: (path, body = {}) => call('POST', path, body),
    put: (path, body = {}) => call('PUT', path, body),
    del: (path) => call('DELETE', path),
  };
}

/**
 * Poll a job until it finishes. getJob(id) -> {status: {state, progress, message}}.
 * onUpdate(job) is called each time; resolves with the final job.
 */
export async function pollJob(getJob, id, onUpdate, { every = 1500, final = ['done', 'failed', 'cancelled', 'stopped'] } = {}) {
  for (;;) {
    const job = await getJob(id);
    if (onUpdate) onUpdate(job);
    if (final.includes(job?.status?.state)) return job;
    await new Promise((r) => setTimeout(r, every));
  }
}
