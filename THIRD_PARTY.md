# 第三方组件

本仓库的 MIT 许可适用于项目原创代码和文档。外部依赖、模型和音频样本各自保留上游许可，源代码仓库不包含模型、录音或第三方二进制文件。

- [Qwen3-ASR](https://github.com/QwenLM/Qwen3-ASR) 与官方 [0.6B](https://huggingface.co/Qwen/Qwen3-ASR-0.6B)、[1.7B](https://huggingface.co/Qwen/Qwen3-ASR-1.7B) 模型使用 Apache-2.0。下载前请核对模型卡。
- [Sherpa-ONNX](https://github.com/k2-fsa/sherpa-onnx) 使用 Apache-2.0。说话人下载脚本从其发布页获取 pyannote segmentation 3.0 与 [3D-Speaker](https://github.com/modelscope/3D-Speaker) ERes2Net。分离模型随附 MIT 许可，下载器将其保存为 models/speakers/LICENSE。请独立核对模型、训练数据和目标用途的授权。
- HTTP 服务使用 FastAPI、Starlette、Uvicorn、httpx、websockets 和 python-multipart。推理依赖包括 PyTorch、Transformers、Qwen ASR 和 NumPy。各版本及许可证以安装发行包元数据为准。
- 服务通过独立子进程调用 [FFmpeg](https://ffmpeg.org/legal.html)。容器通过 [imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg) 提供可执行文件。具体构建可包含 GPL 编解码器。重新分发镜像或二进制时须按所用构建保留许可、提供对应源代码和必要声明。用 ffmpeg -L 与 ffmpeg -buildconf 查看构建信息。

本项目不随源码分发容器镜像。企业使用前还需核查声纹采集、处理、保存和删除的当地要求。
