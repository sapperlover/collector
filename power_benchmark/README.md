# PowerBench 功耗基线

适用本机 XIAO ESP32-S3 Sense、OV3660 和 8 MB Flash。实验固件在 `firmware/PowerBench/`，与 OpenGlass 固件分开。开机仅连接 WiFi 等待指令，摄像头、PDM 和 OTA 默认关闭。实验结束后自动回到待命。旧的 `/capture`、`:81/stream` 和音频接口在此固件下不可用。

## 从这里开始

电脑和板子连接同一个允许设备互访的热点。只在受信任的隔离网络使用，控制请求用本地令牌认证，HTTP、JPEG 和 BLE 通知没有端到端加密。电脑端不保存图片或声音。

```bash
cd /home/lc/esp32sense/collector
export POWERBENCH_HOST=10.181.198.111
pb() { .venv/bin/python -m power_benchmark "$@"; }
pb status
pb list
pb sweep simple --dry-run
pb run B5 --seconds 60
pb run B7 B8 --fps 1 --seconds 60
```

重新打开终端需重新定义 pb，也可直接用 `.venv/bin/python -m power_benchmark`。环境已配置，新环境用 `.venv/bin/python -m pip install -r power_benchmark/requirements.txt`。热点重新分配地址后，用热点设备列表或 115200 串口查看 IP，再修改 POWERBENCH_HOST。此处未修改旧项目的 ESP32_HOST。

每次启动一组任务。最大省电 WiFi 预留 12 秒重新关联，其余常连 WiFi 传图组预留 5 秒准备，BLE 组预留 20 秒发现和订阅，其他组预留 3 秒，等待 START 后开始计时。END 之后会有退出和重新联网时间。期间设备暂停 HTTP 控制，Ctrl+C 只能停止电脑接收，板子仍会按下发的时长结束。默认 WiFi 图像由 ESP32 主动回连电脑，默认临时 TCP 端口，可用 `--port 18090` 固定接收端口。防火墙若拦截，请仅允许板子 IP 访问这个端口。BLE 组需要本机蓝牙已启用，Linux 使用 BlueZ。

## 第六轮无线活跃时间、批传和集中采集（revision 8）

用上面的 `pb` 函数。确认 `pb status` 中 revision ≥ 8、pm_available 和 active_available 均为 true、ota 为 false。固定机位、光照、场景和热点位置，保持蓝牙开启。先用第 15 组检查当前热点，确认收齐 40 帧且 issues 为空。若出现丢帧或晚到，先检查手机热点和电脑的网络状态，保留异常日志。

```bash
pb sweep radio --start-case 15 --end-case 15 --seconds 10
```

正式录波时仅由 PPK2 供电。**先在 nRF Connect 开始录波，确认电流曲线在走**。下面的命令只控制板子和接收端。radio 约 36 分钟，clustered 约 9 分钟。可单独跑 radio。用一个新目录保存每轮结果。

```bash
DIR="power-results/r8-$(date +%Y%m%d-%H%M%S)"
echo "$DIR"
pb sweep radio --seconds 60 --keep-going --output "$DIR/radio.jsonl"
pb sweep clustered --seconds 60 --keep-going --output "$DIR/clustered.jsonl"
```

每组都使用 retain、帧间关 XCLK、麦克风关、CPU 240/80 MHz、相机 20 MHz。WiFi 用同一条 TCP 连接，电脑发起连接，8 槽 PSRAM 队列。BLE 用 4 槽，申请 2M PHY、15 ms 间隔、无固定分片延迟。radio 用 384×384 JPEG Q10。下表前两列对应两个帧率的 case 编号。

| 1 fps | 4 fps | 条件 |
|---|---|---|
| 1 | 13 | B15 离线拍照，自动轻睡 |
| 2 | 14 | B8 拍照并保持连接，MIN 50 ms，自动轻睡，不上传 |
| 3–6 | 15–18 | B8 逐帧，MIN 依次 50、25、15、8 ms，自动轻睡 |
| 7–8 | 19–20 | B8 逐帧，MAX 监听间隔 5，依次 50、8 ms，自动轻睡 |
| 9–10 | 21–22 | B8 均匀采集，分别 2、4 帧一批，MIN 8 ms，自动轻睡 |
| 11 | 23 | B8 连拍 4 帧后集中发送，MIN 8 ms，自动轻睡 |
| 12 | 24 | B10 BLE 逐帧，自动轻睡 |
| 25–26 | 28–29 | B8 逐帧 MIN 50、8 ms，关闭系统轻睡 |
| 27 | 30 | B10 BLE 逐帧，关闭系统轻睡，保留控制器省电 |

clustered 固定 4 fps，系统轻睡开启。1–4 用 384×384 JPEG，5–8 用 128×128 稀疏光流。每段先测离线 B15 均匀、连拍，再测 B8 每 4 帧一批的均匀、连拍，WiFi 均用 MIN 8 ms。光流对相邻采集帧计算，首帧只初始化，首个连拍组发 3 个光流包，跨组也计算。连拍会改变光流的时间跨度和图像内容。

### 单组与结果判读

