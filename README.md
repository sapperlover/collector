# ESP32 图像采集器

独立的 Python 采集程序。它从 ESP32 采集图像和音频，也可以回放本地视频，再通过 WebSocket 发送带会话标识、序号和时间戳的媒体数据。

## 配置变量

将示例地址、账号和目录换成你的值，在执行相应命令的每个终端设置变量。在本机从本仓库根目录执行采集、回放和 SSH 转发命令。

```bash
# ESP32 设备地址
export ESP32_HOST=192.0.2.50

# 模型服务器登录信息
export SSH_USER=user
export SSH_HOST=model-server.example.com
export SSH_PORT=20414

# 模型服务器上的采集器目录
export REMOTE_DIR=/path/to/esp32-collector

# 本机环境、数据集和日志目录
export VENV=.venv
export DATASET_DIR="$HOME/datasets"
export EVENTS_DIR=logs
```

在模型服务器的终端设置 `REMOTE_DIR` 和所用模型的变量。登录模型服务器后单独设置这一组变量。

```bash
export REMOTE_DIR=/path/to/esp32-collector
export DISPIDER_PYTHON=/path/to/dispider-env/bin/python
export DISPIDER_REPO=/path/to/Dispider
export DISPIDER_MODEL=/path/to/Dispider-weights
export PROASSIST_PYTHON=/path/to/proassist-env/bin/python
export PROASSIST_REPO=/path/to/ProAssist
export PROASSIST_MODEL=/path/to/proassist-checkpoint
export OPENGLASS_DIR=/path/to/openglass-native
export OPENGLASS_PYTHON=/path/to/openglass-env/bin/python
export OPENGLASS_RUNTIME=/path/to/openglass_omni
export PIPER_MODEL=/path/to/zh_CN-huayan-medium.onnx
export GATEWAY_CA="$OPENGLASS_DIR/certs/cert.pem"
export GATEWAY_URL='wss://localhost:8006/v1/realtime?mode=video'
```

## 在本机运行

在本目录创建环境并安装包。

```bash
python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install -e .
```

使用固件的 `/capture` 快照接口。将 `ESP32_HOST` 换成 ESP32 当前的地址。默认每秒最多发起两次取图请求，`--fps` 可调整目标频率。

```bash
"$VENV/bin/esp32-collector" --camera-url "http://$ESP32_HOST/capture"
```

使用固件的连续 MJPEG 流时，默认按相机提供的速率转发，也可以用 `--fps` 在采集器采样。采集器按每一部分的 `Content-Length` 收齐 JPEG 后即可处理当前帧。

```bash
"$VENV/bin/esp32-collector" \
  --mode mjpeg --camera-url "http://$ESP32_HOST:81/stream"
```

客户端订阅 `ws://127.0.0.1:8090/frames`。如有远端接收服务，启动时加 `--publish-url`，传入接受同一协议的 WebSocket URL。采集器会主动建立连接并在断开后重连。本地订阅和远端发送可以同时使用。

```bash
curl http://127.0.0.1:8090/health
```

`/health` 返回成功取到的帧数和 JPEG 总字节数、采集错误数、距上一帧的时间、订阅数、被替换的排队帧数，以及远端连接状态。服务默认监听回环地址，通过 `--bind` 和 `--port` 可调整。

## 回放本地视频和数据集

在已有环境中安装回放依赖。`--replay` 可以直接接收视频文件，也可以接收 JSON 清单。

```bash
"$VENV/bin/python" -m pip install -e '.[replay]'
VIDEO_FILE=/path/to/recording.mp4
"$VENV/bin/esp32-collector" --replay "$VIDEO_FILE"
```

清单是一个 JSON 数组，每个条目的 `rel_path` 指向相对于清单目录的视频文件。清单有多条记录时，用 `--clip` 传入选中条目的完整 `rel_path`。每次启动回放一个片段。

```bash
"$VENV/bin/esp32-collector" \
  --replay "$DATASET_DIR/holoassist/curated_manifest.json" \
  --clip videos/R0027-12-GoPro/Export_py/Video_pitchshift.mp4

"$VENV/bin/esp32-collector" \
  --replay "$DATASET_DIR/ovo-bench/curated_manifest.json" \
  --clip videos/perception_test/video_10064.mp4 \
  --publish-url ws://127.0.0.1:18141/ingest
```

回放按媒体时间戳以原速发送 JPEG。配置 `--publish-url` 时，首次连上远端后开始回放，文件有音轨时自动上传 16 kHz 单声道 PCM。只在本机回放时，首个 `/frames` 订阅者连上后开始。到达文件末尾后服务继续接收回传，`/health` 的 `replay_state` 为 `finished`。如果解码失败，`replay_error` 显示原因。回放使用现有实时队列，连接中断和处理积压可能造成丢帧。

相机用 `--fps`，文件用 `--replay-fps` 控制发送帧率。两种来源都可以用 `--max-video-side` 限制上传图片的最长边，用 `--jpeg-quality` 设置 JPEG 编码质量（1–100）。调整质量时可以用实际 JPEG 字节数或评测码率比较压缩效果。相机重编码需要 Pillow，可用上面的回放依赖安装。

## 数据集评测

`esp32-eval run` 读取本地子集清单，把每条用例按原速发送到指定的 `/ingest`。每条用例使用独立的模型连接。运行时记录帧的素材时间、回传事件、耗时和失败状态，到用例结束后写入 JSONL。评分只在 `score` 阶段读取该文件离线计算。

