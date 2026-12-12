const $ = id => document.getElementById(id);
const statuses = {queued: '排队中', running: '正在转写', failed: '转写失败', done: '已完成', recording: '录音中'};
const pageSize = 30;
let token = sessionStorage.getItem('shengjian-key') || '';
let health, current, live, requestVersion = 0, page = 0;
let dirty = false;
let submitting = false;
Object.assign(statuses, {cancelling:'正在取消', cancelled:'已取消'});
let stopBatch = false, segmentIndex = -1, segmentDirty = false, listVersion = 0, searchTimer;
const unsaved = () => dirty || segmentDirty;
const languages = '中文 英语 粤语 阿拉伯语 德语 法语 西班牙语 葡萄牙语 印度尼西亚语 意大利语 韩语 俄语 泰语 越南语 日语 土耳其语 印地语 马来语 荷兰语 瑞典语 丹麦语 芬兰语 波兰语 捷克语 菲律宾语 波斯语 希腊语 罗马尼亚语 匈牙利语 马其顿语'.split(' ');
const clock = t => [Math.floor(t/3600), Math.floor(t/60)%60, Math.floor(t%60)].map(n => String(n).padStart(2,'0')).join(':');
for (const [value, label] of Object.entries(statuses)) $('filter').add(new Option(label, value));
$('search').oninput = $('filter').onchange = () => {
  page = 0;
  ++listVersion;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => listJobs().catch(e => notice(e.message)), 250);
};

function updateAvailability() {
  const issues = health.model_issues;
  const model = $('model').value;
  const messages = Object.entries(issues).filter(([, issue]) => issue).map(([name, issue]) => name + ' · ' + issue);
  if (!health.ffmpeg) messages.push('请安装 FFmpeg 后再转写文件。');
  $('availability').textContent = messages.join(' ');
  $('availability').hidden = !messages.length;
  const unavailable = !model || Boolean(issues[model]);
  $('submitFile').disabled = submitting || unavailable || !health.ffmpeg;
  $('diarizeAgain').disabled = submitting || unavailable || !health.ffmpeg;
  $('start').disabled = Boolean(live) || unavailable;
}
$('model').onchange = updateAvailability;

function notice(message = '') {
  $('notice').textContent = message;
  $('notice').hidden = !message;
}

async function request(path, options = {}) {
  const headers = new Headers(options.headers);
  if (token) headers.set('Authorization', `Bearer ${token}`);
  const response = await fetch(path, {...options, headers});
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    if (response.status === 401) $('login').hidden = false;
    throw new Error(typeof body.detail === 'string' ? body.detail : `请求失败 (${response.status})`);
  }
  return response;
}

async function json(path, options) { return (await request(path, options)).json(); }
function body(method, data) {
  return {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)};
}

function termList(id = 'glossary') {
  const result = Object.create(null);
  for (const line of $(id).value.split('\n').filter(line => line.trim())) {
    const index = line.indexOf('=');
    const key = line.slice(0, index).trim();
    if (index < 1 || !key) throw new Error('请按每行「原词=正确词」填写术语表。');
    result[key] = line.slice(index + 1).trim();
  }
  return result;
}

function options() {
  const runAt = $('runAt').value;
  return {priority: Number($('priority').value), run_at: runAt ? Math.floor(new Date(runAt).getTime()/1000) : 0,
    model: $('model').value, language: $('language').value, context: $('context').value,
    speaker_mode: $('speaker').value, glossary: termList(),
    speaker_count: $('speakerCountLabel').hidden ? 0 : Number($('speakerCount').value)};
}

function button(text, callback) {
  const node = document.createElement('button');
  node.textContent = text;
  node.onclick = () => Promise.resolve().then(callback).catch(e => notice(e.message));
  return node;
}

async function listJobs() {
  const version = ++listVersion;
  const params = new URLSearchParams({limit: pageSize + 1, offset: page * pageSize, q: $('search').value, status: $('filter').value});
  const list = await json('/api/jobs?' + params);
  if (version !== listVersion) return;
  if (!list.length && page > 0) {page--; return listJobs();}
  $('next').disabled = list.length <= pageSize;
  $('prev').disabled = page === 0;
  $('jobs').replaceChildren(...list.slice(0, pageSize).map(job => {
    const row = button(`${job.filename} · ${statuses[job.status]}`, () => openJob(job.id));
    if (job.status === 'queued' && job.run_at > Date.now()/1000) row.append(' · ' + new Date(job.run_at * 1000).toLocaleString());
    if (job.status === 'queued' && job.priority > 0) row.append(' · 优先级 ' + job.priority);
    if (job.status === 'running') row.append(' · ' + job.progress + '%');
    row.setAttribute('aria-current', String(current?.id === job.id));
    return row;
  }));
}
$('prev').onclick = () => {page--; listJobs().catch(e => notice(e.message));};
$('next').onclick = () => {page++; listJobs().catch(e => notice(e.message));};