```bash
pb run B8 --size 384x384 --quality 10 --fps 4 --camera-off retain --idle-mhz 80 \
  --pipeline --queue-depth 8 --wifi-pull --wifi-ps min --wifi-active-ms 8 \
  --gate-xclk --auto-sleep --batch-frames 4 --group-frames 1 --seconds 60
```

- `--wifi-active-ms` 取 8–60，0 表示沿用 SDK 默认值，本构建为 50 ms。限定 B8 MIN/MAX。驱动接口只提供设置，active 记录请求值。收发数据可能刷新计时器，实际射频活跃时长要从波形另行估计。
- `--batch-frames N` 按原节奏采集，积满 N 个包再连续交给 TCP，末批不足时提前提交。N 不能超过队列深度。等待凑批期间能轻睡。首帧额外等待约 (N−1)/fps 秒。bursts 统计应用提交批次，queue_wait_ms 是单帧最长排队时间。旧版 `--wifi-ps burst` 逐帧切换省电并等应答，与多帧批传分开使用。
- `--group-frames N` 在每 N 个采样时隙的第一格连续完成 N 次采集和计算。B8 上传时需 batch=group，B15 可独立设置。4 fps 连拍 4 帧会每秒集中拍一次。min_capture_gap_ms、max_capture_gap_ms 记录板端取帧完成间隔，max_gap_ms 记录电脑收包间隔。评估持续感知时应单列连拍结果。
- rssi_start/end 是 B8 窗口起止的信号快照。send_ms 是提交到协议栈的总耗时。last_arrival_vs_end_ms 为末包到达相对估计窗口结束的偏移，正数表示晚到。窗口依赖 HTTP 往返中点估算，临界值要结合 ack_ms。检查 issues、queue_drops、late_frames、payload_kbps 和 jpeg_bytes_mean。compare 按 batch、group 分组，优先使用无异常结果。
- `sleep_us` 含进出开销，reject_code 是最后一次拒绝码，258 表示扣除开销后时长不足，259 表示睡眠请求被拒。BLE 还需确认 ble_actual_ms 和 tx_phy。用同一构建的 12/27、24/30 比较 BLE 轻睡，3/25、6/26、15/28、18/29 比较 WiFi 轻睡。先对照 1/2/3 或 13/14/15 估算离线、常连、上传三部分，差分含各阶段对睡眠机会的影响。

保存完整 .ppk2 后按实际供电换算。若仅录制一套，只处理对应 JSONL。中断后可用 `--start-case N` 和 `--end-case M` 补测。跨录波文件分别生成 CSV。

```bash
REC="$HOME/.config/nrfconnect/pc-nrfconnect-ppk/实际文件名.ppk2"
for s in radio clustered; do
  [ -f "$DIR/$s.jsonl" ] || continue
  .venv/bin/python -m power_benchmark.report "$DIR/$s.jsonl" --ppk2 "$REC" --voltage 5 || break
done
.venv/bin/python -m power_benchmark.compare "$DIR/radio.csv"
```

## 第五轮分项、光流和节能实验（revision 7）

沿用上方的 `pb` 函数。先看 `pb status` 的 `revision` 至少为 7、`pm_available` 为 true、`ota` 为 false。其余计数是上一次任务的结果。所有组共用一个固件，固定参数由套件设置。要改参数请用 `pb run`。

| 套件 | 组数 | 主要问题 |
|---|---:|---|
| breakdown | 15 | 384×384，1 和 4 fps，WiFi 和 BLE 下，基础、相机待机、拍摄、连接和发送各占多少 |
| flow | 15 | 128×128，4 fps，离线算光流、传光流、传等长数据与传 JPEG 的功耗差 |
| optimize | 20 | 停 XCLK、降低 WiFi 最大发射功率、调整省电模式和 BLE 间隔、加深队列各有什么影响 |
| sleep | 12 | 384×384，1 和 4 fps，相机帧间停 XCLK 时再开启自动轻睡是否有收益 |

固定镜头、光照、场景和热点位置，画面可包含有纹理的物体，避免只拍白墙。蓝牙保持开启。拔掉板子 USB，仅用 PPK2 供电。在 nRF Connect 中先 **开始录波，确认电流曲线在走**。下面命令不操作 PPK2。每组 60 秒，全部 62 组加准备和重连约 75–85 分钟。可把 `SUITES` 改为只含 `breakdown flow`，约 38 分钟。

```bash
SUITES="breakdown flow optimize sleep"
DIR="power-results/r7-$(date +%Y%m%d-%H%M%S)"
echo "$DIR"
for s in $SUITES; do
  pb sweep "$s" --seconds 60 --keep-going --save-flow --output "$DIR/$s.jsonl" || break
done
```

结束后把同一段完整录波保存为 .ppk2。以下按 5.0 V 换算，若改了供电要传实际电压。保持同一终端或重新设置 DIR 和 SUITES。

