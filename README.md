# 声笺 · Shengjian ASR

实时录音与离线音频转写系统。适合在自有 Linux 服务器部署，也可通过 API 嵌入现有业务系统。

单工作空间的 Linux 应用。支持 Qwen3-ASR 0.6B／1.7B、离线文件转写、麦克风录音、说话人分离和已注册声纹比对。保留原始转写与校对文本，支持时间轴校对、会议摘录、全文搜索、历史恢复、TXT、JSON、Word、SRT 和 WebVTT 导出。

[容器部署](#docker-compose-部署) · [系统接入](INTEGRATION.md) · [产品能力与验证记录](VERIFICATION.md) · [贡献指南](CONTRIBUTING.md) · [安全与隐私](SECURITY.md)

计划部署多租户集群的团队可查阅[企业版迭代计划](docs/enterprise-roadmap.md)和[容量与故障演练方案](docs/enterprise-validation.md)。文档中的高可用、跨节点续传和并发指标均为规划目标，当前版本仍采用单机单工作空间部署。

## Docker Compose 部署

推荐 Linux x86-64、Docker Engine 和 Compose 2.24 以上版本。构建时需要联网，准备好镜像和权重后可离线运行。建议为本地推理准备至少 8 GiB 内存及 15 GB 可用磁盘，1.7B 或长会议建议留出更多空间。

```bash
git clone https://github.com/niubg/shengjian-asr.git
cd shengjian-asr
python3 scripts/init_env.py
mkdir -p models
docker compose build
docker run --rm --user "$(id -u):$(id -g)" -e ASR_OFFLINE=0 \
  -v "$PWD/models:/app/models" shengjian-asr:cpu python scripts/download_models.py --size 0.6B
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD/models:/app/models" \
  shengjian-asr:cpu python scripts/download_speakers.py
docker compose up -d --wait
docker compose ps
```

已有完整模型目录可直接挂载并跳过下载。大模型把下载参数换成 `--size 1.7B`。浏览器打开 [本机工作台](http://127.0.0.1:8000)，使用 .env 中的 ASR_ACCESS_KEY 登录。换端口时同步设置 ASR_PORT 和包含端口的 ASR_ORIGIN。通过代理对外提供 HTTPS 时，ASR_ORIGIN 必须是浏览器实际访问的站点地址。Compose 默认仅发布本机端口。

镜像以 UID 1000 运行，须确保该用户能读取全部模型和目录。Docker 挂载的 models 只读。原始音频、声纹和 SQLite 保存在 recordings 命名卷。可用 `docker compose logs --tail=100 asr` 查看日志，`docker compose down` 保留卷。不要对有业务数据的部署使用 `down -v`。更新前请停服并备份整个数据卷，升级后再启动单个实例。

只使用外部 ASR 服务时，在 .env 中将 ASR_IMAGE_VARIANT、ASR_BACKEND 都设为 remote，ASR_OFFLINE 设为 0。设置容器内可访问的 ASR_REMOTE_URL 和两个模型 ID，按需填写远端密钥，再运行 `docker compose up -d --build --wait`。容器内部的 127.0.0.1 指向容器自身。轻量镜像不包含本地推理库。健康检查可验证本地模型文件结构、服务线程和解码器，远端服务的实际可用性仍需上传短样本确认。

Dockerfile 默认构建 CPU 版，使用 `--build-arg RUNTIME=remote` 可选择轻量版。若企业 HTTPS 代理需要额外证书，构建时可用 BuildKit 的 `--secret id=proxy_ca,src=/path/to/combined-ca.pem` 提供组合 CA 证书。不要把密钥或企业证书写进镜像。

## 启动

需要 Python 3.11+、FFmpeg 和本地文件系统上的 SQLite 数据目录。建议使用 Python 3.12。GPU 用户先安装适配目标 CUDA 的 PyTorch。

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-model.txt -r requirements-onnx.txt
python scripts/init_env.py
python scripts/download_models.py --size 0.6B
python scripts/download_speakers.py
./scripts/start.sh
```

打开 `http://127.0.0.1:8000`，接口说明在 `/docs`。只安装 `requirements.txt` 也可启动界面，此时需配置远程推理才能转写。离线机器可复制已下载的完整模型目录和离线安装包，保持 `ASR_OFFLINE=1`。两款模型路径分别用 `ASR_MODEL_06` 和 `ASR_MODEL_17` 设置。`/api/health` 检查依赖、模型配置、分词器和 safetensors 文件头及长度，不加载模型。用短样本完成实际推理验收。安装大模型使用 `python scripts/download_models.py --size 1.7B`，请预留至少 6 GB 可用空间。模型按需加载，同一进程只常驻一款。CPU 使用 `ASR_CPU_DTYPE=auto`，支持 AVX512 BF16 时采用 bfloat16，其他情况使用 float32。可手动指定类型和 OMP_NUM_THREADS。启动脚本优先使用已激活的环境，否则自动选择项目的 .venv。

远程 ASR 使用 `ASR_BACKEND=remote` 和 `ASR_OFFLINE=0`。将 `ASR_REMOTE_URL` 指向实现 OpenAI 兼容 `/audio/transcriptions` 的服务根路径（例如以 `/v1` 结尾）。两个模型变量应填服务端模型 ID，`ASR_REMOTE_KEY` 可选。远端需接受 multipart WAV，并返回 `{"text":"…","language":"Chinese"}`。该接口与阿里云 DashScope 原生协议不同。

## 文件、队列与校对

选择多个 WAV、MP3、FLAC、OGG、AAC、M4A、WebM 或 MP4 文件，逐个上传，取第一条音轨。默认单文件 512 MB，时长 4 小时，最多 32 个活跃任务。媒体能否在工作台播放还取决于浏览器解码器。批量上传时可停止后续文件，失败项可单独重试。每个文件对应独立任务。文件任务排程以浏览器本地时间设置最早开始时刻，服务端按 Unix 秒保存。就绪任务按优先级降序处理，同优先级按提交顺序执行，定时任务也占队列名额。排队任务可以直接取消，运行中取消会等当前解码、声学处理或推理步骤返回。已取消任务保留源文件，可重新转写或删除。服务重启后会重跑未结束的文件任务，已取消任务不会恢复。历史可按状态、文件名和正文筛选。

打开时间轴，点击时间定位原音频。可倍速回放、搜索片段、单独修改内容、重命名一位说话人的所有片段。片段修改保留时间轴，全文与分段不一致时需要恢复分段正文才能导出字幕。版本恢复同样遵循 revision 检查。历史最多保留 20 个快照，大文本会提前淘汰旧快照。原始转写独立保存。规则脱敏只在导出 TXT 时处理常见中国大陆手机号、18 位身份证号和邮箱，原文、JSON、音频及历史不受影响。分享前仍需复核。

本地摘录取开头原句、可能的决议和待办。配置文本模型后，可按需生成纪要、翻译和校对预览，每次最多 12000 字。修改正文会清除旧纪要与译文。启用网络服务前，请确认有权将对应音频或文本发给该服务。

## 实时转写与纠错

工作台在本机地址或 HTTPS 下使用麦克风。浏览器将录音转换成 16 kHz 单声道 PCM16。服务端用 20 ms 帧的音量检测开始说话，约 0.5 秒停顿或到达 12 秒上限时提交片段。输入嘈杂或音量很低时，简单音量检测可能切分不准，原始录音可重新转写。临时预览来自当前语音段的短窗口。模型忙时可以跳过预览，稳定片段需要等待当前推理结束。这是分块推理，同一进程共享模型锁。高并发或严格实时延迟应在实机验证，必要时用原生流式后端替换推理适配器。

- 临时与稳定文本均先执行本地术语表替换。规则按最长匹配一次替换，离线可用。临时文本不保存。稳定片段写入 SQLite 后发给客户端，原文和纠错文本分别保留。
- 可选 AI 纠错使用 `CORRECTION_URL` 下的 `/chat/completions`，配置 `CORRECTION_MODEL` 和可选 `CORRECTION_KEY`，并关闭 `ASR_OFFLINE`。每个稳定片段先返回，AI 可用时在有剩余并发槽的情况下生成带序号的建议。正文改变数字或说话人标签时可以被拦截，语义仍需人工核对。录音结束时，未返回的建议会丢弃，已提交的正文可从历史中打开。
- 文件任务和保存后的录音都可预览术语规则或 AI 纠错。AI 单次接受最多 12000 字。保存需携带当前 `revision`。全文编辑后可导出 TXT／JSON，SRT 需使用未进行全文编辑的分段文本。

WebSocket `/api/realtime` 在启用访问密钥时先发 `{"token":"…"}`，随后发 `{"type":"start","model":"0.6B","glossary":{"千问":"通义千问"}}`。收到 `ready` 后发送每帧至多 1 秒的 PCM16 小端字节。发送 `{"type":"final"}` 可手动提交当前段，`{"type":"stop"}` 会冲刷尾帧并保存。服务发送 `buffered`、`partial`、`stable`、`correction`、`finished` 等事件。稳定结果用 `sequence` 标识。每场录音有并发和时长上限，断开后保留原录音及已提交文本。本地声纹模式对至少 2 秒的稳定段匹配已注册人员。快速换人、混合发言、短片段可能误判或匿名。完整说话人分离在录音完成后通过「用上方设置再次转写」运行。暂停时提交最后片段并发送保活，单次暂停最长 15 分钟。客户端积压超过 30 秒时，自动停止采集并请求保存。

## 说话人分离与声纹

默认使用 `DIARIZATION_BACKEND=auto`。安装 requirements-onnx.txt 并运行 scripts/download_speakers.py 后，使用 Sherpa-ONNX、pyannote segmentation 3.0 和 3D-Speaker ERes2Net，在本机完成分离、声纹提取和匹配，无需外部接口。下载脚本校验 SHA-256，离线部署可复制完整的 models/speakers 目录。可选 `DIARIZATION_BACKEND=none` 禁用分离。仅在取得授权后注册声纹，录音应是 2–20 秒单人清晰语音。声纹相似度仅供辅助核对，不能用于身份认证。删除注册记录不会抹除既有转写中的姓名。

Sherpa 默认自动估算人数。已知人数时可以设置 1–32，实际返回以有效语音为准。CLUSTER_THRESHOLD 控制自动聚类，SPEAKER_THRESHOLD 控制实名匹配。两者需要按业务数据分别调试。长音频每 10 分钟独立分组，匿名标签跨窗口可能变化，分离漏检可能造成漏字，建议保留原音频。需要其他声学后端时可用以下配置。

启用 `DIARIZATION_BACKEND=http` 、`ASR_OFFLINE=0` 和 `DIARIZATION_URL` 后，声学服务需接受 `POST /diarize` 的 WAV 文件并返回时间区间。例如 `{"turns":[{"start":0,"end":2.4,"speaker":"SPEAKER_00"}]}`。本地可装 `requirements-speaker.txt` 并用 `DIARIZATION_BACKEND=pyannote`，指定 3.x 兼容的模型。完整离线使用需要本地配置 YAML 及其引用的全部权重，避免配置中仍有远程仓库引用。`DIARIZATION_DEVICE` 可选 CPU 或 CUDA。

文件任务先分离说话人再按边界切片识别，避免整段文字按最大重叠归给同一人。两个说话人的重叠片段标为 `OVERLAP` 并在 JSON 记录候选标签。短于支持范围或无法可靠识别的声音保留匿名。SRT 使用音频区间，精确到词的时间和重叠音源拆分需要额外模型。

可配置 `VOICEPRINT_URL` 指向兼容 `POST /embed` 的声纹提取服务。接口接收 multipart WAV，返回 `{"model":"default","embedding":[…]}`。也可由 `/diarize` 的条目提供同模型的 `embedding`，顶层用 `embedding_model` 声明模型名。工作台可上传 2–20 秒的单人录音作注册，或通过 `POST /api/speakers` 提交同模型的向量。库保存向量和姓名，列表只返回标识和姓名。比对会检查模型、维度、相似度和候选间距。`SPEAKER_THRESHOLD` 的默认值需要在实际音频上校准。内置 pyannote 路径只提供匿名分离，声纹提取由配置的声学服务提供。

## 部署和维护

- 默认仅监听本机。外部访问配置 `ASR_ORIGIN` 和 `ASR_ACCESS_KEY`，经 HTTPS 反向代理转发并保留 Host、Origin 和 WebSocket 升级。密钥保护整个共享工作空间。第三方浏览器设置 ASR_CLIENT_ORIGINS 并使用业务后端签发的限时令牌。工作台管理员仍可操作全部任务，企业级权限和组织隔离需另行配置。
- 使用一个 Uvicorn worker。数据目录的系统锁避免重复处理，进程退出后自动释放。重启会重跑中断的文件任务并整理未结束的录音。停止服务会等当前推理返回以保护数据。文件大小、总时长、排队次数、实时连接数和 WebSocket 帧大小均可限制。
- 原始音频与 SQLite 保存在 `ASR_DATA_DIR`，临时分片会清理。工作台支持删除排队或结束的任务、删除注册声纹。清理失败会在下次启动时按删除记录重试。恢复旧数据库时，未被索引的音频目录将保留，需核对后人工清理。磁盘保护会检查 `ASR_MIN_FREE_MB`。文件解码还按允许的最长时长预留 PCM 临时空间，磁盘较小时可调低 `ASR_MAX_DURATION_SECONDS`。需要保留的数据应定期备份。
- 旧版任务的 SQLite `jobs` 表结构可读取，旧声纹 JSON 会一次性导入 SQLite。新版编辑 API 要求携带 `revision`。旧任务无此字段时首次保存传 `0`。替换服务前可先备份完整数据目录。

```bash
python -m unittest discover -s tests -v
```

回归测试经实际 FastAPI HTTP 和 WebSocket 路由，运行 FFmpeg 和 SQLite，并用可控的 ASR、说话人及纠错替身模拟返回和延迟。在目标 GPU 上用真实中文多人、重叠、低音量、长录音样本完成两款 Qwen 及声学服务验收，记录字错率、声纹误识别率、首段延迟和吞吐量。

## 许可

项目原创源码采用 [MIT](LICENSE) 许可。模型、推理运行时、FFmpeg 与其他第三方组件另有许可，详见 [第三方说明](THIRD_PARTY.md)。仓库不含权重、用户录音和运行数据库。