```bash
"$VENV/bin/python" -m pip install -e '.[evaluation]'

"$VENV/bin/esp32-eval" list --dataset ovo-bench \
  --manifest "$DATASET_DIR/ovo-bench/curated_manifest.json" --limit 5

"$VENV/bin/esp32-eval" run --dataset ovo-bench \
  --manifest "$DATASET_DIR/ovo-bench/curated_manifest.json" \
  --pipeline dispider --publish-url ws://127.0.0.1:18139/ingest \
  --limit 1 --output "$EVENTS_DIR/ovo-eval.jsonl"

"$VENV/bin/esp32-eval" score "$EVENTS_DIR/ovo-eval.jsonl" \
  --output "$EVENTS_DIR/ovo-report.json"
```

HoloAssist 和 ProAssist 分别使用 `--dataset holoassist` 和 `--dataset proassist`，并传入对应的 `curated_manifest.json`。`--case-id` 可选 `list` 返回的单条用例。`--audio-dir` 可另存 OpenGlass 回传的 24 kHz 单声道 float32 PCM。OpenGlass 评测文字任务需要配置 Piper。`--settle-seconds` 控制片段结束后等最终回应的时长。

评测中断后，沿用相同的模型设置、数据划分、回放参数和 `--output`，在 `run` 命令加上 `--resume`。已完成的用例直接复用，失败和未完成的用例重新回放。原始 JSONL 保留每次尝试，离线计分只采用同一用例的最后一次尝试。

需要实时查看时，为 `esp32-eval run` 加上 `--view-port 8090`，打开 `http://127.0.0.1:8090/event-view`。先退出占用云端连接的普通回放。评测页面使用同一条模型连接的回传，显示最近的事件和当前用例的测量摘要，随 `run` 启停。

| 子集 | 回放及离线报告 |
| --- | --- |
| OVO-Bench | 在前缀开始提交问题，播到标注的检查点。报告选择题、计数及不同检查点的分类准确率。 |
| HoloAssist | 按标注动作区间回放，报告错误识别的准确率、精确率、召回率和 F1。 |
| ProAssist | 对话输入与参考回复对齐到官方 2 fps 帧网格。离线用官方时间窗和语义匹配报告发言精确率、召回率、F1、Jaccard、时间偏差及生成文本指标。 |

### ProAssist 数据划分与计分

`list` 和 `run` 默认使用 `--split test`。`--split val` 和 `--split test` 依据发布的 `val_test_split.json` 和对应的 `*_filtered.json`，`--split train` 使用清单中标为 train 的子集，`--split all` 用于读取旧的混合清单。`--subset` 可以选择一个来源，例如 `--subset ego4d`。

