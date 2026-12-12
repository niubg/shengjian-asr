# 参与贡献

使用 Linux、Python 3.11 或 3.12、FFmpeg 和 Node.js 20 以上版本。开发测试可使用轻量依赖，默认回归测试无需下载模型。

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
node --check asr_system/static/app.js
node --check asr_system/static/pcm.js
node --check examples/client.mjs
bash -n scripts/start.sh
git diff --check
```

请从最新 master 分支创建工作分支，提交范围明确的变更。修复问题时附上可复现的测试，修改接口时更新 INTEGRATION.md。说明是否使用真实权重，并注明硬件和样本来源。请用合成或有授权的音频在本地测试，保持工作区的录音、声纹、配置和模型不进入提交。

提交贡献意味着你有权贡献相关代码，并同意按照本项目 MIT 许可证分发。涉及第三方代码或模型时，说明来源和许可条件。敏感问题请按 SECURITY.md 私下报告。