function render(job, fill) {
  current = job;
  $('result').hidden = false;
  $('title').textContent = job.filename;
  $('status').textContent = [statuses[job.status], job.status === 'running' ? `${job.progress}%` : '',
    job.status === 'queued' && job.run_at > Date.now()/1000 ? '计划开始 ' + new Date(job.run_at * 1000).toLocaleString() : '',
    job.warning, job.error].filter(Boolean).join(' · ');
  const done = job.status === 'done';
  $('finished').hidden = !done && !(job.status === 'failed' && job.segments?.length);
  $('editor').readOnly = !done;
  $('editControls').hidden = !done;
  $('cancel').hidden = !['queued', 'running'].includes(job.status);
  $('delete').disabled = ['running', 'recording', 'cancelling'].includes(job.status);
  $('diarizeAgain').hidden = !['done', 'failed', 'cancelled'].includes(job.status);
  $('llm').disabled = $('summary').disabled = $('translate').disabled = !health.llm_correction;
  for (const fmt of ['srt','vtt']) $('export').querySelector('[data-format='+fmt+']').disabled = Boolean(job.edited);
  displayAnalysis();
  if (fill) {
    $('editor').value = job.text;
    $('original').textContent = job.original_text;
    $('reviewGlossary').value = Object.entries(job.glossary || {}).map(([k,v]) => k+'='+v).join('\n');
    closeSegment();
    $('findSegment').value = '';
    displaySegments();
    $('versions').replaceChildren(new Option('当前时间轴的分段正文', ''));
    (job.history || []).forEach((item,index) => $('versions').add(new Option(
      '历史版本 ' + (index + 1) + ' · ' + new Date(item.at).toLocaleString(), index)));
    $('versions').onchange();
    dirty = false;
  }
}

$('versions').onchange = () => {
  const index = $('versions').value;
  $('versionPreview').textContent = index === '' ? '恢复分段正文后可继续逐段编辑和导出字幕。' : current.history[index].text;
};
$('restore').onclick = async () => {
  if (unsaved()) return notice('请先保存或放弃当前编辑。');
  const job = current, value = $('versions').value;
  if (!confirm('恢复此版本？现有正文将保存在历史版本中。')) return;
  try {
    const result = await json('/api/jobs/' + job.id + '/restore', body('POST', {
      revision: job.revision || 0, index: value === '' ? null : Number(value)
    }));
    if (job === current && !unsaved()) render(result, true);
  } catch (e) {notice(e.message);}
};

function displaySegments() {
  const q = $('findSegment').value.toLowerCase();
  const job = current;
  const fragment = document.createDocumentFragment();
  (job.segments || []).forEach((item, index) => {
    const label = item.speaker_name || (item.speaker !== 'UNKNOWN' && item.speaker) || '';
    if (q && ![label, item.original, item.text].join(' ').toLowerCase().includes(q)) return;
    const row = document.createElement('article');
    row.dataset.index = index;
    row.append(button(clock(item.start), async () => {
      $('audio').currentTime = item.start;
      await $('audio').play();
    }));
    if (!job.edited && job.status === 'done') {
      const edit = button('校对', () => {
        if (unsaved()) return notice('请先保存或放弃当前编辑。');
        segmentIndex = index;
        $('segmentText').value = item.text;
        $('segmentName').value = item.speaker_name || '';
        $('renameAll').checked = false;
        $('renameAll').disabled = !item.speaker || ['UNKNOWN', 'OVERLAP'].includes(item.speaker);
        $('segmentEdit').hidden = false;
        $('segmentText').focus();
      });
      edit.className = 'subtle';
      row.append(edit);
    }
    row.append((label ? '[' + label + '] ' : '') + item.text);
    fragment.append(row);
  });
  $('segments').replaceChildren(fragment);
}
$('findSegment').oninput = displaySegments;
$('audio').ontimeupdate = () => {
  if (!current || !$('timeline').open) return;
  const t = $('audio').currentTime;
  let lo = 0, hi = current.segments.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (current.segments[mid].start <= t) lo = mid + 1;
    else hi = mid;
  }
  const index = lo - 1;
  const previous = $('segments').querySelector('.active');
  if (index >= 0 && current.segments[index].end > t) {
    if (previous?.dataset.index === String(index)) return;
    $('segments').querySelector('[data-index="' + index + '"]')?.classList.add('active');
  }
  previous?.classList.remove('active');
};
$('speed').onchange = () => {
  $('audio').defaultPlaybackRate = $('audio').playbackRate = Number($('speed').value);
};
function closeSegment() {
  segmentDirty = false;
  segmentIndex = -1;
  $('segmentEdit').hidden = true;
}
$('closeSegment').onclick = closeSegment;
$('segmentText').oninput = $('segmentName').oninput = $('renameAll').onchange = () => {segmentDirty = true;};
$('applySegment').onclick = async () => {
  if (dirty) return notice('请先放弃全文编辑。');
  const job = current, index = segmentIndex;
  const name = $('segmentName').value;
  const data = {text: $('segmentText').value, revision: job.revision || 0, all_speaker: $('renameAll').checked};
  if (data.all_speaker || (job.segments[index].speaker_name || '') !== name) data.name = name;
  $('segmentEdit').inert = true;
  $('editor').readOnly = true;
  try {
    const result = await json('/api/jobs/' + job.id + '/segments/' + index, body('PUT', data));
    if (current === job) {render(result, true); notice('片段已保存，时间轴保持不变。');}
  } catch (e) {notice(e.message);}
  finally {
    $('segmentEdit').inert = false;
    $('editor').readOnly = current?.status !== 'done';
  }
};

