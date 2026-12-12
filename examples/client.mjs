// Supply a function that retrieves a short-lived token from your authenticated backend.
export function transcriptionClient(apiOrigin, grant) {
  const api = new URL(apiOrigin);
  let credentials;

  async function token() {
    if (!credentials || credentials.expires_at <= Date.now() / 1000 + 30) credentials = await grant();
    if (!credentials?.token) throw new Error('授权服务未返回令牌');
    return credentials.token;
  }

  async function request(path, options = {}) {
    const headers = new Headers(options.headers);
    headers.set('Authorization', 'Bearer ' + await token());
    const response = await fetch(new URL('/api/' + path, api), {...options, headers, credentials:'omit'});
    if (!response.ok) {
      if (response.status === 401) credentials = undefined;
      const data = await response.json().catch(() => ({}));
      throw new Error(typeof data.detail === 'string' ? data.detail : 'HTTP ' + response.status);
    }
    return response;
  }

  async function upload(file, options = {}, key = crypto.randomUUID(), signal) {
    const form = new FormData();
    form.append('file', file);
    for (const [name, value] of Object.entries(options)) {
      form.append(name, name === 'glossary' ? JSON.stringify(value) : String(value));
    }
    return (await request('jobs', {method:'POST', body:form, headers:{'Idempotency-Key':key}, signal})).json();
  }

  async function wait(id, signal = AbortSignal.timeout(4 * 3600000)) {
    while (true) {
      const job = await (await request('jobs/' + encodeURIComponent(id), {signal})).json();
      if (['done','failed','cancelled'].includes(job.status)) return job;
      await new Promise(resolve => setTimeout(resolve, 2000));
    }
  }

  async function live(options, onEvent) {
    const auth = await token();
    const url = new URL('/api/realtime', api);
    url.protocol = api.protocol === 'https:' ? 'wss:' : 'ws:';
    const socket = new WebSocket(url);
    socket.onopen = () => {
      socket.send(JSON.stringify({token: auth}));
      socket.send(JSON.stringify({...options, type:'start'}));
    };
    socket.onmessage = e => onEvent(JSON.parse(e.data), socket);
    socket.onclose = e => onEvent({type:'close', code:e.code}, socket);
    return socket;
  }

  return {request, upload, wait, live};
}
