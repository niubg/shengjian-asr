# 第三方对接指南

## 选择调用方式

| 使用方 | 凭据 | 可见范围 |
|---|---|---|
| 可信业务服务 | 服务端保存的工作台 Bearer 密钥 | 工作台内全部任务和声纹，包含其他用户的录音 |
| 第三方网页 | 业务后端为当前登录用户申请的短期 Bearer 令牌 | 相同站点与 subject 的任务，可上传、编辑、删除、下载、实时转写和匿名分离 |
| 自带工作台 | 默认仅本机访问。设置密钥后需登录 | 管理员权限，不能让普通访客使用 |

`/docs` 展示 HTTP 参数，`/openapi.json` 提供接口结构。WebSocket 协议见下文。外部部署建议使用独立 HTTPS 站点，代理保留原始 Host、Origin、Authorization、Range 和 WebSocket 升级，禁用缓存，上传与连接超时要与业务限制匹配。

## 配置

在部署机的 .env 中配置下列项目。ASR_ORIGIN 是转写服务地址，ASR_CLIENT_ORIGINS 是允许跨域访问的业务网页地址。来源使用浏览器的 location.origin 值，多个来源用英文逗号分隔，不能带路径或尾斜杠。外部网页要求 HTTPS，本机开发可用 http://localhost:5173。

```dotenv
ASR_ORIGIN=https://asr.example.com
ASR_CLIENT_ORIGINS=https://portal.example.com
ASR_ACCESS_KEY=请替换为服务端生成的高强度随机英文数字密钥
```

可用 `python -c "import secrets; print(secrets.token_urlsafe(48))"` 在服务器生成密钥。工作台密钥不要出现在网页、URL、前端构建变量或日志里。默认不开放跨域。保留默认环回监听时，将反向代理和转写服务部署在同一主机。

## 后端直接调用

在业务服务进程配置 ASR_API 和 ASR_ACCESS_KEY。运行 [Python 示例](examples/submit.py) 上传文件、轮询终态并读取 TXT。重试同一文件时可传 `--key` 复用首次提交标识。业务服务可直接上传文件和下载转写结果，不需要浏览器。

```bash
python examples/submit.py meeting.wav --model 0.6B --key meeting-2026-001
```

## 业务网页直接调用

业务后端根据已认证的登录态确定 subject，在服务端调用下列接口。每个业务系统与用户使用稳定、不可混用的标识。签发时固定 origin，不接受前端自行指定其他用户。业务后端自身的令牌路由应检查登录、来源与 CSRF，限制频率并禁止缓存。

```bash
curl --fail-with-body -X POST "$ASR_API/api/client-tokens" \
  -H "Authorization: Bearer $ASR_ACCESS_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"origin":"https://portal.example.com","subject":"org7.user42","ttl_seconds":900}'
```

响应含 `token` 和 Unix 秒级 `expires_at`。有效期为 60–3600 秒，默认 900 秒。同一来源和 subject 续签后仍能读取原有任务。令牌在 HTTP 请求和 WebSocket 建连时校验，已建立的实时会话受录音时长和空闲超时约束。管理员可通过轮换工作台密钥使已有短期令牌失效，已建立的连接需另行结束。

将 [浏览器模块](examples/client.mjs) 放入业务前端，示例中的 `/my-backend/transcription-grant` 由业务后端实现，返回上一节的签发结果。浏览器会自己设置 Origin，业务音频直接发送给转写服务。

```js
import { transcriptionClient } from './client.mjs';

const asr = transcriptionClient('https://asr.example.com', async () => {
  const r = await fetch('/my-backend/transcription-grant', {method: 'POST', cache: 'no-store'});
  if (!r.ok) throw new Error('无法获取转写授权');
  return r.json();
});
const file = document.querySelector('input[type=file]').files[0];
const key = crypto.randomUUID();
const task = await asr.upload(file, {
  model: '0.6B', language: 'Chinese', speaker_mode: 'diarization',
  speaker_count: 0, glossary: {'千问': '通义千问'}
}, key);
const result = await asr.wait(task.id);
if (result.status !== 'done') throw new Error(result.error || result.status);
document.querySelector('textarea').value = result.text;
const txt = await (await asr.request('jobs/' + task.id + '/export?format=txt')).text();
```

如未启用说话人后端，设置 `speaker_mode: 'none'`。第三方令牌不能签发新令牌、读取或匹配工作台共享声纹，也不能创建管理员播放 Cookie。跨域音频请带令牌用 fetch 获取 Blob，或使用 Range 分段读取。原生 audio 标签无法自动附带 Bearer。

## HTTP 操作

所有路径均相对于转写服务。除上传为 multipart/form-data 外，请求正文用 JSON。启用密钥后，HTTP 请求统一携带 `Authorization: Bearer <凭据>`。令牌不放入查询参数。