在已安装 [ProAssist 官方依赖](https://github.com/pro-assist/ProAssist#installation)、`pycocoevalcap`、Java 及本地 `sentence-transformers/all-mpnet-base-v2` 权重的评分环境执行以下命令。`--sts-model` 可指向权重目录。只需要排查文字回传时可以用 `score --quick` 查看词元 F1 和覆盖率。

```bash
PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}" "$SCORE_PYTHON" -m esp32_collector.evaluation score \
  "$EVENTS_DIR/proassist-test/records.jsonl" --proassist-repo "$PROASSIST_REFERENCE_REPO" \
  --output "$EVENTS_DIR/proassist-test/report.json"
```

`proassist_official` 按来源和划分分别汇总匹配、漏答、多答，以及 BLEU、CIDEr 和 METEOR。论文无任务知识 I5 的发言阈值为 Ego4D 0.3、EpicKitchens 0.3、HoloAssist 0.3、EgoExoLearn 0.4、Assembly101 0.3、WTaG 0.4。对比这组基线时按来源启动相应的 `--not-talk-threshold` 并分别保存记录。[ProAssist 论文](https://aclanthology.org/2025.emnlp-main.605/)

### 帧率、分辨率与系统测量

给 `run` 添加 `--replay-fps 1 --max-video-side 384 --jpeg-quality 60`，可以在上传前调整采样频率、图像大小和 JPEG 压缩。JPEG 质量取 1–100，数值越低通常压缩越强，实际上传大小见报告的 `transport`。指定 JPEG 质量时，Arrow 中的 JPEG 会重新编码。省略质量参数时，MP4 使用 Pillow 的默认质量，Arrow 在无需缩放时直接发送原有 JPEG。

#### ProAssist 原始视频小测集

官方 ProAssist Arrow 每秒只有 2 帧。对已匹配到原始 HoloAssist MP4 的用例，`--proassist-source-manifest` 会在原视频上抽取新帧，并把 ProAssist 的用户提问与参考回复映射到对应原始帧的时间戳。原始视频模式默认中心裁剪为 384 × 384，`--max-video-side` 可修改正方形边长。运行前用同样的 `--fps 4` 启动云端 ProAssist。以这个固定小集比较不同帧率和画质时，每组使用独立输出目录。[ProAssist 预处理](https://github.com/pro-assist/ProAssist/blob/main/mmassist/datasets/utils/video_utils.py)

小集来自 ProAssist HoloAssist 的官方 test 划分，共两段、129 条参考回复，原速播放约 11 分钟。给下方命令换用 `list` 并省略从 `--pipeline` 开始的运行参数，即可核对用例与时长。[小测集清单](benchmarks/proassist-holoassist-small-test.txt)

```bash
RUN_DIR="$EVENTS_DIR/proassist-holoassist-small-fps4-jpeg60"
esp32-eval run --dataset proassist --split test --subset holoassist \
  --manifest "$PROASSIST_MANIFEST" --proassist-source-manifest "$HOLOASSIST_MANIFEST" \
  --case-list benchmarks/proassist-holoassist-small-test.txt \
  --pipeline proassist --publish-url "$PROASSIST_PUBLISH_URL" \
  --replay-fps 4 --jpeg-quality 60 --view-port 8091 --resume \
  --output "$RUN_DIR/records.jsonl"
```

使用上一节的离线计分命令，输入替换为 `"$RUN_DIR/records.jsonl"`。原始视频的报告字段是 `proassist_source`，使用官方语义成本和时间窗，按原视频时间戳为发言做一对一匹配。比较高帧率实验时，可从相同 MP4 另跑一组 2 fps。复现发布的 2 fps 指标时，使用 Arrow 路径和 `proassist_official`。

#### 五档帧率原型实验

在仓库根目录执行 `bash benchmarks/run-proassist-fps.sh`。脚本读取 `docs/collector.local.sh`，也可用 `COLLECTOR_CONFIG` 指向本机配置。依次回放 0.5、1、2、4、8 fps，每档都使用同一小集、384 × 384 和 JPEG 质量 60，仅本地采样帧率变化。云端全程固定 8 fps 采样上限。

五档原速回放合计约 55 分钟，另需模型启动和计分时间。默认保存到 `"$EVENTS_DIR/proassist-fps-sweep"`，也可把输出目录作为脚本的第一个参数。沿用同一目录重跑可以续跑。各档保留原始记录和快速计分报告，`summary.json` 汇总上传与处理帧率、丢帧、码率、回传延迟和词元指标。设置 `SCORE_PYTHON` 后会在回放全部结束后追加语义评分，可用 `STS_MODEL` 指定本地模型权重。可用 `bash benchmarks/run-proassist-fps.sh --score-only "$RUN_DIR"` 直接从已有记录重算。

`report.json` 的 `transport` 汇总上传帧数、应用层字节、云端实际处理吞吐、队列丢帧和峰值队列深度。`telemetry` 记录上传相对播放计划的偏移、推理队列等待、推理耗时和回传延迟。媒体包字节包含应用协议帧头和媒体内容。实际链路流量和设备功耗需要在对应链路和设备上测量。`return_since_replay_start_ms` 使用本机时钟记录辅助实际回传的时刻，答案关联的素材帧时间用于内容和时点匹配。

## 帧格式

每条 WebSocket 二进制消息依次包含 **4 字节大端 JSON 长度、UTF-8 JSON、JPEG 原字节**。

| JSON 字段 | 含义 |
|---|---|
| `version` | 协议版本，当前为 1 |
| `stream_id` | 采集器每次启动生成的流标识，摄像头重连时延续 |
| `frame_id` | 当前流中从 1 开始的帧号 |
| `timestamp_ns` | 单位纳秒。实时采集为相对采集器启动时刻的本机单调时间，回放为相对素材起点的媒体时间 |
| `camera_timestamp` | ESP32 的原始 `X-Timestamp`，缺失时为 `null` |

`timestamp_ns / 1e9` 可用作模型的流内时间，`camera_timestamp` 可供设备侧计时对照。过滤和回放时保留源帧的标识和时间戳。

```bash
"$VENV/bin/python" - <<'PY'
import asyncio
import aiohttp
from esp32_collector.protocol import decode_frame

async def main():
    async with aiohttp.ClientSession() as client:
        async with client.ws_connect("ws://127.0.0.1:8090/frames") as frames:
            async for message in frames:
                if message.type == aiohttp.WSMsgType.BINARY:
                    header, jpeg = decode_frame(message.data)
                    print(header["frame_id"], header["timestamp_ns"] / 1e9, len(jpeg))

asyncio.run(main())
PY
```

### 文字和音频上行

同一条 `--publish-url` 连接可以交错发送图像、音频和文字。图像头可带 `"kind":"image"`，缺省时仍按原版 JPEG 处理。文字使用 WebSocket 文本消息。

```json
{"version":1,"type":"input.text","stream_id":"STREAM_FROM_FRAME","request_id":"task-1","payload":{"text":"帮我留意桌上的杯子"}}
```

本机可从 `/event-view` 发送文字，也可调用 `POST /input`。请求体为 `{"text":"新任务"}`，可附带 `request_id`。HTTP 202 表示进入本机发送队列。模型端实际处理后，通过 `status` 返回同一个 `request_id` 及 `input_applied` 或 `input_rejected`。断线时清空未发送的文字，避免自动在新会话重复执行。Dispider 和 ProAssist 将同一连接中的新文字追加到已有上下文，从消息之后的帧开始使用。

用 `--audio-url ws://$ESP32_HOST/ws_audio_v2` 启用麦克风。PCM 走 WebSocket 二进制消息，仍是 4 字节大端头长度、JSON 和原始字节。帧头包含 `kind: "audio"`、`stream_id`、`audio_seq`、`timestamp_ns`、`encoding: "s16le"`、`sample_rate: 16000` 和 `channels: 1`。采集器将设备时间戳映射到 JPEG 使用的本机单调时钟，结合音频包序号处理同时间戳的批次和缺包。音频按顺序排队，队列满时拒收新包，`/health` 显示缺包和丢弃计数。Dispider 和 ProAssist 只消费图像和文字。

## 接收模型结果

`--publish-url` 建立的 WebSocket 是双向的。采集器发送上述二进制帧，模型服务或中间层在同一条连接上用 WebSocket 文本消息回传 JSON 事件。`--events-log` 可选，将接收的标准化事件追加到 JSONL 文件。

```bash
PUBLISH_URL='ws://127.0.0.1:18139/ingest'
"$VENV/bin/esp32-collector" \
  --mode mjpeg --camera-url "http://$ESP32_HOST:81/stream" \
  --publish-url "$PUBLISH_URL" \
  --events-log "$EVENTS_DIR/events.jsonl"
```

- 浏览器打开 `http://127.0.0.1:8090/event-view` 查看提醒、状态和测量摘要。
- 程序可订阅 `ws://127.0.0.1:8090/events` 读取实时事件。只订阅提醒和状态时，使用 `/events?metrics=0`。
- `GET /event-summary` 提供接收计数、格式错误、丢弃和日志写入失败计数，以及各项测量的最新值、P50 和 P95。每个序列保留最近 256 个样本，最多保留 128 个最近更新的序列。

每条文本消息包含一个 JSON 对象，大小上限为 64 KiB。下面每行是一条独立消息。`stream_id` 复制自收到的帧头，`pipeline_id` 标识处理链路，`session_id` 标识一次任务或实验。`frame_id` 可选，也可用 `frame_start_id` 和 `frame_end_id` 关联一个帧范围。

```jsonl
{"version":1,"type":"message","stream_id":"STREAM_FROM_FRAME","pipeline_id":"dispider","session_id":"trial-1","frame_start_id":37,"frame_end_id":42,"payload":{"text":"拿起了杯子"}}
{"version":1,"type":"metric","stream_id":"STREAM_FROM_FRAME","pipeline_id":"dispider","session_id":"trial-1","frame_id":42,"payload":{"stage":"model","name":"inference","value":125.4,"unit":"ms"}}
{"version":1,"type":"status","stream_id":"STREAM_FROM_FRAME","pipeline_id":"dispider","session_id":"trial-1","payload":{"state":"ready"}}
```

回接器写入本机单调时钟的 `received_mono_ns`。当事件指向最近 4096 张采集帧之一时，追加 `capture_to_return_ms`，表示从本机拿到相机 JPEG 或发布回放 JPEG，到收到事件的耗时。帧范围取末帧，`message` 事件的这项测量也进入摘要。推理时间等阶段指标由对应处理端测量后通过 `metric` 回传。

接收、订阅和日志各自使用有界队列。接收和日志队列满时丢弃新事件，慢订阅者的队列满时替换最旧事件。日志由后台线程分批追加，采集和转发无需等待这些消费者。

## 放到模型服务器

各适配器可以共用服务器上的同一个仓库目录，各自使用对应的模型、权重和 Python。可以把本仓库克隆到 `$REMOTE_DIR`，也可以从本机复制运行所需的文件。

```bash
remote_dir_arg=$(printf '%q' "$REMOTE_DIR")
tar --exclude='__pycache__' -cf - README.md pyproject.toml src | \
  ssh -p "$SSH_PORT" "$SSH_USER@$SSH_HOST" \
  "mkdir -p $remote_dir_arg && tar -xf - -C $remote_dir_arg"
```

在模型环境中运行 `python -m pip install -e "$REMOTE_DIR"` 可以安装本包。下面的启动命令通过 `PYTHONPATH` 直接使用源码，需要模型环境已安装适配器依赖。

## 接入 Dispider

`esp32-dispider` 运行在模型机器的 Dispider Python 环境中。它与采集器独立运行，复用公开的 `DispiderStreamingAdapter` 接口。通过 `--repo` 选择模型源码，通过 `--model` 选择本地权重。独立安装时用模型环境的 Python 执行 `python -m pip install '.[dispider]'`。

在服务器上进入仓库目录，用 Dispider 环境的 Python 运行。`--repo` 和 `--model` 指向上游源码和本地权重。下面使用论文中的均匀采样对照，每 16 秒采 16 帧，按每秒一帧的间隔取样。每条评测连接保留窗口历史，结束时处理最后一个未满窗口。[Dispider 论文](https://openaccess.thecvf.com/content/CVPR2025/papers/Qian_Dispider_Enabling_Video_LLMs_with_Active_Real-Time_Interaction_via_Disentangled_CVPR_2025_paper.pdf#page=7)

```bash
cd "$REMOTE_DIR"
PYTHONPATH="$REMOTE_DIR/src${PYTHONPATH:+:$PYTHONPATH}" HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
  "$DISPIDER_PYTHON" -m esp32_collector.dispider_adapter \
  --repo "$DISPIDER_REPO" --model "$DISPIDER_MODEL" \
  --window-seconds 16 --max-windows 0 --decision-kv-cache auto \
  --prompt 'Describe what you see and what people are doing.'
```

模型就绪后，在本机终端建立 SSH 转发，并在另一终端启动采集器。相机换网后更新 `ESP32_HOST`。

```bash
ssh -N -o ExitOnForwardFailure=yes -p "$SSH_PORT" \
  -L 127.0.0.1:18139:127.0.0.1:8139 "$SSH_USER@$SSH_HOST"
```

```bash
"$VENV/bin/esp32-collector" \
  --mode mjpeg --camera-url "http://$ESP32_HOST:81/stream" \
  --publish-url ws://127.0.0.1:18139/ingest --events-log "$EVENTS_DIR/dispider.jsonl"
```

适配器用源帧时间戳驱动模型。默认每 16 秒一个窗口，可用 `--window-seconds` 调整。每个窗口均分成 16 段，取最接近各段中点的帧。未满窗口以收到的最后一帧为终点，按实际长度重新均分。源帧稀疏时，相邻采样点可能选中同一帧。适配器保留当前窗口的 JPEG 引用，只解码入选帧。推理期间仍可收帧。队列最多留 24 帧，满后保留最新帧，`GET /health` 显示丢帧和推理计数。

每个完成的窗口回传 `window_processed`、`decision_score` 和 `window_inference`。这个耗时包含入选 JPEG 的解码、模型推理以及触发后的回答生成。模型生成文字时还会回传 `message`。事件关联入选的首末源帧，便于在本机查看 `capture_to_return_ms`。打开 `http://127.0.0.1:8090/event-view` 可看这些事件。

一份模型接受一路会话，断线重连时重置视频状态。默认 `--max-windows 0`，同一连接保留窗口历史。追问会保留已采样窗口和真实对话，只为新问题重建 Decision 状态。默认 16 帧、16 秒固定窗口对应论文的均匀采样对照。论文主设置使用场景分段和异步 Reaction。当前适配器的 `window_inference` 计入解码、Decision 和触发后的 Reaction，也包含追问引起的 Decision 重建。[Dispider 论文](https://openaccess.thecvf.com/content/CVPR2025/papers/Qian_Dispider_Enabling_Video_LLMs_with_Active_Real-Time_Interaction_via_Disentangled_CVPR_2025_paper.pdf)

### OVO-Bench 作答模式

在云端启动命令末尾添加 `--mode ovo-bench`。通过隧道查询 `/health` 时，`mode` 应为 `ovo-bench`。本机沿用「数据集评测」中的 `esp32-eval run --pipeline dispider` 和 `esp32-eval score`，可以用 `--view-port 8090` 查看实时回传。

每条评测连接保留该用例的全部采样窗口。回放抵达标注时点后，适配器先补齐最后一个窗口，再直接让 Reaction 生成一次答案。小模型仍用于生成视觉时序表征，Decision 发言判定和其 KV 缓存均跳过。默认启动模式 `streaming` 继续用于相机和普通回放。

这个模式参考了官方评测对每个截断片段单独调用 Reaction 的做法，采用本项目的流式采样和离线计分。[Dispider 官方 OVO-Bench 评测说明](https://github.com/Mark12Ding/Dispider/blob/master/docs/OVOBENCH_EVALUATION.md)

## 接入 ProAssist

`esp32-proassist` 与 Dispider 共用 `/ingest` 二进制上行和 JSON 事件下行。ProAssist 按源帧时间戳每秒最多取 2 帧，`--fps` 可调整。模型在线程中处理帧，等待队列只保留最新一帧。

在当前 0.1 卡模式下，可用 `--vision-check` 加载 ProAssist I5 的 SigLIP 视觉塔，检查真实帧的 JPEG 解码、视觉编码和事件回传。云端返回关联了源 `frame_id` 的 `frame_processed` 状态及 `frame_inference` 耗时，事件的 `mode` 为 `vision-check`。此模式的验收结果是状态和指标回传。

把本仓库放到服务器任意目录（见「放到模型服务器」），再在已有的 ProAssist 环境中启动适配器。该环境应已有 ProAssist 依赖和离线模型缓存。

```bash
cd "$REMOTE_DIR"
PYTHONPATH="$REMOTE_DIR/src${PYTHONPATH:+:$PYTHONPATH}" OMP_NUM_THREADS=2 \
  "$PROASSIST_PYTHON" -m esp32_collector.proassist_adapter \
  --repo "$PROASSIST_REPO" --model "$PROASSIST_MODEL" --vision-check
```

在本机两个终端分别建立 SSH 转发并启动采集器。相机换网后更新 `ESP32_HOST`。若另一个采集器已占用 8090，可加 `--port 8091`。

```bash
ssh -N -o ExitOnForwardFailure=yes -p "$SSH_PORT" \
  -L 127.0.0.1:18140:127.0.0.1:8140 "$SSH_USER@$SSH_HOST"
```

```bash
"$VENV/bin/esp32-collector" \
  --mode mjpeg --camera-url "http://$ESP32_HOST:81/stream" \
  --publish-url ws://127.0.0.1:18140/ingest --events-log "$EVENTS_DIR/proassist.jsonl"
```

打开 `http://127.0.0.1:8090/event-view` 查看回传，也可以在 `http://127.0.0.1:18140/health` 查看云端 `frames_processed` 等计数。日志中的 `capture_to_return_ms` 从本机读完 JPEG 起算。

显存充足时，去掉 `--vision-check` 启用完整 ProAssist I5。默认从系统消息开始，实时任务可以用 `--prompt` 提供初始用户指令。完整模式回传 `not_talk_probability`，生成文字时发送 `message`。`--context-tokens` 默认 4096，接近预算时沿用官方进度摘要生成方法，用摘要续接上下文。摘要生成开销计入 `frame_inference`。

## 接入最近帧问答模型

`esp32-window` 实现 SimpleStream 的最近帧策略。它按源时间戳采样，默认 1 fps，每个会话保留最近 4 帧。收到文字提问时锁定已到达的窗口，同一问题只生成一次，回答关联请求 ID 和所用帧范围。后续问题使用各自到达时的窗口。适用于需要图片和文字问题的模型，可以换用实现 `answer(images, question)` 的推理后端。

在模型服务器的 Python 环境中先安装与 CUDA 匹配的 PyTorch 和 torchvision，再安装最近帧问答依赖。下面的 `QWEN_MODEL` 可换为本地的 Qwen3-VL-4B-Instruct、Qwen3-VL-8B-Instruct、Qwen2.5-VL-7B-Instruct 或 Qwen3.5-4B 权重目录。

```bash
python -m pip install -e "${REMOTE_DIR}[window]"
esp32-window --model "$QWEN_MODEL" --window-frames 4 --fps 1 --port 18144
```

使用现有 SSH 转发方式把本机 18144 转发到模型服务器的 18144。本机采集器将 `--publish-url` 指向 `ws://127.0.0.1:18144/ingest`，通过 `/event-view` 提问。服务端的窗口和采样率决定模型看到哪些上传帧。上传帧率、分辨率和 JPEG 质量在采集器侧设定。

使用同一个已加载的模型比较多个参数组合时，可在评测命令中覆盖窗口设置。每组参数保存到独立的 JSONL。

```bash
"$VENV/bin/esp32-eval" run \
  --dataset ovo-bench --manifest "$DATASET_DIR/ovo-bench/curated_manifest.json" \
  --pipeline window --publish-url ws://127.0.0.1:18144/ingest \
  --window-frames 4 --window-fps 1 --replay-fps 2 \
  --max-video-side 384 --jpeg-quality 60 \
  --output "$EVENTS_DIR/qwen-window-4f.jsonl"
```

`window` 评测可用 OVO-Bench 或 HoloAssist，在标注时点收到截止帧后提问。记录包含上传参数、模型窗口设置、帧范围、模型推理时间和提问到回答的延迟。复现论文分数时，使用官方题集、采样和评分脚本。[SimpleStream](https://github.com/EvolvingLMMs-Lab/SimpleStream)

给 `esp32-eval run --pipeline window` 加 `--replay-mode checkpoint`，即可直接取每题截止时点之前最近的已采样帧，送完后立即提问。两级采样仍沿用源时间戳和原采样网格。检查点模式在报告中记录每题上传量和回答延迟，使用单独的 JSONL。

用上一轮的固定子集在 2 fps 下扫五档尺寸时，可以沿用 Qwen 的 SSH 隧道（本机端口 28144）运行：

```bash
.venv/bin/python benchmarks/run-qwen-ovo-resolution.py --replay-mode checkpoint
```

`--replay-mode last-frame` 每题只发送截止时点之前最后一张源帧，按原视频时间戳定位。尺寸扫档脚本在这个模式下默认测试 256、192、128 和 96 像素。

### EgoSchema 全片均匀采样

`--dataset egoschema` 读取官方的 `questions.json` 和同目录的 `subset_answers.json`，视频放在 `videos/<q_uid>.mp4`。离线评分使用公开的 500 道五选一题。下面以 Qwen3-VL-8B-Instruct 对齐 ActiveEye 表 2 的 32 帧预算。论文的表 2 使用 LLaVA-OV-7B。 [EgoSchema 评测说明](https://github.com/egoschema/egoschema#benchmarking-on-egoschema) · [ActiveEye 表 2](https://ora.ox.ac.uk/objects/uuid%3A0f8b5d71-8e44-43bf-b552-fc3ba25c876c/files/scz30pw303#page=16)

云端用本版本的采集协议启动上述 Qwen 服务，完整题干和选项可超过旧版的 1000 字符上限。建立 SSH 隧道后，本机 28144 转发到云端 18144。回放在全片按时间均匀抽 32 帧，中心裁剪为 384 × 384，发完后提问一次。用 `--limit 5` 验证链路，去掉该参数可评测全部 500 题。

```bash
RUN_DIR="$EVENTS_DIR/qwen-egoschema-uniform32-384-q60"
"$VENV/bin/esp32-eval" run --dataset egoschema --manifest "$DATASET_DIR/egoschema/questions.json" \
  --pipeline window --replay-mode uniform --window-frames 32 --window-fps 30 \
  --crop-video-side 384 --jpeg-quality 60 --settle-seconds 120 \
  --publish-url ws://127.0.0.1:28144/ingest --limit 5 --resume \
  --output "$RUN_DIR/records.jsonl" &&
"$VENV/bin/esp32-eval" score "$RUN_DIR/records.jsonl" --output "$RUN_DIR/report.json"
```

用 `--window-frames 16` 或 `8` 做帧数对比，用 `--crop-video-side 256` 或 `192` 做上传分辨率对比，每档使用独立输出目录。每组复用同一批题和 JPEG 质量。这里的 `--window-fps 30` 是服务端的采样上限，用来保留已经选好的帧。当前 Qwen3-VL-8B 权重的图像处理器设有 65,536 像素下限，低于 256 × 256 的方形输入会先被放大。报告记录五选一准确率、每题上传字节、模型推理时间和提问到回传的延迟。

ActiveEye 表 3 使用 384 × 384、4 fps 的固定采样上传，并在视觉编码后对特征做空间下采样。三分钟视频按 4 fps 会产生约 720 帧。对齐这组实验需要支持按块编码、特征下采样和整段特征问答的后端。若同时比较论文功耗，还需采集端的功耗测量。 [ActiveEye 表 3](https://ora.ox.ac.uk/objects/uuid%3A0f8b5d71-8e44-43bf-b552-fc3ba25c876c/files/scz30pw303#page=17)

### EgoSchema 视觉选帧与混合画质

在回放机器上安装 `"$VENV/bin/python" -m pip install -e '.[selection]'`。选帧只使用源视频，不读取问题、选项或答案。云端沿用 Qwen 的 `--window-input image` 模式，无需安装选帧依赖。沿用上文的 SSH 隧道，下面的命令只测一道题。

```bash
RUN_DIR="$EVENTS_DIR/egoschema-residual-diff-16f-64-384"
"$VENV/bin/esp32-eval" run --dataset egoschema --manifest "$DATASET_DIR/egoschema/questions.json" \
  --pipeline window --replay-mode uniform --window-frames 16 --window-fps 30 \
  --candidate-fps 4 --frame-selector flow-residual --quality-policy diff \
  --low-side 64 --high-side 384 --high-frames 2 --jpeg-quality 60 \
  --publish-url ws://127.0.0.1:28144/ingest --settle-seconds 120 --limit 1 --resume \
  --output "$RUN_DIR/records.jsonl" &&
"$VENV/bin/esp32-eval" score "$RUN_DIR/records.jsonl" --output "$RUN_DIR/report.json"
```

`--replay-mode uniform` 提供固定总帧数和一次整段问答。`--frame-selector` 决定实际发送时刻。`--candidate-fps` 是本地分析频率，默认 4。服务端的 `--window-fps` 应足够高，避免再次丢弃相邻入选帧。

| 选帧方法 | 规则 |
|---|---|
| `uniform` | 保留原均匀采样的精确时间点。计算运动时与约一个候选间隔前的源帧比较。 |
| `diff` | 选每段 128×128 灰度图平均绝对差最大的候选帧。 |
| `diff-trigger` | 取每段首次超过历史阈值的帧，未触发时取段尾。阈值为过去约 4 秒归一化帧差的中位数加上 `max(2 × MAD, 0.02)`。 |
| `flow` / `flow-residual` | 追踪最多 64 个角点，按稀疏 LK 位移幅值的第 75 百分位选段内峰值。后者先减去全局中位位移。 |
| `diversity` | 用 4×4 分块 RGB 均值表示图像。首段选中间帧，之后每段选择距离已选帧集合最远的候选。 |
| `kmeans` | 对全片分块 RGB 特征做确定性 K-Means，选各簇中心附近的真实帧，按时间排序。重复画面导致空簇时按时间间隙补齐。 |

分段方法按总帧数均分视频，每段取一帧，候选充足时与上帧至少间隔 1 秒。默认 `--quality-policy fixed` 全部使用同一画质，此时去掉 `--high-side` 和 `--high-frames`。`--low-side` 是 `--crop-video-side` 的别名。启用选帧或混合画质时默认基础边长 128，高清边长 384。

混合画质将入选帧按时间顺序分为 `--high-frames` 组，每组升级一帧。用 `--quality-policy uniform` 升级组内中间帧作为对照，或用 `diff`、`flow`、`flow-residual`、`diversity` 升级组内相应分数最高的帧。全零时取中间帧。只比较画质分配时固定 `--frame-selector uniform`。每种设置使用独立输出文件，`--resume` 会校验参数。

这是离线回放。第一遍解码做筛选，第二遍按入选时间戳从原图裁剪并编码 JPEG，不会将低清 JPEG 放大成高清。记录中 `selection` 包含候选数、逐帧边长、可用的分数和 JPEG 字节数，顺序与 `frame_times_ns` 一致。报告的 `selection_ms` 含第一遍解码，`replay_ms` 还包括第二遍解码、编码及上传。用 `transport.media_bytes_per_question` 比较含协议头的实际媒体字节数。该实验不测量设备功耗和切换采集分辨率的延迟。

### EgoSchema 云端单机 B0–B8

云端运行目录为 `~/esp32sense/collector-egoschema`，视频和题库位于 `~/datasets/egoschema`。脚本默认用 `~/.venvs/collector-window/bin/python`，优先加载当前项目的 `src` 和 `deps`。其他机器可以用 `PYTHON` 指定安装了 `.[selection,window]` 的解释器，并通过 `--root` 和 `--model` 指定数据与权重目录。

| 编号 | 选帧 | 画质分配 |
|---|---|---|
| B0–B4 | 依次为均匀、分段最大帧差、LK 光流、残差光流、特征去重 | 8 帧 × 256px |
| B5–B7 | 同一组 16 个均匀时刻 | 14 帧 × 64px，2 帧 × 384px，依次按固定位置、帧差、光流分配高清 |
| B8 | 同 B6，高清位置也相同 | 14 帧 × 128px，2 帧 × 384px |

每段视频解码一次，四个 CPU 进程并行准备不同视频，GPU 只加载一次 Qwen3-VL-8B-Instruct。候选频率 4fps，JPEG Q60。每组分别封包、解包并独立问答，直接在进程内调用模型。无需启动 WebSocket 服务或 SSH 隧道。报告里的字节数是按现有协议封装后的大小，未经过网络。

```bash
cd ~/esp32sense/collector-egoschema
# 仅小测
bash benchmarks/run-egoschema-baselines.sh --limit 8
# 全量 500 题，断开 SSH 后继续运行
mkdir -p logs
tmux new-session -d -s ego-b0-b8 'bash benchmarks/run-egoschema-baselines.sh --full >> logs/full.log 2>&1'
tail -f logs/full.log
```

未指定 `--full` 时默认仅跑 3 题。正式输出为 `logs/egoschema-B0-B8-full/`，与小测分开。每次回答后写入对应组的 `records.jsonl`。中断后重新执行同一命令会跳过已完成的题目与组别。运行结束生成各组 `report.json` 和总表 `summary.json`。换配置时使用新的 `--output` 路径。可用 `--workers` 调整预处理并行度。单题 `shared_prepare_s` 由九组共享，不能按组累加。`timing.json` 记录最近一次实际执行推理的耗时，含模型加载和流水线启动开销。

### Qwen 主动辅助与 ProAssist 评测

Qwen 主动模式按源视频时间触发检查。每次根据已看到的画面、对话和任务摘要决定等待、回应用户或主动提供帮助，并指定下次检查的间隔和要观察的内容。新用户消息进入同一会话，并触发下一次有画面的检查。采集帧率由回放参数固定。[Foresight](https://arxiv.org/abs/2610.03123)

主动模式默认使用 Qwen3-VL 增量 KV。每张入选的图片只做一次视觉编码并写入会话缓存。检查时复用缓存，生成结束后移除临时计划的 token。达到 `--kv-cache-tokens` 的常驻预算后开始新的视觉缓存段，对话和任务摘要继续传递。临时检查的提示与输出另占一部分上下文。采集仍在后台接收并排队，缓存写入与检查由同一推理线程执行。可用 `--proactive-context window` 跑先前的滑窗对照。

云端运行以下命令，`QWEN_MODEL` 指向本地权重。通过现有 SSH 隧道访问对应端口。

```bash
esp32-window --mode proactive --model "$QWEN_MODEL" --port 18144 \
  --fps 2 --window-frames 4 --check-seconds 1 --max-check-seconds 4 --kv-cache-tokens 4096
```

增加 `--min-check-seconds 2` 可在维持 2 fps 视觉输入时，把模型发起的检查限制为至少间隔 2 秒。新用户消息仍会触发下一次有画面的检查。`--check-seconds` 用于模型没有给出有效间隔时的兜底。改变检查间隔后，用单独的输出目录比较延迟、丢帧和 ProAssist 得分。

主动 KV 默认使用两阶段检查：`--decision-mode probe` 先用一次短 logit 探针判断是否发言，只有达到 `--speak-threshold`（默认 0.5）才生成回复；主动发言后需等探针降到 `--rearm-threshold`（默认 0.3）才重新启用。`--clip-frames 2` 把相邻两帧作为视频片段写入 KV，避免检查边界丢帧。可用 `--decision-mode json` 回到完整计划输出。窗口模型另有 `--window-input image|video` 选择输入格式。

本机运行公开 test 中的 HoloAssist 小测集，使用 ProAssist 原有的 2 fps Arrow 和用户对话时间。示例用本机端口 28144 转发云端 18144。

```bash
RUN_DIR="$EVENTS_DIR/qwen-proactive-proassist-small-kv"
"$VENV/bin/esp32-eval" run --dataset proassist --split test --subset holoassist \
  --manifest "$PROASSIST_MANIFEST" --case-list benchmarks/proassist-holoassist-small-test.txt \
  --pipeline qwen-proactive --publish-url ws://127.0.0.1:28144/ingest \
  --settle-seconds 30 --resume --output "$RUN_DIR/records.jsonl" &&
"$VENV/bin/esp32-eval" score "$RUN_DIR/records.jsonl" --quick --output "$RUN_DIR/quick-report.json"
```

使用前面的 ProAssist 离线评分命令对 `"$RUN_DIR/records.jsonl"` 计分，可得到 `proassist_official`。按原视频时间测试时可增加 `--proassist-source-manifest` 并用 `proassist_source` 比较。日志中的 `window_processed` 记录发言决策、下一次检查间隔、已写入缓存的帧数和缓存换段次数。报告的 `kv_prefill_ms_since_check` 统计两次检查之间的累计预填充耗时，`window_inference` 记录检查耗时。主动发言关联所见的帧，回应用户的消息还关联请求 ID。

主动模式沿用 `EvaluationCase` 的视频、定时用户消息和目标定义，也接受 OVO-Bench 与 HoloAssist 回放。增加新的主动辅助数据集时，按该数据集的输入时点和计分规则接入。

## 接入 OpenGlass

云端运行 OpenGlass 适配器、Piper 和原版 MiniCPM-o Gateway。本机运行采集器，经 SSH 隧道上传 ESP32 音视频并接收字幕和语音。适配器将 16 kHz PCM 按秒分块，为每段匹配 JPEG，然后送入 Gateway 的 `/v1/realtime?mode=video`。

### 准备云端目录

`OPENGLASS_DIR` 指向含 `serve.py`、模型和编译产物的 MiniCPM-o Gateway 部署目录。`OPENGLASS_RUNTIME` 指向含 `text_microphone.py` 的目录，例如 OpenGlass 源码中的 `runtime/openglass_omni`。Piper 的 `.onnx` 模型和同名 `.onnx.json` 配置放在一起。

Gateway 通过 `PYTHONPATH` 读取运行时目录，适配器通过 `--openglass-runtime` 读取同一目录。

### 启动云端服务

以下参数用于服务器的 24 GB 全卡。登录服务器后，在一个终端启动原版模型，等到它打印 `READY`。

```bash
cd "$OPENGLASS_DIR"
PYTHONPATH="$OPENGLASS_RUNTIME${PYTHONPATH:+:$PYTHONPATH}" \
  "$OPENGLASS_PYTHON" -u serve.py \
  --layers 99 --ctx 4096 --tts-layers -1 --token2wav-device gpu:0
```

在另一个服务器终端启动适配器。Piper 在云端将文字问题合成为 PCM，送进原版双工会话。

```bash
cd "$REMOTE_DIR"
PYTHONPATH="$REMOTE_DIR/src${PYTHONPATH:+:$PYTHONPATH}" \
  "$OPENGLASS_PYTHON" -u -m esp32_collector.openglass_adapter \
  --gateway "$GATEWAY_URL" \
  --gateway-ca "$GATEWAY_CA" \
  --piper-model "$PIPER_MODEL" \
  --openglass-runtime "$OPENGLASS_RUNTIME" \
  --prompt '你是智能眼镜助手。听到用户的问题时，结合当前画面用中文简短回答。只描述清楚可见的内容。用户没有提问时保持安静。'
```

### 启动本机隧道和采集器

在本机两个终端分别运行以下命令，保持运行。相机换网后更新 `ESP32_HOST`。

```bash
ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=20 -p "$SSH_PORT" \
  -L 127.0.0.1:18141:127.0.0.1:8141 "$SSH_USER@$SSH_HOST"
```

```bash
PYTHONPATH=src "$VENV/bin/python" -m esp32_collector \
  --fps 1 --camera-timeout 4 --camera-url "http://$ESP32_HOST/capture" \
  --audio-url "ws://$ESP32_HOST/ws_audio_v2" \
  --publish-url ws://127.0.0.1:18141/ingest \
  --port 8091 --events-log "$EVENTS_DIR/openglass-cloud.jsonl"
```

打开 `http://127.0.0.1:8091/event-view`。看到 `ready` 后可以对 ESP32 麦克风说话，或在页面发文字。适配器在模型恢复监听时回传整轮字幕，点击「播放模型语音」可播放 24 kHz 回传音频。用 `http://127.0.0.1:18141/health` 查看云端收帧、音频和回答计数。

## 发送遇到积压时

采集循环复用 HTTP 会话。JPEG 默认原样通过 WebSocket 发送，每帧只封包一次。每个本地订阅者和远端连接有自己的单帧队列，队列满时用最新帧替换排队的旧帧。发送超时后关闭该连接，远端连接会重试。消费者可通过帧号跳变统计到达自己这一路的丢帧情况。

本机测试使用模拟快照及 MJPEG 摄像头、模拟远端接收器和阻塞的发送端。

```bash
"$VENV/bin/python" -m unittest discover -s tests -v
```