```bash
REC="$HOME/.config/nrfconnect/pc-nrfconnect-ppk/实际文件名.ppk2"
for s in $SUITES; do
  .venv/bin/python -m power_benchmark.report "$DIR/$s.jsonl" --ppk2 "$REC" --voltage 5 || break
  case "$s" in
    breakdown|flow) .venv/bin/python -m "power_benchmark.$s" "$DIR/$s.csv" --output "$DIR/$s-deltas.csv" ;;
    optimize|sleep) .venv/bin/python -m power_benchmark.compare "$DIR/$s.csv" ;;
  esac
done
```

`--keep-going` 会继续执行带有质量标记的组，热点断开、控制请求超时或蓝牙发现失败仍可能中止。每行 JSONL 在该组结束后写入。若原录波仍在继续，等 `pb status` 恢复后，用下例只补 flow 第 8 组。要从第 8 组跑到结尾，去掉 `--end-case 8`。不同录波要分别生成 CSV，避免测量窗口超出文件。差分分析只取每个编号唯一的无异常结果，两个成功的重复编号会标记为不可用。

```bash
pb sweep flow --seconds 60 --start-case 8 --end-case 8 --keep-going --save-flow --output "$DIR/flow.jsonl"
```

### 分项差分

case 编号为 P 编号加 1。各组关闭麦克风和自动轻睡。拍摄组采用 JPEG Q10、XCLK 20 MHz、CPU 工作 240 MHz、空闲 80 MHz、相机 retain。WiFi 用 MIN 和电脑发起 TCP 连接，BLE 请求 2M 和 15 ms，发送端使用 4 槽队列。

| P | 工作内容 |
|---|---|
| 0、1 | 无无线，传感器待机后卸载驱动，CPU 固定 80、240 MHz |
| 2、3、4 | 80 MHz，保留相机驱动，传感器待机，不拍摄。依次为无线关闭、WiFi TCP 已连接、BLE 已订阅 |
| 5、6 | 无无线，只拍摄，依次 1、4 fps |
| 7、8、9、10 | 拍摄且保持连接，不上传。依次 WiFi 1、4 fps，BLE 1、4 fps |
| 11、12、13、14 | 拍摄并逐张上传，顺序同上 |

以 WiFi 4 fps 为例，五项为 P0、P2−P0、P6−P2、P8−P6、P12−P8，分母为 P12。使用整个测量窗口的平均功率 `full_mW`，不包括准备阶段的首次连接。相同时长下功率占比等于能耗占比。P0 仍包含已安装扩展板的静态耗电。拍摄包含传感器、JPEG、CPU 调频和内存开销，发送包含排队、唤醒和协议栈开销。单路供电只能估算这些操作的增量。负差保留，优先检查场景、帧大小、网络和重复性。辅助项 P1−P0、P3−P2、P4−P2 不重复计入总和。

### 光流

板端直接取 128×128 灰度图，使用三层金字塔 Lucas–Kanade，在间距 8 像素的 16×16 网格上估计前一帧到当前帧的位移。每份 512 B，按行排列 256 对有符号 8 位 dx、dy，除以 4 得到像素，(-128,-128) 表示无效。首张只初始化，60 秒 4 fps 正常收到 239 份。灰度对照也复制前一帧。固定长度对照按相同节奏发送全零数据，不算光流。只实现运动估计和传输，未加入语义判断、选帧或切换高清图。

| case | 对照 |
|---|---|
| 1–3 | 离线 JPEG、灰度、灰度加光流 |
| 4–9 | WiFi 发 JPEG、保持连接只采灰度、保持连接计算光流、发 512 B、发 1024 B、发真实光流 |
| 10–15 | BLE，顺序与 WiFi 相同 |

`power_benchmark.flow` 输出 A−B。以 WiFi 为例，6−5 是计算增量，9−6 是传输增量，7−5 和 8−5 是两种载荷的通信代价。9−4 是整个方案相对同尺寸 JPEG 的变化，负值表示省电，不能据此比较语义信息量。计算和上传增量按实际帧对数折算 mJ。CSV 中 `valid_pct` 表示有效网格比例，`flow_ms_mean` 为每次计算平均耗时，`flow_mean_px` 为有效向量的平均长度。加 `--save-flow` 才把接收到的向量写入 JSONL 的 `flow_fields`，不保存原图。

### 节能对照

- optimize 的 1–7 和 8–14 分别为 1 和 4 fps。每段按 WiFi 基线、帧间停 XCLK、11 dBm 上限、BLE 基线、帧间停 XCLK、请求 30 ms、WiFi MAX 搭配监听间隔 5 排列。15–20 为 WiFi 4 fps 下 128×128、QVGA、VGA 各比较 4 和 12 个队列槽。`--queue-depth` 可设 1–16，JPEG 每槽上限 128 KiB。`oversize` 和 `queue_drops` 分别统计超长和无空槽。
- sleep 的 1–6 和 7–12 分别为 1 和 4 fps。每段依次离线、WiFi、BLE，各先关后开自动轻睡。两边均用 `--gate-xclk` 在相机待机后停止向传感器输出时钟，扩展板仍通电。`--auto-sleep` 在相机和发送队列空闲时放开 CPU 频率锁，由系统决定能否轻睡。
- `sleep_us` 只累计 SDK 返回成功的睡眠调用耗时，含进出开销。`sleep_pct` 是该耗时占窗口的比例。`idle_ms` 是空闲等待时间。蓝牙控制器 Modem Sleep 在 PM 构建中已启用，系统自动轻睡需单独请求。实测 BLE 可能一直拒绝系统轻睡，见 `sleep_rejected`、`sleep_unconfirmed`。连接间隔以 `ble_actual_ms` 为准。`compare` 只比较完整 JPEG 上传，查看原 CSV 的 `issues` 确认每个对照是否有效。

