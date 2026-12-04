# ESP32 图像采集器

独立的 Python 采集程序。它从 ESP32 采集图像和音频，也可以回放本地视频，再通过 WebSocket 发送带会话标识、序号和时间戳的媒体数据。

## 在本机运行

在本目录创建环境并安装包。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

使用固件的 `/capture` 快照接口。将示例 IP 换成 ESP32 当前的地址。默认每秒最多发起两次取图请求，`--fps` 可调整目标频率。

```bash
.venv/bin/esp32-collector --camera-url http://10.19.37.111/capture
```

使用固件的连续 MJPEG 流时，按相机提供的速率转发。采集器按每一部分的 `Content-Length` 收齐 JPEG 后立即发送，可以在下一帧的分隔符到达前发出当前帧。

```bash
.venv/bin/esp32-collector \
  --mode mjpeg --camera-url http://10.19.37.111:81/stream
```

客户端订阅 `ws://127.0.0.1:8090/frames`。如有远端接收服务，启动时加 `--publish-url`，传入接受同一协议的 WebSocket URL。采集器会主动建立连接并在断开后重连。本地订阅和远端发送可以同时使用。

```bash
curl http://127.0.0.1:8090/health
```

`/health` 返回成功取到的帧数和 JPEG 总字节数、采集错误数、距上一帧的时间、订阅数、被替换的排队帧数，以及远端连接状态。服务默认监听回环地址，通过 `--bind` 和 `--port` 可调整。

## 回放本地视频和数据集

在已有环境中安装回放依赖。`--replay` 可以直接接收视频文件，也可以接收 JSON 清单。

```bash
.venv/bin/python -m pip install -e '.[replay]'
.venv/bin/esp32-collector --replay /path/to/recording.mp4
```

清单是一个 JSON 数组，每个条目的 `rel_path` 指向相对于清单目录的视频文件。清单有多条记录时，用 `--clip` 传入选中条目的完整 `rel_path`。每次启动回放一个片段。

```bash
.venv/bin/esp32-collector \
  --replay /media/lc/T7/datasets/holoassist/curated_manifest.json \
  --clip videos/R0027-12-GoPro/Export_py/Video_pitchshift.mp4

.venv/bin/esp32-collector \
  --replay /media/lc/T7/datasets/ovo-bench/curated_manifest.json \
  --clip videos/perception_test/video_10064.mp4 \
  --publish-url ws://127.0.0.1:18141/ingest
```

回放按媒体时间戳以原速发送 JPEG。配置 `--publish-url` 时，首次连上远端后开始回放，文件有音轨时自动上传 16 kHz 单声道 PCM。只在本机回放时，首个 `/frames` 订阅者连上后开始。到达文件末尾后服务继续接收回传，`/health` 的 `replay_state` 为 `finished`。如果解码失败，`replay_error` 显示原因。回放使用现有实时队列，连接中断和处理积压可能造成丢帧。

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
.venv/bin/python - <<'PY'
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

本机可从 `/event-view` 发送文字，也可调用 `POST /input`。请求体为 `{"text":"新任务"}`，可附带 `request_id`。HTTP 202 表示进入本机发送队列。模型端实际处理后，通过 `status` 返回同一个 `request_id` 及 `input_applied` 或 `input_rejected`。断线时清空未发送的文字，避免自动在新会话重复执行。Dispider 和 ProAssist 从下一张处理帧开始使用新任务，并重置模型历史。

用 `--audio-url ws://ESP32_IP/ws_audio_v2` 启用麦克风。PCM 走 WebSocket 二进制消息，仍是 4 字节大端头长度、JSON 和原始字节。帧头包含 `kind: "audio"`、`stream_id`、`audio_seq`、`timestamp_ns`、`encoding: "s16le"`、`sample_rate: 16000` 和 `channels: 1`。采集器将设备时间戳映射到 JPEG 使用的本机单调时钟，结合音频包序号处理同时间戳的批次和缺包。音频按顺序排队，队列满时拒收新包，`/health` 显示缺包和丢弃计数。Dispider 和 ProAssist 只消费图像和文字。

## 接收模型结果

`--publish-url` 建立的 WebSocket 是双向的。采集器发送上述二进制帧，模型服务或中间层在同一条连接上用 WebSocket 文本消息回传 JSON 事件。`--events-log` 可选，将接收的标准化事件追加到 JSONL 文件。