| 操作 | 请求 | 说明 |
|---|---|---|
| 能力检查 | GET /api/health | model_issues 指示每款模型的配置问题，检查 ffmpeg、languages、diarization、voiceprint、local_speaker 和 llm_correction |
| 上传 | POST /api/jobs | file 必填，model 为 0.6B 或 1.7B。可选 language、context、speaker_mode、speaker_count 和 JSON 字符串 glossary |
| 状态与搜索 | GET /api/jobs?status=done&q=合同&limit=30&offset=0 | 轻量列表，按创建时间倒序，limit 为 1–200 |
| 详情 | GET /api/jobs/{id} | status、progress、warning、error、segments、original_text、text、revision、history |
| 取消 | POST /api/jobs/{id}/cancel | 排队时直接取消，运行中先返回 cancelling |
| 重新执行 | POST /api/jobs/{id}/retranscribe | 传 {} 继承原设置，或传覆盖项。新建任务，保留旧结果 |
| 获取原音频 | GET /api/jobs/{id}/audio | 支持单段 Range 和 206 |
| 术语或 AI 预览 | POST /api/jobs/{id}/correct | {"mode":"terms","glossary":{"示例":"例子"}} 或 {"mode":"llm"}，只返回建议 |
| 全文保存 | PUT /api/jobs/{id}/text | {"revision":0,"text":"校对正文"}，历史版本过期会返回 409 |
| 片段校对 | PUT /api/jobs/{id}/segments/{index} | 从 0 计数，传 {"revision":0,"text":"新内容","name":"主持人","all_speaker":true}，批量修改只应用于同一明确标签的名称 |
| 版本恢复 | POST /api/jobs/{id}/restore | {"revision":2,"index":0} 取当前 history 数组的第 0 项。省略 index 恢复分段正文 |
| 摘录、摘要与翻译 | POST /api/jobs/{id}/analysis | {"revision":0,"mode":"extract"}。联网文本模型支持 summary 和 translate，后者可加 target 如 English |
| 导出 | GET /api/jobs/{id}/export?format=txt | txt、json、docx、srt、vtt、redacted、notes、translation。JSON 含历史和上下文，请按敏感数据处理 |
| 删除 | DELETE /api/jobs/{id} | 204 已删除，202 表示音频待清理。运行中须先取消 |
| 管理声纹 | GET 或 POST /api/speakers，DELETE /api/speakers/{speaker_id} | 管理员上传 multipart 的 speaker_id、name 和 file，或与模型兼容的 embedding |

文件上传和重新转写可传 run_at（最早执行的 Unix 秒数，0 为立即排队）和 priority（0–9，值越大越优先）。提高优先级仅限管理员。同优先级按提交顺序处理，已开始的任务不被抢占。计划时间和优先级会持久化，重新转写时默认重置为 0。

一个文件对应一个请求。上传可加 `Idempotency-Key`，最多 128 位英文字母、数字或 `_.:-`。同一用户、同一标识、相同文件名、内容和参数返回原任务。同一标识对应不同输入返回 409。删除任务时释放此标识。传输中断需重新发送完整文件。前端示例会在下一次调用前刷新即将过期的令牌。若上传中断，使用原 key 重试。

201 表示提交成功。轮询建议间隔 2 秒，终态为 done、failed 或 cancelled。出现 warning 时应核对降级原因。实时失败后若存在已提交片段，可读取及导出部分正文。401 需要重新鉴权，403 检查来源与权限，404 也可能表示任务属于其他用户，409 检查版本、排队上限与任务状态，413 超出上传限制，422 参数错误，429 服务繁忙，503 检查模型和依赖，507 空间不足。

## WebSocket

使用 `wss://asr.example.com/api/realtime`。启用鉴权时须在连接后 5 秒内发送 `{"token":"…"}`，再发 `{"type":"start","model":"0.6B","language":"Chinese","speaker_mode":"none","enable_llm_correction":false}`。管理员启用本地声纹后可传 voiceprint。浏览器模块的 live 方法已处理前两帧。

```js
const socket = await asr.live({model: '0.6B', language: 'Chinese'}, (event, ws) => {
  if (event.type === 'ready') console.log('可发送 PCM', event.job_id);
  if (event.type === 'stable') console.log(event.sequence, event.text);
  if (event.type === 'finished') console.log(event.status, event.error);
});
// 收到 ready 后按采集顺序发送 PCM16 小端、单声道、16 kHz 数据。
// socket.send(pcmArrayBuffer);
// 发送完最后一帧再结束，等待 finished。
// socket.send(JSON.stringify({type:'stop'}));
```

每个二进制帧长度为偶数，最多 32000 字节，不含 WAV 文件头。推荐 200 毫秒一帧。可参考 [音频采集代码](asr_system/static/pcm.js)。用 buffered.session_bytes 和发送量的差值控制积压。partial 属于临时预览，stable 的 sequence 从 0 递增，correction 只在 sequence 和 base 仍匹配时展示，不能覆盖人工正文。final 提交当前片段，pause 提交片段并暂停，暂停时按小于 idle_seconds 的间隔发送 ping，resume 恢复，stop 保存并结束。finished 需检查 status。异常断开时用 ready 返回的 job_id 查询保存情况。