需要重建时，先用 `bash firmware/build.sh` 生成普通 Arduino 固件及分区表，再用 `bash firmware/idf/build.sh` 和 `pb ota --pm-build` 部署 PM 版。详见 [PM 构建说明](../firmware/idf/README.md)。直接 `pb ota` 会安装普通版，缺少自动轻睡。下方旧版说明中的 SDK 限制和历史结果仅适用于当时的构建。

## 第四轮 WiFi 和 BLE 优化（revision 6）

先在上方初始化终端，用 `pb status` 确认 revision ≥ 6。固定镜头、光照、场景和热点位置，保持蓝牙开启，拔掉 ESP32 的 USB 数据线，仅由 PPK2 供电。先在 nRF Connect 开始录波并确认电流曲线在走，再执行下列命令。命令本身不会启动 GUI 录波。

```bash
LOG="power-results/tune-$(date +%Y%m%d-%H%M%S).jsonl"
pb sweep tune --seconds 60 --keep-going --output "$LOG"
# 结束后把整段录波保存为 .ppk2。用本轮的文件名与实际电压
.venv/bin/python -m power_benchmark.report "$LOG" \
  --ppk2 "$HOME/.config/nrfconnect/pc-nrfconnect-ppk/实际文件名.ppk2" --voltage 5
.venv/bin/python -m power_benchmark.compare "${LOG%.jsonl}.csv"
```

`tune` 共 36 组，含准备和重连约 47–52 分钟。只想先跑前 16 组时把 `tune` 换为 `tune-core`，约 21–24 分钟。两套方案都固定相机、链路、帧率参数，默认关闭麦克风。单项修改用 `run`。收帧不足等会标记并继续，控制连接失败或 BLE 发现失败可能停止。

| 组号 | 比较内容 |
|---|---|
| 1–16 | 依次为 384×384、VGA、QVGA、128×128。每种尺寸依次 WiFi 1、BLE 1、WiFi 4、BLE 4 fps。均为 retain、JPEG Q10、XCLK 20 MHz、CPU 240 MHz、空闲 80 MHz、开启发送队列。WiFi 1 fps 使用 max，4 fps 使用 burst，BLE 请求 2M 和 15 ms。 |
| 17–24 | 384×384 和 VGA 复测相同帧率。WiFi 改用 min，BLE 由主机协商 PHY，不主动请求 2M 和扩展包长。 |
| 25–28 | 384×384，XCLK 改为 10 MHz，其余沿用核心参数。 |
| 29–32 | VGA，JPEG 改为 Q20，压缩更强。 |
| 33–36 | VGA，关闭发送队列，保留相机帧间待机、空闲降频和无线参数。 |

```bash
pb run B8 --camera-off retain --size 384x384 --fps 4 --idle-mhz 80 --pipeline --wifi-pull --wifi-ps burst
pb run B10 --camera-off retain --size 384x384 --fps 4 --idle-mhz 80 --pipeline --ble-phy 2 --ble-interval-ms 15 --ble-gap-ms 0
```

- WiFi 的 `--wifi-pull` 让电脑主动连接 B8 的临时端口（板端默认 18090，可用 `--port` 指定）。板子只接受控制端 IP 和本次 ID，随后关闭监听。两种方向的 burst 都在逐帧应答后复用连接，旧版电脑端曾在应答后主动断开，跨版本结果需区分。看 `connections` 是否为 1。
- `--pipeline` 用于 B8/B10 retain 且不限码率。四个 128 KiB PSRAM 槽包含正在发送的一帧。帧过大或无空槽计入 `queue_drops`。最后一张也受整组截止时间限制。空闲降频等到发送任务归还全部槽。WiFi 队列版还把帧头和数据合并提交，在支持时请求 TCP 快速确认。队列对照包含这些变化。
- BLE 的 `--ble-phy 2` 同时请求 251 字节链路层包长和 2M PHY。看 `phy_rc`、`dle_rc` 请求返回码、实际 `tx_phy`、`rx_phy` 和 `ble_actual_ms`。不强制的自动组也可能协商到 2M。请求成功不能证明最终使用了 251 字节。BLE 控制器 Modem Sleep 仍未开启。
- 384×384 由 OV3660 在方形取景下输出 JPEG，限 retain。与 VGA 的视场、帧大小可能不同。电脑对 B8/B10 retain 的每张图做内存解码和尺寸核对，不保存图片。解码成功不能证明曝光和清晰度相同。
- `compare` 按分辨率、目标帧率、链路、画质、电压和麦克风分组，列出合格组中最低功耗项。无合格结果时标为 UNMET，只有无功耗或无收帧等失败记录的组会跳过。原 CSV 保留全部记录。`received` 包含收尾阶段的有效帧，`late_frames` 是电脑估计测量窗口结束后收到的数量，非零即标记。时间边界受控制请求往返延迟影响。检查 `max_gap_ms`（最长相邻收帧间隔）、`queue_wait_ms`（最大排队时间）和 `jpeg_bytes_mean`，平均帧率达标仍可能有抖动。