```bash
.venv/bin/esp32-collector \
  --mode mjpeg --camera-url http://10.19.37.111:81/stream \
  --publish-url ws://MODEL_HOST:PORT/ingest \
  --events-log logs/events.jsonl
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

## 接入 Dispider

`esp32-dispider` 运行在模型机器的 Dispider Python 环境中。它与采集器独立运行，复用公开的 `DispiderStreamingAdapter` 接口。通过 `--repo` 选择模型源码，通过 `--model` 选择本地权重。独立安装时用模型环境的 Python 执行 `python -m pip install '.[dispider]'`。

`n1` 上的部署目录包含独立依赖和已校验的上游源码副本。以下命令使用该副本、单卡和 5 秒窗口。

```bash
cd ~/streaming-video-projects/Dispider-adapter
PYTHONPATH="$PWD/src:$PWD/deps" HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
  ~/miniforge3/envs/dispider/bin/python -m esp32_collector.dispider_adapter \
  --repo "$PWD/Dispider-upstream" --model "$HOME/streaming-video-models/Dispider" \
  --window-seconds 5 --prompt 'Describe what you see and what people are doing.'
```

模型就绪后，在本机终端建立 SSH 转发，并在另一终端启动采集器。将相机 IP 换成当前的地址。

```bash
ssh -N -o ExitOnForwardFailure=yes -p 20414 \
  -L 127.0.0.1:18139:127.0.0.1:8139 u2023212739@10.160.17.102
```

```bash
.venv/bin/esp32-collector \
  --mode mjpeg --camera-url http://10.131.89.111:81/stream \
  --publish-url ws://127.0.0.1:18139/ingest --events-log logs/dispider.jsonl
```

适配器用源帧时间戳驱动模型。默认每 16 秒一个窗口，可用 `--window-seconds` 调整，窗口由上游采样 16 帧。适配器只解码入选的 JPEG，并用单独的线程运行模型。推理期间仍可收帧。队列最多留 24 帧，满后保留最新帧，`GET /health` 显示丢帧和推理计数。

每个完成的窗口回传 `window_processed`、`decision_score` 和 `window_inference`。这个耗时包含入选 JPEG 的解码、模型推理以及触发后的回答生成。模型生成文字时还会回传 `message`。事件关联入选的首末源帧，便于在本机查看 `capture_to_return_ms`。打开 `http://127.0.0.1:8090/event-view` 可看这些事件。

一份模型接受一路会话，断线重连时重置视频状态。默认每 16 个窗口重置一次会话和上下文，`--max-windows` 可调整。模型权重在适配器进程中持续驻留，直至进程退出。

## 接入 ProAssist

`esp32-proassist` 与 Dispider 共用 `/ingest` 二进制上行和 JSON 事件下行。ProAssist 按源帧时间戳每秒最多取 2 帧，`--fps` 可调整。模型在线程中处理帧，等待队列只保留最新一帧。

在当前 0.1 卡模式下，可用 `--vision-check` 加载 ProAssist I5 的 SigLIP 视觉塔，检查真实帧的 JPEG 解码、视觉编码和事件回传。云端返回关联了源 `frame_id` 的 `frame_processed` 状态及 `frame_inference` 耗时，事件的 `mode` 为 `vision-check`。此模式的验收结果是状态和指标回传。

从本机的 `esp32-collector` 目录同步适配器到服务器已有的 ProAssist 部署目录。

```bash
tar -C src --exclude='__pycache__' -cf - esp32_collector | \
  ssh -p 20414 u2023212739@10.160.17.102 \
  'cd ~/streaming-video-projects/ProAssist-deployment && mkdir -p collector-src && tar -xf - -C collector-src'
```

在服务器启动适配器。部署环境已有 ProAssist 依赖和离线模型缓存。

```bash
cd ~/streaming-video-projects/ProAssist-deployment
source env.sh
PYTHONPATH="$PWD/collector-src" OMP_NUM_THREADS=2 \
  python -m esp32_collector.proassist_adapter \
  --repo ../ProAssist --model "$PROASSIST_CHECKPOINT" --vision-check
```

在本机两个终端分别建立 SSH 转发并启动采集器。相机地址变化时，替换 `--camera-url`。若另一个采集器已占用 8090，可加 `--port 8091`。

```bash
ssh -N -o ExitOnForwardFailure=yes -p 20414 \
  -L 127.0.0.1:18140:127.0.0.1:8140 u2023212739@10.160.17.102
```

```bash
.venv/bin/esp32-collector \
  --mode mjpeg --camera-url http://10.131.89.111:81/stream \
  --publish-url ws://127.0.0.1:18140/ingest --events-log logs/proassist.jsonl
```