function displayAnalysis() {
  for (const key of ['notes', 'translation']) {
    $(key).textContent = current[key]?.text || '';
    $('export').querySelector('[data-format=' + key + ']').hidden = !current[key];
  }
}
for (const mode of ['extract', 'summary', 'translate']) {
  $(mode).onclick = async () => {
    if (unsaved()) return notice('请先保存或放弃当前编辑。');
    const job = current;
    const key = mode === 'translate' ? 'translation' : 'notes';
    $(mode).disabled = true;
    try {
      const data = {mode, revision: job.revision || 0, target: $('targetLanguage').value};
      const result = await json('/api/jobs/' + job.id + '/analysis', body('POST', data));
      if (current === job) {current[key] = result; displayAnalysis();}
    } catch (e) {notice(e.message);} finally {$(mode).disabled = false;}
  };
}
$('cancel').onclick = async () => {
  const job = current;
  try {
    const result = await json('/api/jobs/' + job.id + '/cancel', {method: 'POST'});
    if (current?.id === job.id) render(result, true);
    await listJobs();
  } catch (e) {notice(e.message);}
};

async function setAudio(job) {
  $('audio').removeAttribute('src');
  $('audio').hidden = true;
  if (job.status === 'recording') return;
  if (token) await request(`/api/jobs/${job.id}/audio-session`, {method: 'POST'});
  if (current?.id !== job.id) return;
  $('audio').src = `/api/jobs/${job.id}/audio`;
  $('audio').hidden = false;
}

async function openJob(id) {
  const version = ++requestVersion;
  const job = await json(`/api/jobs/${id}`);
  if (version !== requestVersion) return;
  if (unsaved() && !confirm('放弃当前未保存的编辑？')) return;
  render(job, true);
  await setAudio(job);
  await listJobs();
}

$('stopBatch').onclick = () => {stopBatch = true;};
$('upload').onsubmit = async event => {
  event.preventDefault();
  if (submitting) return;
  submitting = true;
  updateAvailability();
  stopBatch = false;
  const files = Array.from($('file').files);
  $('stopBatch').hidden = files.length < 2;
  $('batch').replaceChildren();
  const version = requestVersion;
  let first, count = 0;
  try {
    const opts = options();
    for (const file of files) {
      if (stopBatch) break;
      const row = document.createElement('p');
      $('batch').append(row);
      const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
      async function submit() {
        row.textContent = file.name + ' · 上传中…';
        try {
          if (file.size > health.max_upload_mb * 1024 * 1024) throw new Error('文件过大');
          const data = new FormData();
          data.append('file', file);
          Object.entries(opts).forEach(([key, value]) => data.append(key, key === 'glossary' ? JSON.stringify(value) : value));
          const job = await json('/api/jobs', {method: 'POST', body: data, headers: {'Idempotency-Key': id}});
          row.replaceChildren(button(job.filename + ' · 查看任务', () => openJob(job.id)));
          first ||= job;
          count++;
        } catch (e) {
          row.textContent = file.name + ' · ' + e.message + ' ';
          row.append(button('重试', submit));
        }
      }
      await submit();
    }
    page = 0;
    if (first && !unsaved() && version === requestVersion) await openJob(first.id);
    else await listJobs();
    notice(count === 1 && files.length === 1 && first?.id === current?.id ? '' :
      '已提交 ' + count + ' / ' + files.length + ' 个文件。' + (stopBatch ? '后续上传已停止。' : ''));
  } catch (e) {notice(e.message);} finally {
    $('stopBatch').hidden = true;
    submitting = false;
    updateAvailability();
  }
};