## 第三轮节能实验（revision 4）

先执行上面的终端初始化，再运行 `pb status` 确认 revision ≥ 4。保留原来的 `run all` 和 `sweep simple`。本轮不用运动选帧。开始实验前拔掉 ESP32 的 USB 数据线，保持原供电接法，在 nRF Connect 中提前开始 PPK2 录波，结束后保存同一段录波。不要同时用命令行打开 PPK2 端口。

```bash
pb sweep eco --dry-run
LOG="power-results/eco-$(date +%Y%m%d-%H%M%S).jsonl"
pb sweep eco --seconds 60 --keep-going --output "$LOG"
# 保存 .ppk2 后替换文件名。仅在供电确为 5.0 V 时用下面的电压
.venv/bin/python -m power_benchmark.report "$LOG" \
  --ppk2 "$HOME/.config/nrfconnect/pc-nrfconnect-ppk/实际文件名.ppk2" --voltage 5
```

每组 60 秒共 37 分钟测量，另计准备、等待和联网时间。全程约 45–50 分钟。各组预设时钟、拍摄和上传参数，默认关闭麦克风。单项试验用 `run`。收图不足或传感器速率偏离时 `--keep-going` 会保留异常并继续，失去控制连接或蓝牙连接异常仍可能中止。

| 组号 | 比较内容 |
|---|---|
| 1–7 | B4 只拍 4 fps。基准 20 MHz XCLK、240 MHz CPU、VGA Q10。逐项改 XCLK 至 16 或 10 MHz、PLL 除 2、CPU 160 或 80 MHz、分辨率 128×128。 |
| 8–9 | B15 无无线，每秒拍一张，重建驱动和保留驱动对照。 |
| 10–18 | B2、B7、B8 比较 WiFi 普通和最大省电、待机、空闲降频和逐张确认。 |
| 19–24 | B16 维持 BLE 订阅与连续 4 fps 但不发图。B12 每秒发一张，对比分片间隔和 BLE 连接间隔。B10 每秒启停一遍相机。 |
| 25–32 | B7/B12 连续拍 4 传 4，依次 128×128、QVGA、VGA。另测 VGA WiFi 逐张确认、关闭省电。 |
| 33–37 | 每秒唤醒相机 4 次拍 VGA。B15 无无线、B8 WiFi 逐张确认，分别保持 240 或空闲降至 80 MHz。B10 BLE 请求 15 ms 连接间隔。 |

### 单项命令

```bash
pb run B4 --xclk-mhz 16 --sensor-fps 4
pb run B4 --pll-div 2 --cpu-mhz 80 --sensor-fps 4
pb run B15 --camera-off retain --idle-mhz 80 --fps 4
pb run B8 --camera-off retain --wifi-ps max --listen-interval 5 --fps 1
pb run B8 --camera-off retain --wifi-ps burst --idle-mhz 80 --fps 4
pb run B10 --camera-off retain --ble-gap-ms 0 --ble-interval-ms 15 --fps 4
pb run B12 --sensor-fps 4 --send-fps 4 --ble-gap-ms 0 --size 128x128
pb run B16 --sensor-fps 4
```

- `--camera-off retain` 用于 B8/B10/B15，预热时初始化一次，保留 XCLK、驱动和单帧缓冲。取帧后、发送前写 OV3660 的软件待机位。以帧时间戳剔除旧缓冲。相机仍有供电，恢复后的曝光和清晰度需另行验证。B15 用 `--fps` 指定唤醒频率，不传图。
- `--xclk-mhz 10|16|20`、`--pll-div 1|2` 改变相机工作时钟。连续拍摄模式按时钟与 HTS 重新计算 VTS。超出可实现范围会报 sensor_timing，使用实测 VSYNC 核对帧率。128×128 使用 JPEG，不复现论文的光流任务。
- `--wifi-ps off|min|max|burst`。原 `--wifi-sleep` 等价于 min。max 为常连模式，按 `--listen-interval` 重连，单位为信标周期（1–10，默认 5），可能提高下行延迟。burst 限 B7/B8，发送时短暂关闭省电，电脑收到数据流中的确认标记并应答后恢复 min。其耗电需要与 min/off 实测对比。
- `--ble-gap-ms 4` 为旧节流，0 表示正常发送无固定等待，缓冲不足时退避 1–4 ms。B10/B12/B16 可用 `--ble-interval-ms` 请求连接间隔（10–100 ms，步长 5，默认 0 由主机协商）。实际间隔不符会标记异常。当前预编译 SDK 未开启系统自动轻睡和蓝牙控制器 Modem Sleep。
- B7/B12 拍摄与上传周期完全相同时，从清除积压帧后第一张新完成帧开始计时。终端 START/END 是名义时间，JSONL 的 start_epoch_s 和功耗统计已加入 align_ms，勿再次平移。录波保持到程序退出。
- 重点看 CSV 中的 issues、receive_fps、jpeg_kbps、full_mW 和 J_per_received。active_ms 为 retain 模式下从请求唤醒到待机写回的累计时间，stale 为丢弃旧帧数。send_ms/max_send_ms 统计发送调用总时间及最长时间，burst 含确认等待，普通 WiFi 和 BLE 只计入队。ble_retries 统计缓冲等待次数，并非丢包数。新旧记录可用同一报告工具。