打开 `http://127.0.0.1:8090/event-view` 查看回传，也可以在 `http://127.0.0.1:18140/health` 查看云端 `frames_processed` 等计数。日志中的 `capture_to_return_ms` 从本机读完 JPEG 起算。

显存充足时，去掉 `--vision-check` 启用完整 ProAssist I5，使用 `--prompt` 设置任务。完整模式还会回传 `not_talk_probability`，模型生成非空文字时发送 `message`。适配器在断线或达到 `--context-tokens` 的预算时重置对话。

## 接入 OpenGlass

云端运行 OpenGlass 适配器、Piper 和原版 MiniCPM-o Gateway。本机运行采集器，经 SSH 隧道上传 ESP32 音视频并接收字幕和语音。适配器将 16 kHz PCM 按秒分块，为每段匹配 JPEG，然后送入 Gateway 的 `/v1/realtime?mode=video`。

### 首次准备云端目录

服务器已有 [OpenGlass 原版部署](../openglass-native/README.md)。以下命令在本机工作区根目录执行，把适配器同步到独立的部署目录。目录复用服务器已有的模型、编译产物和 Python 环境。

```bash
ssh -p 20414 u2023212739@10.160.17.102 'bash -se' <<'REMOTE'
cd ~/esp32sense/openglass-native
mkdir -p collector-deployment/collector-src
cp -p serve.py model-manifest.json collector-deployment/
if [ ! -e collector-deployment/MiniCPM-o-Demo ]; then
  cp -a MiniCPM-o-Demo collector-deployment/
fi
for dep in models llama.cpp-omni .venv; do
  ln -sfnT "../$dep" "collector-deployment/$dep"
done
REMOTE

tar -C esp32-collector/src --exclude='__pycache__' -cf - esp32_collector | \
  ssh -p 20414 u2023212739@10.160.17.102 \
  'tar -xf - -C ~/esp32sense/openglass-native/collector-deployment/collector-src'
```

### 启动云端服务

以下参数用于服务器的 24 GB 全卡。登录服务器后，在一个终端启动原版模型，等到它打印 `READY`。

```bash
cd ~/esp32sense/openglass-native/collector-deployment
PYTHONPATH="$HOME/esp32sense/OpenGlass/runtime/openglass_omni" \
  .venv/bin/python -u serve.py \
  --layers 99 --ctx 4096 --tts-layers -1 --token2wav-device gpu:0
```

在另一个服务器终端启动适配器。Piper 在云端将文字问题合成为 PCM，送进原版双工会话。

```bash
cd ~/esp32sense/openglass-native/collector-deployment
PYTHONPATH="$PWD/collector-src:$HOME/esp32sense/OpenGlass/runtime/openglass_omni" \
  .venv/bin/python -u -m esp32_collector.openglass_adapter \
  --gateway-ca certs/cert.pem \
  --piper-model models/piper-zh/zh_CN-huayan-medium.onnx \
  --prompt '你是智能眼镜助手。听到用户的问题时，结合当前画面用中文简短回答。只描述清楚可见的内容。用户没有提问时保持安静。'
```

### 启动本机隧道和采集器

在本机两个终端分别运行以下命令，保持运行。相机换网后，更新两个 URL 中的 ESP32 地址。

```bash
ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=20 -p 20414 \
  -L 127.0.0.1:18141:127.0.0.1:8141 u2023212739@10.160.17.102
```

```bash
cd esp32-collector
PYTHONPATH=src python3 -m esp32_collector \
  --fps 1 --camera-timeout 4 --camera-url http://10.131.89.111/capture \
  --audio-url ws://10.131.89.111/ws_audio_v2 \
  --publish-url ws://127.0.0.1:18141/ingest \
  --port 8091 --events-log logs/openglass-cloud.jsonl
```

打开 `http://127.0.0.1:8091/event-view`。看到 `ready` 后可以对 ESP32 麦克风说话，或在页面发文字。适配器在模型恢复监听时回传整轮字幕，点击「播放模型语音」可播放 24 kHz 回传音频。用 `http://127.0.0.1:18141/health` 查看云端收帧、音频和回答计数。

## 发送遇到积压时

采集循环复用 HTTP 会话。JPEG 原样通过 WebSocket 发送，每帧只封包一次。每个本地订阅者和远端连接有自己的单帧队列，队列满时用最新帧替换排队的旧帧。发送超时后关闭该连接，远端连接会重试。消费者可通过帧号跳变统计到达自己这一路的丢帧情况。

本机测试使用模拟快照及 MJPEG 摄像头、模拟远端接收器和阻塞的发送端。

```bash
.venv/bin/python -m unittest discover -s tests -v
```