$('editor').oninput = () => {dirty = true;};
$('reset').onclick = () => {if (current) {$('editor').value = current.text; dirty = false;}};
$('save').onclick = async () => {
  if (segmentDirty) return notice('请先保存或放弃片段编辑。');
  const job = current;
  const text = $('editor').value;
  $('save').disabled = $('timeline').inert = true;
  try {
    const result = await json(`/api/jobs/${job.id}/text`, body('PUT', {text, revision: job.revision || 0}));
    if (current?.id !== job.id) return;
    const unchanged = $('editor').value === text;
    render(result, unchanged);
    notice('文本已保存。');
  } catch (e) {notice(e.message);} finally {$('save').disabled = $('timeline').inert = false;}
};

async function preview(mode) {
  if (unsaved()) throw new Error('保存或放弃当前编辑后再纠错。');
  const job = current;
  const terms = mode === 'terms' ? termList('reviewGlossary') : null;
  const result = await json(`/api/jobs/${job.id}/correct`, body('POST', {mode, glossary: mode === 'terms' ? terms : null}));
  if (current !== job || unsaved()) return;
  if (result.revision !== (job.revision || 0)) throw new Error('正文已更新，请重新打开任务后再纠错。');
  $('editor').value = result.text;
  dirty = result.text !== job.text;
  notice(dirty ? '请核对建议并保存。' : '纠错未改动文本。');
}
$('terms').onclick = () => preview('terms').catch(e => notice(e.message));
$('llm').onclick = () => preview('llm').catch(e => notice(e.message));

$('delete').onclick = async () => {
  const job = current;
  if (!confirm(`删除「${job.filename}」及音频？`)) return;
  try {
    const response = await request(`/api/jobs/${job.id}`, {method: 'DELETE'});
    if (response.status === 202) notice((await response.json()).detail);
    if (current?.id === job.id) {
      ++requestVersion;
      closeSegment();
      current = null;
      dirty = false;
      $('result').hidden = true;
      $('audio').removeAttribute('src');
    }
    await listJobs();
  } catch (e) {notice(e.message);}
};

$('diarizeAgain').onclick = async () => {
  if (submitting) return;
  submitting = true;
  updateAvailability();
  const version = requestVersion;
  try {
    const result = await json(`/api/jobs/${current.id}/retranscribe`, body('POST', options()));
    page = 0;
    if (!unsaved() && version === requestVersion) await openJob(result.id);
    else notice('任务已提交，可在转写历史中打开。');
  } catch (e) {notice(e.message);} finally {
    submitting = false;
    updateAvailability();
  }
};

$('export').onclick = async event => {
  const format = event.target.dataset.format;
  if (!format || !current) return;
  if (unsaved()) return notice('请先保存编辑再导出。');
  if (format === 'redacted' && !confirm('仅遮盖常见手机号、邮箱及 18 位身份证号，分享前仍需人工检查。继续导出？')) return;
  const job = current;
  try {
    const response = await request(`/api/jobs/${job.id}/export?format=${format}`);
    const href = URL.createObjectURL(await response.blob());
    const anchor = document.createElement('a');
    anchor.href = href;
    anchor.download = `${job.filename.replace(/\.[^.]+$/, '')}.${format}`;
    if (['notes','translation','redacted'].includes(format)) anchor.download += '.txt';
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(href), 1000);
  } catch (e) {notice(e.message);}
};