## 第二轮简单基线

本轮使用 `sweep simple`。旧命令 `run all` 仍执行原来的 B0–B11，包含选帧。第二轮需要 revision 2 或更高版本。默认每组 60 秒，可用 `--seconds 30` 缩短。测试过程中固定光照、取景、供电和热点位置。

```bash
cd /home/lc/esp32sense/collector
pb() { .venv/bin/python -m power_benchmark "$@"; }
pb status
pb sweep simple --dry-run
# 如果用 nRF Connect，先启动记录，待全部完成后停止并保存同一份 .ppk2
LOG="power-results/simple-$(date +%Y%m%d-%H%M%S).jsonl"
pb sweep simple --seconds 60 --keep-going --output "$LOG"
```

| 子集 | 默认组数 | 对照 |
|---|---:|---|
| `pb sweep p0` | 10 | B0 先初始化再停时钟，对照先写入传感器软件待机再停时钟。B2/B5/B7 分别切换 WiFi 省电。B8 省电开启，对照两种关相机方式。 |
| `pb sweep p1` | 13 | B1 在 240、160、80 MHz 下空闲。B13 定时轻睡。B9/B14 深睡或轻睡周期唤醒。B4 原生、5、1 FPS。B8/B10 在等待期间保持 240 或降到 80 MHz。 |
| `pb sweep links` | 16 | 8 对 B7 WiFi 省电与 B12 BLE。共同参考为 VGA、Q10、相机 5 FPS、每秒发 1 张。分别改 QVGA、Q25、相机 1 FPS 或原生、每秒发 0.5 或 2 张，最后一对在 2 张/秒基础上限 64 kbit/s。 |
| `pb sweep simple` | 39 | 顺序执行上述三部分，不含 B11。约 39 分钟测量时间，另计预热、蓝牙连接和复位时间。 |

套件中的对照参数由预设固定。指定其他组合可用下列网格或单组指令。遇到传输未达标时 `--keep-going` 保留异常标记并继续，有通信故障时会停下。每行记录 case、suite、完整参数和测量起点。默认追加文件，建议每次配一份新的 JSONL 和 .ppk2。

### 自定义 WiFi / BLE 网格

```bash
pb sweep grid --sizes qvga,vga --qualities 10,25 \
  --sensor-rates 1,5 --send-rates 1,2 --budgets 0,64 \
  --wifi-sleep --seconds 30 --keep-going
```

每个参数组合分别执行 B7、B12，自动略过发送目标高于设定相机帧率的组合。示例共 48 组，加入 `--dry-run` 仅打印。网格中 WiFi 省电默认关，添加 `--wifi-sleep` 只影响 WiFi 侧。0 传感器帧率表示原生，0 预算表示不限量。

```bash
pb run B0 --camera-off clock
pb run B0 --camera-off standby
pb run B7 B12 --sensor-fps 5 --send-fps 1 --size vga --quality 10 --wifi-sleep
pb run B7 B12 --sensor-fps 5 --send-fps 2 --max-kbps 64 --keep-going
pb run B8 --cpu-mhz 160 --idle-mhz 80 --wifi-sleep --camera-off standby
pb run B9 B14 --wake-seconds 10 --camera-off standby --seconds 60
```

- 原板的相机稳压器使能端与输入电源相连，未接 GPIO。参见 Seeed [v1.0](https://files.seeedstudio.com/wiki/SeeedStudio-XIAO-ESP32S3/res/XIAO_ESP32S3_ExpBoard_v1.0_SCH.pdf) 和 [v1.2](https://files.seeedstudio.com/wiki/SeeedStudio-XIAO-ESP32S3/res/XIAO_ESP32S3_Exp_Board_v1.2_SCH_PDF_260810.pdf) 原理图。独立切断供电需要改硬件。不要把拆板功耗直接当成软件待机结果。
- `--camera-off clock` 释放驱动并停 XCLK。`standby` 在此之前写入并回读 [OV3660](https://m5stack.oss-cn-shenzhen.aliyuncs.com/resource/docs/datasheet/unit/OV3660_CSP3_DS_1.3_sida.pdf) 的 0x3008 bit 6。两种在 B0–B3、B13 均先初始化再关闭，减少初态偏差。B8/B9/B10/B14 在每次拍完后执行。default 保留原行为，非拍照组不主动初始化。传感器可能保留上次休眠前的状态。
- B4/B5/B6/B7/B12 可用 `--sensor-fps` 指定 0.5–25 FPS，按 OV3660 的 JPEG 时钟和 HTS 改写 VTS，记录回读值。PCNT 在 GPIO38 数 VSYNC。低帧率可能影响曝光，需要看实际帧率和图像质量。B7/B12 的 `--send-fps` 独立控制上传，等价于原 `--fps`。B8/B10 默认每次启停取一张。
- `--max-kbps` 设 JPEG 有效负载预算。按时间发放额度，允许单帧突发，整段不超过预算，放不下整帧则跳过。留意 `device.budget_skipped`。这不含 TCP、BLE 分片和重传开销。相同画质和上传目标下比较实际收到的字节与帧数，未达标的组不可混作等负载节能。
- CPU 可选 80、160、240 MHz。B8/B10 的 `--idle-mhz` 在帧间等待时降频，工作前恢复，`idle_ms` 记录等待时间。B13 和 B14 使用显式定时轻睡，关闭无线，B14 每次重连。当前 Arduino 预编译 SDK 未启用 CONFIG_PM_ENABLE，不支持保持 WiFi 连接的系统自动轻睡。B7 等常连组在准备阶段完成 TCP 建连，B9/B14 包含重连开销。
- `sensor_fps` 来自硬件脉冲，`read_fps` 是应用读帧率，`receive_fps` 是成功收帧率。传输慢时三者可能不同。报告会标注帧率偏差、漏周期、超预算、收尾确认超时等问题。WiFi 下行确认、最后一帧排空可能跨过测量截止点。使用 30–60 秒或更长窗口，短测只验证功能。

### 从 nRF Connect 合并功耗和传输结果

```bash
DIR="$HOME/.config/nrfconnect/pc-nrfconnect-ppk"
ls -lt "$DIR"/*.ppk2
# 改成与本次日志同一时间段的文件。这里使用已确认的 5 V
.venv/bin/python -m power_benchmark.report "$LOG" --ppk2 "$DIR/实际文件名.ppk2" --voltage 5
```

同目录生成同名 CSV。用命令行 `--ppk` 自动采样时省略 `--ppk2` 和 `--voltage` 即可汇总 JSONL。离线工具按时间顺序流式读取 v2 session.raw，完整覆盖每个窗口才处理，检查 issues 和 ack_ms。full_mW 和 energy_J 使用整组，steady_mW 去掉两端各一秒，B9/B14 不提供此列。深睡看稳定段，周期唤醒看整段。J_per_received 为整段能量除以成功收图数，不能解释为无线发一张图的边际能耗。起点用提交时刻、ACK 往返中点和设备给出的准备时间估计，不是硬件同步。

## 模式与例子

| 组 | 测量窗口内的负载 | 示例 |
|---|---|---|
| B0 | 芯片定时深睡，无 WiFi、BLE、相机时钟和 PDM | `pb run B0 --seconds 120` |
| B1 | CPU 运行空闲循环，无无线、相机关 | `pb run B1` |
| B2 | WiFi 在线，相机关 | `pb run B2 --wifi-sleep` |
| B3 | WiFi 关，BLE 连接空闲，相机关 | `pb run B3` |
| B4 | 持续取图并归还缓冲区，关闭无线 | `pb run B4` |
| B5 | 持续取图，WiFi 在线，不传图 | `pb run B5` |
| B6 | 连续取图并尽快经 WiFi TCP 传 JPEG | `pb run B6` |
| B7 | 连续取图，定时经 WiFi 发图 | `pb run B7 --fps 1` |
| B8 | 定时初始化摄像头，取单帧发送再停机，WiFi 常连 | `pb run B8 --fps 1` |
| B9 | 按周期从深睡恢复、连接 WiFi、取图、发送、等待确认、休眠 | `pb run B9 --wake-seconds 10 --seconds 120` |
| B10 | 与 B8 同样启停摄像头，WiFi 关，BLE 分包发图 | `pb run B10 --size qvga --fps 1` |
| B11 | 连续取图，下采样到宽高各 1/8，比较上一张入选图的亮度，达到阈值才传 | `pb run B11 --threshold 12` |
| B12 | 持续取图，BLE 定时发图 | `pb run B12 --sensor-fps 5 --send-fps 1` |
| B13 | 相机待机，无线关，ESP32 定时轻睡 | `pb run B13 --camera-off standby` |
| B14 | 轻睡唤醒后重新连 WiFi 传单帧 | `pb run B14 --wake-seconds 10` |

- B7 的 FPS 只影响发送。B8、B10 默认每次只读取一张 JPEG，间隔内释放驱动、停止 XCLK，包含重新初始化成本和首帧曝光影响。这两组没有修改传感器的连续曝光帧率。B9 首次工作从窗口起点开始，随后按周期唤醒，周期至少 5 秒，建议至少 10 秒。断开 WiFi 后不能远程提前唤醒。XIAO 未接出专用 PWDN 控制，本程序无法保证 OV3660 或整板物理断电。
- B11 首帧必传。阈值为平均绝对亮度差，范围 1–255，越高通常传得越少。它是简单的画面变化基线，不做语义判断。
- 默认 VGA 640×480，可用 `--size qvga` 改为 320×240。JPEG 质量参数 `--quality 10`，支持 6–50，越小质量越高。建议在同分辨率、画面、光照和电压下比较 B7/B8 或 B8/B10。BLE 吞吐受电脑和协商 MTU 影响。
- 默认 `--no-wifi-sleep --tx-dbm 19.5 --no-mic`。用 `--wifi-sleep` 开启 WiFi 最小 modem 省电，用 `--tx-dbm 11` 等限制最大发射功率。无线关闭的组不应用 WiFi 参数。用 `--mic` 启用 16 kHz PDM 接收硬件和 DMA，不读取或上传音频。B0/B13 禁止开启，B9/B14 仅在工作期启用。
- `--seconds` 每组 3–3600 秒，默认 60。B7、B8、B10、B12、B15 使用 `--fps`，目标范围 0.001–20，实际受硬件和传输影响。过高会出现漏周期或传输不完整。
- `pb run all --seconds 60` 依次执行全部 12 组，通常先单组验证。遇到设备报告错误、帧数不符等会记录 issues 后停止。可用 `--keep-going` 继续处理这类结果，通信异常仍会中断。每次收到完整状态报告才下发下一组。

## PPK2 记录

默认不访问 PPK2。正式测量前，让被测板只从要计量的供电路径取电，移除会给板子额外供电的 USB 数据线。PPK2 与电脑之间保留 USB。确认板子重新联网后再运行。不要把当前连接电脑 USB 时的功耗当作正式结果。

1. 手动测量时可继续用 Power Profiler App，直接执行上述 pb 命令。按终端打印的 START 和 END 选择窗口，除 B9/B14 外推荐去掉两端各 1 秒看稳定段。
2. 自动测量要求 PPK2 已由使用者配置好模式、电压和输出，先释放占用串口的 GUI。程序只读取校准信息和启停采样，不设置电源。下列电压仅为命令示例，必须替换为实际测量点电压。此机器先前枚举的 PPK2 接口为 if01 和 if03，选能读到校准元数据的测量串口。

```bash
ls -l /dev/serial/by-id/*PPK2*
PPK=/dev/serial/by-id/usb-Nordic_Semiconductor_PPK2_D177B23DE8DD-if01
V=3.3  # 示例，填实际电压。该参数只用于换算
pb run B7 B8 --fps 1 --seconds 60 --ppk "$PPK" --voltage "$V"
```

每行 JSON 写到 `power-results/时间戳.jsonl`，可用 `--output power-results/my-run.jsonl` 指定追加文件。重点看以下字段。

- `config` 存储下发的参数，period 单位 ms，tx 单位 0.25 dBm。status 的 id=0 表示重启后尚无结果，其他 id 表示上一次任务。mode 同样是上次任务编号。
- `read_fps` 是固件取到的有效帧数除以窗口秒数，不等于传感器内部曝光速度。`receive_fps` 以电脑收齐且首尾标记正确的 JPEG 计算。`jpeg_mbps` 不含网络包头。B6 用自定义 TCP，与旧 MJPEG 服务的速度不能直接等同。
- `device.missed` 表示错过的周期，`cutoff` 表示到期截断，`errors` 表示设备错误。录入正式对比前检查 `issues` 应为空，检查实际帧数和周期是否符合预期。
- 启用 PPK2 后，`power` 是整段估算，`steady_power` 去掉前后各 1 秒。B9/B14 要包括启动和重连成本，只报告整段。平均及峰值电流单位 A，平均功率 W，能耗 J，每张成功接收图片的能耗含系统基础功耗。串口数据按 100 kHz 换算、100 ms 分桶，时间用请求往返中点估算，存在网络、批次和边界误差。检查 `complete_start`、`complete_end`、`timing.sample_coverage`。深睡尤其要核对稳态窗口，精确分析短尖峰建议用 PPK2 原始波形。

## 更新和恢复

日常切换参数只需 pb run。OTA 使用双应用分区，常态不启动 OTA 服务。显式执行 ota 后开启最多 120 秒的维护窗口，期间拒绝实验，上传后重启并校验新分区。固定编译目标为 XIAO ESP32-S3、8 MB Flash、OPI PSRAM、Arduino Core 3.3.10-cn。

```bash
bash firmware/build.sh && pb ota
pb status
```

本地 `firmware/PowerBench/secrets.h` 存 WiFi 与控制、OTA 两个独立口令，勿提交或泄露。保留该文件再编译，否则会生成新口令，旧设备无法认证。构建脚本首次从本机原固件 wifi_config.h 初始化，可用 WIFI_HEADER 和 ARDUINO_CLI 覆盖路径。OTA 在同一局域网中使用，电脑需允许设备的 TCP 回连。

原始 8 MB 备份在 `firmware/backups/`，含设备私密配置，不进 Git。USB 操作绑定本机这块板的设备标识。恢复会覆盖当前整片闪存和实验固件，确认需要回到 OpenGlass 时再执行 restore。恢复后要重新用 USB 装 PowerBench 才能使用 pb 和 OTA。

```bash
bash firmware/usb.sh verify    # 只检查备份
bash firmware/usb.sh restore   # USB 恢复原固件
bash firmware/usb.sh install   # USB 重新装实验固件
```