async function voices() {
  const list = await json('/api/speakers');
  $('voices').hidden = !(health.voiceprint || health.audio_enrollment || list.length);
  $('enroll').hidden = !health.audio_enrollment;
  $('voiceList').replaceChildren(...list.map(person => {
    const row = document.createElement('p');
    row.append(`${person.name} (${person.id}) `, button('删除', async () => {
      if (!confirm(`删除 ${person.name} 的注册声纹？`)) return;
      await request(`/api/speakers/${encodeURIComponent(person.id)}`, {method: 'DELETE'});
      await voices();
    }));
    return row;
  }));
}
$('enroll').onsubmit = async event => {
  event.preventDefault();
  event.submitter.disabled = true;
  try {
    const data = new FormData();
    data.append('speaker_id', $('voiceId').value);
    data.append('name', $('voiceName').value);
    data.append('file', $('voiceFile').files[0]);
    await json('/api/speakers', {method: 'POST', body: data});
    event.target.reset();
    await voices();
  } catch (e) {notice(e.message);} finally {event.submitter.disabled = false;}
};

$('start').onclick = async () => {
  if (live) return;
  const session = {};
  live = session;
  $('start').disabled = true;
  $('timer').textContent = '';
  $('liveLines').replaceChildren();
  $('partial').textContent = '';
  try {
    if (!navigator.mediaDevices?.getUserMedia) throw new Error('麦克风需要 HTTPS 或本机地址。');
    const config = options();
    session.media = await navigator.mediaDevices.getUserMedia({audio: {channelCount: 1}});
    session.media.getAudioTracks()[0].onended = () => {
      if (live !== session || session.stopping) return;
      notice('麦克风已断开，正在保存已采集的音频。');
      if (session.node) $('stop').click();
      else session.ws?.close();
    };
    session.ctx = new AudioContext();
    await session.ctx.audioWorklet.addModule('/static/pcm.js');
    const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(`${scheme}//${location.host}/api/realtime`);
    session.ws = ws;
    session.deadline = setTimeout(() => {
      if (!session.job && live === session) {notice('实时连接超时。'); ws.close();}
    }, 15000);
    session.rows = new Map();
    session.sent = 0;
    session.acknowledged = 0;
    ws.onopen = () => {
      if (health.auth_required) ws.send(JSON.stringify({token}));
      const voiceprint = health.local_speaker && config.speaker_mode === 'voiceprint';
      ws.send(JSON.stringify({...config, type: 'start', speaker_mode: voiceprint ? 'voiceprint' : 'none',
        speaker_count: 0, enable_llm_correction: $('liveAi').checked}));
    };
    ws.onmessage = event => receiveLive(session, JSON.parse(event.data));
    ws.onclose = () => closeLive(session);
    ws.onerror = () => notice('实时连接失败，请检查服务和访问密钥。');
  } catch (e) {notice(e.message); closeLive(session);}
};

function receiveLive(session, event) {
  if (live !== session) return;
  if (event.type === 'ready') {
    session.job = event.job_id;
    clearTimeout(session.deadline);
    session.keepAlive = setInterval(() => {
      if (session.paused && !session.stopping && session.ws.readyState === WebSocket.OPEN)
        session.ws.send(JSON.stringify({type: 'ping'}));
    }, Math.min(10000, event.idle_seconds * 400));
    const source = session.ctx.createMediaStreamSource(session.media);
    const node = new AudioWorkletNode(session.ctx, 'pcm');
    session.node = node;
    node.port.onmessage = packet => {
      if (session.ws.readyState !== WebSocket.OPEN) return;
      if (packet.data === 'flushed') {
        session.media.getTracks().forEach(track => track.stop());
        session.ws.send(JSON.stringify({type: 'stop'}));
      } else if (packet.data === 'paused') {
        session.ws.send(JSON.stringify({type: 'pause'}));
        session.paused = true;
        if (!session.stopping) $('pause').disabled = false;
      } else {
        session.sent += packet.data.byteLength;
        session.ws.send(packet.data);
        $('timer').textContent = clock(session.sent / 32000);
        if (!session.stopping && (session.sent - session.acknowledged > 960000 || session.ws.bufferedAmount > 960000)) {
          notice('待转写音频已超过 30 秒，正在结束录音并保存已采集的内容。');
          $('stop').click();
        }
      }
    };
    const mute = session.ctx.createGain();
    mute.gain.value = 0;
    source.connect(node).connect(mute).connect(session.ctx.destination);
    session.ctx.resume().catch(e => notice(e.message));
    $('stop').disabled = $('pause').disabled = false;
    $('liveState').textContent = '录音中';
  } else if (event.type === 'partial') {
    $('partial').textContent = event.text;
  } else if (event.type === 'stable') {
    $('partial').textContent = '';
    const row = document.createElement('p');
    row.textContent = (event.speaker_name ? '[' + event.speaker_name + '] ' : '') + event.text;
    if (event.voiceprint_warning) notice(event.voiceprint_warning);
    $('liveLines').append(row);
    session.rows.set(event.sequence, row);
  } else if (event.type === 'correction') {
    const row = session.rows.get(event.sequence);
    if (row) {
      const suggestion = document.createElement('small');
      suggestion.textContent = `建议：${event.text}`;
      row.append(document.createElement('br'), suggestion);
    }
  } else if (event.type === 'clear_partial') {
    $('partial').textContent = '';
  } else if (event.type === 'buffered') {
    session.acknowledged = event.session_bytes;
  } else if (event.type === 'finished') {
    session.finished = true;
    if (event.error) notice(event.error);
  } else if (event.type === 'error') {
    session.error = true;
    notice(event.message);
  }
}

$('pause').onclick = () => {
  if (!live?.node || live.stopping) return;
  if (live.paused) {
    live.ws.send(JSON.stringify({type: 'resume'}));
    live.paused = false;
    live.node.port.postMessage('resume');
    $('pause').textContent = '暂停';
    $('liveState').textContent = '录音中';
  } else {
    $('pause').disabled = true;
    live.node.port.postMessage('pause');
    $('pause').textContent = '继续';
    $('liveState').textContent = '已暂停';
  }
};
$('stop').onclick = () => {
  if (!live?.node) return;
  $('stop').disabled = true;
  $('pause').disabled = true;
  live.stopping = true;
  $('liveState').textContent = '正在保存…';
  live.node.port.postMessage('stop');
};

function closeLive(session) {
  if (live !== session) return;
  live = null;
  clearTimeout(session.deadline);
  clearInterval(session.keepAlive);
  session.media?.getTracks().forEach(track => track.stop());
  session.ctx?.close().catch(() => {});
  updateAvailability();
  $('stop').disabled = true;
  $('liveState').textContent = session.job ? '录音已结束' : '';
  $('partial').textContent = '';
  $('pause').disabled = true;
  $('pause').textContent = '暂停';
  if (!session.job && session.ws && !session.error) notice('实时连接未建立，请检查访问密钥和可用录音名额。');
  if (session.job && !session.finished && !session.error) notice('录音连接中断，请在历史中核对最后片段。');
  if (session.job && !unsaved()) openJob(session.job).catch(e => notice(e.message));
}

async function init() {
  health = await json('/api/health');
  if (!health.auth_required) {
    token = '';
    sessionStorage.removeItem('shengjian-key');
  }
  $('workspace').hidden = false;
  $('login').hidden = true;
  $('mode').textContent = health.offline ? '本地离线' : '联网模式';
  $('language').replaceChildren(new Option('自动检测', ''));
  $('targetLanguage').replaceChildren();
  health.languages.forEach((value, i) => {
    for (const field of ['language', 'targetLanguage']) $(field).add(new Option(languages[i] || value, value));
  });
  $('targetLanguage').value = 'English';
  $('uploadLimit').textContent = `（最多 ${health.max_upload_mb} MB）`;
  $('speaker').options[1].disabled = !health.diarization;
  $('speaker').options[2].disabled = !health.voiceprint;
  $('speaker').onchange = () => {$('speakerCountLabel').hidden = !health.local_speaker || $('speaker').value === 'none';};
  $('speaker').onchange();
  $('liveAi').disabled = !health.llm_correction;
  for (const option of $('model').options) option.disabled = Boolean(health.model_issues[option.value]);
  const firstAvailable = health.models.find(model => !health.model_issues[model]);
  if (firstAvailable && health.model_issues[$('model').value]) $('model').value = firstAvailable;
  updateAvailability();
  await Promise.all([listJobs(), voices()]);
}
$('login').onsubmit = async event => {
  event.preventDefault();
  token = $('key').value;
  try {await init(); sessionStorage.setItem('shengjian-key', token); $('key').value = '';}
  catch (e) {notice(e.message);}
};
init().catch(e => notice(e.message));
window.addEventListener('beforeunload', event => {
  if (unsaved() || live || submitting) {event.preventDefault(); event.returnValue = '';}
});
async function tick() {
  try {
    if (!health || document.hidden) return;
    const job = current;
    if (job && ['queued', 'running', 'recording', 'cancelling'].includes(job.status)) {
      const status = await json(`/api/jobs/${job.id}`);
      if (current === job) {
        render(status, !dirty);
        if (job.status === 'recording' && status.status !== 'recording') await setAudio(status);
      }
    }
    await listJobs();
  } catch (e) {notice(e.message);}
  finally {setTimeout(tick, 2500);}
}
setTimeout(tick, 2500);
