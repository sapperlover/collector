# PowerBench 功耗基线

查阅 [Wi‑Fi 与 BLE 实测功耗和推荐配置](RESULTS.md)，可按待机、只拍照、逐帧传图和合批传图选择参数。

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

## 常开麦克风和主要配置复测（revision 12）

目标是测出一直采音的整板增量、其中失去轻睡的代价，以及和图像一起上传额外数据的代价。三套实验都用 384×384 JPEG Q10、自动曝光、CPU 240/80 MHz、retain、20 MHz XCLK 帧间门控、PM 开启。控制变量是麦克风和 APB 锁。音频只在板上逐块读取检查，读完丢弃，不录音、不上传声音。图像按原方案传给电脑。

### 准备

沿用电脑热点和 5.0 V，地址变化时修改下方地址。第一次从 R11 升级需要一次 OTA。已有 R12 PM 二进制可直接使用，需重建时运行 `bash firmware/idf/build.sh`。

```bash
cd /home/lc/esp32sense/collector
export POWERBENCH_HOST=10.42.0.96
.venv/bin/python -m power_benchmark status
.venv/bin/python -m power_benchmark ota --pm-build
.venv/bin/python -m power_benchmark status
```

确认 revision 为 12，pm_available 和 active_available 为 true。已是 R12 可跳过 OTA。每套单独在 nRF Connect 开始和保存一次 PPK2 录波，先开录波再执行命令。每套有独立的 60 秒预检，回车进正式组，r 重测，q 退出。各组间会自动回连 Wi‑Fi。固定画面、光照、天线和接线。预检时麦克风采样异常请先退出。

```bash
.venv/bin/python -m power_benchmark.placement --host "$POWERBENCH_HOST" --suite miccheck
.venv/bin/python -m power_benchmark.placement --host "$POWERBENCH_HOST" --suite micwifi
.venv/bin/python -m power_benchmark.placement --host "$POWERBENCH_HOST" --suite micble
```

每组正式窗口 60 秒。A 为关麦且允许轻睡，B 为关麦且手动持有 APB 最高频率锁，C 为常开麦克风。C 由 I2S 驱动自行管理锁。A/C 每档按关、开、开、关复测，抵消部分随时间的漂移。B 只用于离线空闲分解。

| 套件 | 正式组号 | 内容 | 预计整套用时 |
|---|---|---|---|
| miccheck | 1–6 | 离线、不拍照，A B C C B A。预检单独跑第 3 组检查采音 | 约 17 分钟，含下行的离线拍照组 |
| miccheck | 7–10、11–14 | 离线 1、4 fps 只拍不传 | 同上 |
| micwifi | 1–4、5–8、9–12 | 4 fps 逐张、1 fps 逐张、4 fps 四张一批。MAX、listen 5、8 ms、11 dBm、TCP pull、队列 4 | 约 22 分钟，含下行的定长组 |
| micwifi | 13–16 | 4 fps 常开麦，按 8192、16192、16192、8192 B/帧上传校验数据，真实 JPEG 仅在板上采集 | 同上 |
| micble | 1–4、5–8 | 4、1 fps 逐张传，15 ms / L15、+3 dBm、2M、MTU 247、DLE 251、gap 0、队列 4 | 约 13 分钟 |

时间不含手动等待和额外重试。只想先看麦克风底耗可给 miccheck 加 `--end-case 6`，只看真实 JPEG 可给 micwifi 加 `--end-case 12`。加 `--dry-run` 仅预览。加 `--start-case N --end-case M` 会跳过预检，在新目录补测指定组。BLE 若实际间隔或 latency 不符，可先 `sudo -v` 再给 micble 加 `--ble-central sudo`。

### 如何判读

- 麦克风用 GPIO42 时钟、GPIO41 数据，I2S0 PDM 转 16 kHz、16 bit 单声道 PCM，按 320 个样本（20 ms）读取。60 秒应接近 960000 个样本。mic_samples 为窗口内读到的样本数，mic_errors、mic_overflows 应为 0。mic_changing 统计块内数值有变化的块数，用于发现全程恒定输出，无法验证音质。采样误差超过 1% 或两块中的较大值、出现读取错误或溢出、全程恒定均标异常。
- 本地 IDF 5.5.4 的 `esp_driver_i2s/i2s_pdm.c` 为默认 PDM 接收时钟创建 `ESP_PM_APB_FREQ_MAX` 锁，`i2s_common.c` 在启用通道期间持有。PM 仍开，预计 B、C 的实际轻睡占比为零。A 没睡或 B/C 出现成功轻睡都会标记，需结合原始 sleep_us 复核。
- 离线空闲的 B−A 估计持锁及失去轻睡的代价，C−B 包含麦克风、时钟、DMA、任务唤醒与读取检查。C−A 是每个场景下常开采音的总增量。不要直接把离线的持锁差额加到联网组。
- micwifi 后四组相差 8000 B/帧 × 4 fps，等效未压缩 PCM 32 kB/s。用第 14、15 组均值减去第 13、16 组均值。它只模拟每 250 ms 随图片多传的字节量，不包括编码、独立音频连接或每 20 ms 单独发包。前 12 组和 micble 只上传真实 JPEG。
- 重点看同一条件的两次功率、实收、晚到、JPEG 大小、平均灰度和 active_ms/captured。若差分与复测波动相近或某次失败，只补相应组。BLE 同时检查实际 PHY、间隔、latency 和功率等级。

正式日志在 `power-results/套件-时间戳/formal/all.jsonl`。把 D 和 REC 改成同一次的目录和录波。下列命令只读取已保存的数据。汇总只比较同套件、同电压的合格组，补测时可同时传入多个 CSV。

```bash
D=power-results/miccheck-YYYYMMDD-HHMMSS/formal
REC="$HOME/.config/nrfconnect/pc-nrfconnect-ppk/ppk2-YYYYMMDDThhmmss.ppk2"
.venv/bin/python -m power_benchmark.report "$D/all.jsonl" --ppk2 "$REC" --voltage 5
.venv/bin/python -m power_benchmark.mic_summary "$D/all.csv"
```

## BLE 帧间唤醒与发送等待（revision 11）

建议先跑 `blewake`。上轮 1 fps、8 KiB 的 58 个完整周期中，有 28 个在采集开始 250 ms 后仍出现间距约 15 ms 的密集功率脉冲。有些脉冲串隔约 2.5 s 再现，无法仅靠功率波形识别原因。本轮分别检查本地信道评估、实际连接间隔和发送期间的睡眠限制。

### 准备和首轮

沿用电脑热点和 5.0 V，打开电脑蓝牙。已有 R11 PM 二进制时直接 OTA 一次。若要重建，先运行 `bash firmware/idf/build.sh`。请勿使用普通 Arduino 构建替代。

```bash
cd /home/lc/esp32sense/collector
export POWERBENCH_HOST=10.42.0.96
pb() { .venv/bin/python -m power_benchmark "$@"; }
pb status
pb ota --pm-build
pb status
```

确认 revision 为 11，pm_available 和 ble_assess_available 均为 true。以后每套只需下发参数。板址变化时同步修改上面的环境变量。先在 nRF Connect 开始 PPK2 录波，再执行下面的命令。

```bash
.venv/bin/python -m power_benchmark.placement --host "$POWERBENCH_HOST" --suite blewake
```

每套先独立做一次 60 s 位置检查。除 bleverify 传真实 JPEG 外，检查组为 1 fps、8 KiB。看实际 PHY 2M/2M、15 ms / latency 15（blepm 选其他间隔时按所选参数）、60/60、无异常，采集活跃约 36 ms/张。上轮原版定长 8 KiB 整板约 110 mW，仅供参考。按 r 回车重测，直接回车正式开始，q 退出。调整位置时保持画面和光照不变，正式开始后不动天线。可连续录波，结束后按套保存 .ppk2。检查日志在 check-XX，正式日志在 `power-results/套件-时间戳/formal/all.jsonl`。

### 分阶段实验

每组 20 s 准备、60 s 测量，另有回连时间。预计时长含一次位置检查，不含手动等待。统一 B10、384×384 Q10、自动曝光、真实采集、单张上传、240/80 MHz、自动轻睡、相机 retain、停 XCLK、麦克风关、队列 4、+3 dBm、请求 2M/247/251、分片间隔 0。定长上传会将真实 JPEG 替换成可逐字节校验的测试数据，采集字节数另存。基准为 15 ms / latency 15，保留控制器默认信道评估，发送期间保持原有 CPU 锁和蓝牙策略。

| 套件 | 正式组 | 预计时长 | 要回答的问题 |
|---|---|---|---|
| blewake | 8 | 约 13 分钟 | 本地信道评估是否引起密集唤醒？1–4 为 8 KiB，依次开关关开。5–6 拍不传，开关。7–8 传 512 B，关开。均为 1 fps |
| blegap | 9 | 约 14 分钟 | 允许的最长空闲事件间距同为 240 ms 时，放宽连接间隔是否划算？1–4 传 8 KiB，依次 15/15、30/7、60/3、120/1。5–8 传 512 B，逆序。9 复测 1。均为 1 fps |
| blepm | 5 | 约 9 分钟 | 发送等待能否睡得更久？1 fps、8 KiB，依次为原策略、只提前释放 CPU 锁、两者同时开、只允许蓝牙发送时休眠、复测原策略 |
| bleverify | 8 | 约 13 分钟 | 在真实 JPEG 下是否仍省电？1、4 fps 各四组，每档为基准、候选、候选、基准。候选必须至少有一项变化 |

以下各套可以独立执行。默认保留信道评估。仅当首轮关闭评估有稳定收益时，给 blegap 和 blepm 加 `--ble-no-assess`。blepm 和 bleverify 可成对指定 `--ble-interval-ms 30 --ble-latency 7` 等实测有效参数。末行仅演示如何选择候选，按结果取舍。

```bash
.venv/bin/python -m power_benchmark.placement --host "$POWERBENCH_HOST" --suite blegap
.venv/bin/python -m power_benchmark.placement --host "$POWERBENCH_HOST" --suite blepm
.venv/bin/python -m power_benchmark.placement --host "$POWERBENCH_HOST" --suite bleverify --ble-no-assess --ble-release-cpu --ble-send-sleep
```

加 `--dry-run` 预览。只跑首轮核心四组加 `--end-case 4`。续测或补测加 `--start-case N --end-case M`，跳过位置检查并写入新目录。若间隔请求未生效，可以按下文 R10 的 Linux 主机协助方式补测，placement 同样接受 `--ble-central hci` 或 `--ble-central sudo`。同一对照保持主机策略一致。BLE 发现超时等异常中止后，先等板子恢复 HTTP。

### 控制与读回

- `--ble-no-assess` 在 R11 PM 初始化时将本机控制器的 `ble_chan_ass_en` 设为 0。通过本项目 CMake 链接包装 NimBLE 的初始化调用实现，不改 SDK 文件、电脑蓝牙设置或 NVS。默认保留 SDK 设置。日志的 bnoeval 是请求值，ble_assess_init 为成功初始化时传入的值，无法据此证明无线行为已经改变。须检查链路质量，干扰时关闭评估可能不利。
- `--ble-release-cpu` 在相机待机、XCLK 关闭且帧已复制到发送队列后，不再等发送任务归还队列槽才释放采集 CPU 锁。下次采集前重新加锁。只适用于 B10、自动轻睡、全传、单张 JPEG 管线或对应定长负载。brel 为请求值，ble_releases 和 ble_busy_releases 分别记录释放次数和释放前仍有发送任务的次数。后者接近零说明两种策略实际重叠很少。idle_ms 包含释放后的发送阶段，实际轻睡看 sleep_us。
- `--ble-send-sleep` 沿用 R10 的 bsave，允许控制器在提交分片时省电。它与 CPU 锁独立。R11 在准备时间足够且读回不符时补请求一次 PHY 或连接参数，测量期间不主动改参数。读回不符、测量前后参数变化或 DLE 未确认会标记异常。

### 分析与判据

将 LOG 和 REC 替换为本次正式日志和对应录波。供电变化时修改电压。

```bash
LOG=power-results/blewake-YYYYMMDD-HHMMSS/formal/all.jsonl
REC="$HOME/.config/nrfconnect/pc-nrfconnect-ppk/ppk2-YYYYMMDDThhmmss.ppk2"
.venv/bin/python -m power_benchmark.report "$LOG" --ppk2 "$REC" --voltage 5
.venv/bin/python -m power_benchmark.ble_tail "$LOG" --ppk2 "$REC" --voltage 5
```

- all.csv 包含所有组。先看 issues 为空、实际参数一致、全收齐的组，1 fps 应为 60 张，4 fps 应为 240 张。拍不传应拍 60 张、收 0 张。核对 capture_bytes_mean、active_ms、sleep_pct、full_mW 和收齐时间。ble_arrival_ms 记录从每个计划采集时刻到电脑收齐的估计毫秒数，含拍照、传输和电脑调度，受校时误差影响。仅对顺序完整的逐帧传输记录。CSV 提供 p95、最大值和达到 250 ms 的帧数。
- all.tail.csv 只处理 1 fps B10 单张拍照和拍不传。每 0.1 ms 平均功率，在每个整秒前后 60 ms 内寻找超过 400 mW 的至少 23 ms 平台，合并约 1 ms 内间隙。相邻起点相距 970–1030 ms 才纳入，正常 60 s 有 58 个完整周期。first250_mJ 包含拍摄和发送，tail_mJ 与 tail_mW 覆盖随后到下帧。arrival_in_tail 表示电脑收齐落入尾段的周期数，此时尾段可能含传输，不能当作纯待机。旧日志该字段为空。
- 尾段内用 50 mW 阈值、约 0.5 ms 合并间隙、局部底耗以上 0.5 mJ 筛脉冲。相邻起点相差实测连接间隔 ±1 ms 算一对。dense_pct 是至少一对的周期占可识别周期的百分比，pairs_per_cycle 是每周期平均对数。不同连接间隔下可出现的对数上限不同，跨组以能量为主。脉冲不等于已确认的链路层重传。
- 先看第 1 对第 2 和第 4 对第 3 的改善方向是否一致，比较重复基准的波动。只有尾段能量下降、整板 full_mW 也下降，且收齐、时延和链路稳定性可接受，才进入真实 JPEG 验证。不能用更少的密集对数替代节能结论。4 fps 只看完整 250 ms 周期与收齐时间，不套用 1 fps 的尾段定义。

## BLE 省电实验（revision 10）

首次使用先恢复电脑热点和蓝牙，板子按原接线供电。以下是这台电脑的热点地址。若地址变化请替换。已有 R10 PM 构建时可略过构建命令。OTA 只需一次，后面每组会分别下发参数。

```bash
cd /home/lc/esp32sense/collector
export POWERBENCH_HOST=10.42.0.96
pb() { .venv/bin/python -m power_benchmark "$@"; }
pb status
# 如需重新编译，运行 bash firmware/idf/build.sh
pb ota --pm-build
pb status
```

确认最后一次 status 中 revision 至少为 10、pm_available 和 active_available 为 true。实验期间只用 PPK2 供电，固定天线、画面和光照。先在 nRF Connect 中开始录波，确认电流曲线在走。建议分套录制，依次保存 JSONL 和对应的 .ppk2。以下命令使用时间戳生成新文件。每组结果会立即写入日志。

```bash
pb sweep bleidle --seconds 30 --keep-going
```

首轮共 11 组，含每组 20 秒准备及回连约 10 分钟。相机完成初始化后软件待机并停 XCLK，测量期间保持 BLE 通知订阅，不拍照、不上传，正常应为 captured=received=0。每组结束后看终端的请求值和实际值。先挑选协商成功、参数稳定且 PPK2 功耗较低的组合，再做拍摄和上传验证。7 只是示例候选，没测到有效候选时可先沿用 15 ms、0。无需一次跑完后面所有套件。

```bash
link=(--ble-interval-ms 15 --ble-latency 7)
pb sweep blelink  "${link[@]}" --seconds 60 --keep-going
pb sweep bletx    "${link[@]}" --seconds 60 --keep-going
# 根据 bletx 选择可复现的发送参数。空数组保留原始策略。
tx=()
# 例如 tx=(--ble-large-mbuf --ble-send-sleep --ble-tx-dbm 3)
pb sweep blebytes "${link[@]}" "${tx[@]}" --seconds 60 --keep-going
pb sweep blebatch "${link[@]}" "${tx[@]}" --seconds 60 --keep-going
```

| 套件 | 组数 | 顺序及比较方法 |
|---|---:|---|
| bleidle | 11 | 固定 15 ms，latency 依次为 0、1、3、7、15、31。随后 latency 0，间隔依次为 30、60、100、200 ms。最后复测首组 |
| blelink | 10 | 1 和 4 fps 各 5 组。离线拍、原始连接拍不传、候选连接拍不传、原始全传、候选全传。原始为 15 ms、0。未指定候选时用 15 ms、7 |
| bletx | 12 | 4 fps 逐帧依次测默认策略、允许发送时省电、每 4/8/16 片让出 1 ms、发射功率 +9/+3/0/−6/−12 dBm、大缓冲块、大缓冲块加发送省电。各项相对第 1 组单独改动，最后一组组合验证 |
| blebytes | 14 | 1 fps 先 BLE 后 WiFi，各测一组拍不传及 512/1024/2048/4096/8192/16384 B 每张。保留真实拍摄，队列改填序号低字节重复的测试数据，接收端逐字节校验。分别减去对应链路拍不传组可估算上传增量。比较整机用 full_mW |
| blebatch | 10 | 1 fps 批量 1/2/2/1 张，4 fps 批量 1/2/4/4/2/1 张。均匀采集，每批集中入队。bursts 统计应用层放行批次，单批可跨多个无线连接事件 |

### bletx 带位置检查的入口

先开始 PPK2 录波，再执行以下命令。它包含正式 12 组，无需另跑上面的 `pb sweep bletx`。

```bash
.venv/bin/python -m power_benchmark.placement --suite bletx --host 10.42.0.96
```

此入口固定 15 ms、latency 15，每组 60 秒。位置检查复用第 1 组，4 fps 逐帧传图。看 START 和 END 之间的电流，检查实收 240/240、实际参数和异常。上轮约 261 mW（5 V 下约 52 mA），7.33 kB/张，采集活跃约 36 ms/张，仅作参考。调整天线时尽量保持画面和光照不变。按 r 回车重测，直接回车开始正式组，q 回车结束。位置检查与正式组分别写入 `power-results/bletx-时间戳/check-XX/all.jsonl` 和 `formal/all.jsonl`。可连续录波，正式组结束后保存。加 `--start-case N` 跳过位置检查并从正式第 N 组续测。

默认 384×384 Q10、240/80 MHz、自动轻睡、麦克风关、队列 4。BLE 申请 2M PHY、MTU 247 和 DLE 251，分片间隔 0。WiFi 对照为 MAX 8 ms、listen 5、11 dBm、TCP pull。bleidle 固定扫描参数。blelink 和 bletx 接收候选间隔及 latency。blebytes 和 blebatch 还支持复用发送参数。手动 run B10 可用 `--ble-pace 4` 等指定让出节奏，要求 `--ble-gap-ms 0`。大缓冲块使用现有 NimBLE 池，预留协议头并申请能装下整片的块。发送省电允许控制器在提交分片期间自行休眠，实际睡眠仍取决于调度。

### 协商失败与续测

若第 4 组仍读回 latency 0，或第 7 组仍读回 15 ms，可在 Linux 上对该组尝试主机端更新。默认只由 ESP32 请求。下例仅更新当前适配器上匹配该板地址的 LE 连接，不改 BlueZ 全局设置。

```bash
pb sweep bleidle --start-case 4 --end-case 4 --seconds 15 --ble-central hci
```

如果 hcitool 报权限不足且希望使用管理员权限，在同一终端运行 `sudo -v`，再将 `--ble-central hci` 换为 `--ble-central sudo`。仅 lecup 使用 sudo -n，凭据过期将标记 ble_central_failed。若主机协助有效，后续 BLE 套件也加相同选项。参数能否生效以板端读回为准。用 `--dry-run` 预览，用 `--start-case N` 从第 N 组重新开始。`--keep-going` 会继续执行带质量标记的组，连接超时等异常仍可能中止。

### 分析

```bash
# LOG 为命令输出中的 JSONL 路径，REC 为同一轮保存的 .ppk2 路径
.venv/bin/python -m power_benchmark.report "$LOG" --ppk2 "$REC" --voltage 5
# 真实 JPEG 全传组还可比较每档最优配置
.venv/bin/python -m power_benchmark.compare "${LOG%.jsonl}.csv"
```

优先看 issues 为空、实际参数一致的组。ble_start_ms / ble_actual_ms 和 ble_start_latency / ble_latency 分别对应测量前后读回值。ble_updates 统计两次采样间成功的连接参数更新。ble_params_rc 是请求返回码，ble_tx_octets 为空表示未观察到 DLE 事件。ble_actual_dBm 为控制器档位读回，ble_rssi_start/end 为板端接收信号。ble_alloc_failures 是分配失败次数，包含在 ble_retries 缓冲等待次数中。ble_backoff_ms 统计请求退避的时长。send_ms 是提交分片的累计耗时，无法直接推断空口时间。JPEG 组需要收到并解码全部图片，且 late_frames、queue_drops、missed 均为零。不能将固定测试字节当作 JPEG，或将未生效的候选当作优化收益。

## 相机采集与 PSRAM 历史帧（revision 9）

当前电脑热点板址为 `10.42.0.96`，使用 placement 时默认已指定。单独运行 pb 前设置 `export POWERBENCH_HOST=10.42.0.96`。确认 status 返回 revision 9、pm_available 和 active_available 为 true。仅用 PPK2 供电，沿用 5 V。固定光照、机位、天线和热点位置。锁曝光时画面不会自动跟随光照变化。

每套可独立运行。先在 nRF Connect 开始录波，确认电流曲线在走。每套先做一次 4 fps 逐张上传定位，60 秒应收齐 240 张，此前约 130–135 mW。回车正式开始，r 重测定位，q 仅保留定位数据退出。正式第 1 组重复参考。以下时长包含一次定位，不含手动等待。结束后停止录波并保存 .ppk2。加 `--dry-run` 预览，加 `--start-case N` 从第 N 组续测并写入新目录。

```bash
.venv/bin/python -m power_benchmark.placement --suite camcombo
.venv/bin/python -m power_benchmark.placement --suite camexp
.venv/bin/python -m power_benchmark.placement --suite camcpu
.venv/bin/python -m power_benchmark.placement --suite history
```

固定为 384×384 JPEG Q10，20 MHz XCLK，retain，帧间门控与自动轻睡，麦克风关，CPU 240/80 MHz（另有 160/80 对照）。B8 用电脑热点 TCP pull，MAX 8 ms，listen 5，11 dBm。B15 测量期间关闭 WiFi，结束后自行重连。所有组均匀拍摄，每组 60 秒。

| 套件 | 组数及耗时 | 位置参考之后的顺序 |
|---|---|---|
| camcombo | 9 组，约 13 分钟 | 8 fps，原始每秒全传一批，锁定曝光和增益并在等帧时降频后全传一批，同样设置下缓存并传 1 fps，再加每 10 秒补帧。四项倒序重复 |
| camexp | 17 组，约 20 分钟 | 4、8 fps 各做 B15 的 auto、warm、lock、short，再倒序重复 |
| camcpu | 17 组，约 21 分钟 | 4、8 fps 各做 B15 的 240、160、240 等帧降至 80，再倒序重复。每档 fps 追加 B8 每秒全传一批的 240 和等帧降频对照，各一次 |
| history | 25 组，约 33 分钟 | 4、8 fps 各做 B8 联网拍不传、仅缓存不传、无缓存传 1 fps、缓存传 1 fps、缓存传 1 fps 且每 10 秒补帧、无历史缓存每秒全传一批。六项倒序重复 |

固定套件忽略自定义新控制。手工组合用 `run B8` 或 `run B15`。例如 8 fps 全采、每秒发一张、每 10 秒补上一周期漏传的 7 张，同时锁曝光和降频。

```bash
.venv/bin/python -m power_benchmark run B8 --host 10.42.0.96 --seconds 60 \
  --size 384x384 --fps 8 --quality 10 --camera-off retain --idle-mhz 80 \
  --gate-xclk --auto-sleep --wifi-ps max --wifi-active-ms 8 --tx-dbm 11 \
  --wifi-pull --pipeline --queue-depth 8 --wait-low --exposure lock \
  --cache-kib 1024 --send-every 8 --replay-every 10
```

- `--wait-low` 在取图等待期间保持 CPU_MAX 锁以禁止轻睡，通过 PM 配置将全芯片上限暂时降为 80 MHz，取图后恢复。low_starts 和 low_ends 分别记录等待前后读到 80 MHz 的次数。两者均应等于 captured。切换成本计入整板功耗。
- `--exposure auto` 沿用原始启动。warm 在测量前预拍 10 张。lock 再锁定此时曝光与增益，short 进一步把曝光行数减半，可能使图像变暗。三组读取 HTS/VTS、曝光行数 lines 和增益 gain16（除以 16），auto 未读取时填零。预热能耗在窗口外。联网新套件接收端只记录平均灰度 mean_luma（0–255），可检查亮度偏移，不能替代画质评估。
- `--cache-kib` 为 0 或 128–4096。历史缓存与发送队列独立，正式组用 1 MiB 循环写入全部 JPEG，每张外加 8 字节，满后按整帧淘汰，重启清空。cache_us_frame 统计每张写入调用耗时，history_span_s 用保留帧数估计首末帧跨度。capture_bytes_mean 统计全采样，jpeg_bytes_mean 仅统计上传。
- `--send-every N` 传序号 N、2N、3N 等。可选 `--replay-every K` 在第 K、2K 等次先传当前图，再从缓存取上一周期中略过的 N−1 张。例：8 fps 第 10 秒传 #80 再传 #65–71，#72 已在上一秒发送。历史帧序号最高位置 1，电脑独立检查原序号和 JPEG。固定定时模拟回溯，无实时云端请求。60 秒内 4/8 fps 分别期望 60 张实时加 18/42 张历史。cache_miss、queue_drops、missed、late_frames 和 issues 均需检查。

完成后用对应的正式日志和录波生成 CSV。例中的 RUN 和 REC 替换为实际路径。

```bash
.venv/bin/python -m power_benchmark.report "$RUN/formal/all.jsonl" --ppk2 "$REC" --voltage 5
```

用 full_mW 做整段比较，另看 center40_mW（第 10–50 秒，覆盖四个 10 秒补帧周期）判断首尾影响。出现 late_frames 需单独列出，收齐与按时送达分开判断。wait_ms_mean 为等帧耗时，dma_ms_mean 从驱动的帧时间戳到取图返回，两者有重叠。long_wait_phase1/2/3 按帧号 1、2、3 循环分组，统计等待至少 40 ms 的次数。history 同 fps 组内分别差分仅缓存与拍不传、缓存传 1 fps 与无缓存传 1 fps、补帧与缓存传 1 fps。最后一项乘 10 秒可估算每次补帧的增量 mJ。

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
- 默认 `--no-wifi-sleep --tx-dbm 19.5 --no-mic`。用 `--wifi-sleep` 开启 WiFi 最小 modem 省电，用 `--tx-dbm 11` 等限制最大发射功率。无线关闭的组不应用 WiFi 参数。`--mic` 单独使用时只启用 16 kHz PDM 硬件和 DMA。R12 的 `--mic --auto-sleep` 持续读取并丢弃 PCM，`--apb-lock --auto-sleep` 提供关麦持锁对照，`--work pm-idle` 允许不拍照时释放采集 CPU 锁。B0/B13 禁止开启麦克风，B9/B14 仅在工作期启用。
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

## 电脑热点位置检查与 13 组 WiFi 复测

适用于本机 Linux 热点 wlp0s20f3 和已连接的 R8 PM 固件。先在 PPK2 开始录制，检查和正式组可以共用一次录制。

```bash
cd /home/lc/esp32sense/collector
.venv/bin/python -m power_benchmark.placement
```

先测 60 秒标配。观察 5 V 下的 PPK2 平均电流，之前约 41 mA，收齐 240 张，轻睡约 56%，热点接收速率中位数约 58.5–65 Mbps。这些是历史参考，场景和 JPEG 大小也会影响结果。试跑结束后，输入 r 再回车可以重复检查，q 再回车只保存检查，直接回车自动进行正式组。正式测量约 15 分钟，尽量保持场景、机位、天线、接线和热点距离不变。跑完再停止和保存 PPK2。终端不读取 PPK2，热点速率统计来自相邻采样间接收字节增加至少 1000 B 的快照。

每组 60 秒，B8 384×384 Q10，逐帧采集，4 槽队列，CPU 240/80 MHz，麦克风关，retain 和帧间停 XCLK。每对先 4 fps 后 1 fps。#1/2 标配为 11 dBm、MIN、默认活跃时间、自动轻睡、逐帧发送。#3/4 改用 8 ms，#5/6 在 8 ms 下改为 MAX 监听间隔 5，#7/8 为 MIN 8 ms 两张一批，#9/10 为标配改 19.5 dBm，#11/12 为 MIN 8 ms 关自动轻睡，#13 重复 #1。

输出在 power-results/placement-日期-时间/ 下。check-01 等为位置检查，formal 为正式数据，各自包含 all.jsonl 和 ap.csv。附加 --dry-run 仅列配置，--start-case N 跳过检查并从正式第 N 组起在新目录续测。需要换硬件或地址时显式传 --host、--interface 和 --mac。中断后先等板子结束当前测量并回到待命。

### 均匀拍摄后合批上传

沿用 R8 PM 固件和电脑热点，固定机位、光照和天线。开始 PPK2 录制，再执行下面的命令。位置检查为 4 fps 逐帧上传，5 V 下参考约 26 mA。回车进入正式组，r 重测位置，q 结束。正式 18 组各 60 秒，含重连约 22–24 分钟。可加 `--dry-run` 查看计划或 `--start-case N` 续测。

```bash
.venv/bin/python -m power_benchmark.placement --suite batch
```

384×384 Q10，MAX 监听 5，最短活跃时间请求 8 ms，11 dBm，自动轻睡，帧间关 XCLK。按固定周期逐张拍摄，全部 JPEG 保留到凑满一批，依次写入同一 TCP 连接。每张有独立帧头。bursts 统计应用层释放批次，实际射频唤醒次数可能不同。

|组号|fps|队列槽数|按测试顺序的每批张数|
|---|---:|---:|---|
|1–6|4|4|1、2、4、4、2、1|
|7–14|8|8|1、2、4、8、8、4、2、1|
|15–18|1|4|1、2、2、1|

完整保存 PPK2 后，替换目录名、录波名和实际供电电压。

```bash
.venv/bin/python -m power_benchmark.report power-results/batch-日期-时间/formal/all.jsonl \
  --ppk2 "$HOME/.config/nrfconnect/pc-nrfconnect-ppk/录波名.ppk2" --voltage 5
```

同一帧率内对照首尾逐帧组，比较 full_mW、sleep_pct、jpeg_bytes_mean 及热点速率。检查采集、接收和解码数均为 60 × fps，异常、丢帧或晚到组单列，避免把少发和窗口截断算作节能。每批 N 张的额外排队时间平均为 (N−1)/(2 × fps) 秒，最早一张为 (N−1)/fps 秒，未计实际传输时间。max_gap_ms 表示接收间隔。

### 自动轻睡下的帧率、JPEG 字节数与链路差分

使用 R8 PM 固件，沿用 placement 第 5 组，全部单帧采集、单帧上传。B8 采用 MAX、监听间隔 5、最短活跃时间请求值 8 ms、上限 11 dBm、TCP pull、队列 4。B15 关闭无线。两者均用 384×384 JPEG、相机 retain、XCLK 20 MHz 帧间关闭、CPU 240/80 MHz、麦克风关闭。

1. 固定取景、光照、供电线与天线，先启动 PPK2 录制。在项目根目录执行下面第一条命令。位置检查持续 60 秒，4 fps Q10 参考值约 129 mW，5 V 时约 26 mA。回车进入正式测试。每次正式测试结束后单独保存录波。
2. 可选的第二条命令用于比较另一种链路。保持镜头、内容和供电不变，改变热点与天线的相对位置或遮挡，等稳定后再启动新录制和测试。每种位置单独跑一次。预检看到接收速率和原来差不多时，可调整后用 r 重测。不要在正式组内移动。不要用限应用吞吐量来代替链路速率变化。

```bash
.venv/bin/python -m power_benchmark.placement --suite scaling
.venv/bin/python -m power_benchmark.placement --suite linkscale
```

两条命令均可加 `--dry-run` 查看计划，或 `--start-case N` 在新目录从第 N 组恢复，跳过位置检查。主实验 30 组，预计约 37–40 分钟，短实验 6 组约 8 分钟，另计预检和手动等待。自动重连会占用组间时间。

- 主实验首尾及中间重复 4 fps Q10。第 2、3 组仅开头采一张，之后维持离线或联网不传。固件的 standby 模式不支持相同的自动轻睡，故这两组设周期 1000 秒，只积分第 5 至 55 秒，作为相同电源管理下的空闲参考。
- Q10 下按 1、4、0.5、2、5、8 fps 测离线拍摄 A、联网拍摄不传 B、逐帧上传 C。Q25、Q6 在 1 和 4 fps 分别测 B 和 C。Q 改变压缩程度，分析采用实际接收的十进制 kB/张。高帧率若无法按期完成，保留异常记录用于判断上限。
- 短实验只做链路复测。4 fps Q10 有拍不传对照，Q25、Q6 及 1 fps Q10 仅测整板功耗。对照只在同轮内匹配。

分析命令中替换实验目录与录波名。只有主实验时省略第二个 `--run`，多组链路可追加。电压按实际 PPK2 设置填写。

```bash
REC="$HOME/.config/nrfconnect/pc-nrfconnect-ppk"
.venv/bin/python -m power_benchmark.scaling --voltage 5 \
  --run power-results/scaling-日期-时间 "$REC/主实验.ppk2" \
  --run power-results/linkscale-日期-时间 "$REC/链路复测.ppk2"
```

默认写入第一个目录的 analysis 子目录，可用 `--output` 指定其他目录。只读正式组，剔除有 issues、缺帧或晚到的记录，重复点取有效组中位数。若缺匹配组，相应分项留空。重复组差异较大时先检查机位和链路。

|文件|用途|
|---|---|
|cases.csv|每组完整窗口和去首尾各 1 秒的功率、睡眠、接收速率、RSSI、异常。空闲参考用 power_mW，其他行 power_mW 等于 full_mW。|
|components.csv|离线空闲 D、采集 A−D、保连 B−A、上传 C−B 及各自占 C 的比例。wifi_idle_mW 为联网空闲总功耗，可用 idle_link_delta_mW 与 B−A 比较。保留负差。|
|linearity.csv|仅用 Q10 的 1、4 fps 估算 P = 截距 + 斜率 × fps。anchor=0 的行是独立验证点，误差按实测减预测。斜率为多拍一张的增量 mJ，与整板平均 mJ/张不同。|
|size.csv|同一帧率下用三档 Q 的 (C−B)/fps 对 kB/张做线性拟合。给出 mJ/kB 和最大残差。三档只能作局部估算，结合速率和图像大小跨度判断。|
|links.csv|多轮对同 fps、Q 的总功耗做差，列出 kB/张变化与电脑收图活跃时的接收速率中位数。单轮或无匹配时为空。|

保连和上传差分包含协议处理及睡眠机会变化。电脑每约 20 ms 读一次 AP 统计，取接收字节数增长至少 1000 B 的快照。rx_Mbps 是这些快照的链路速率中位数，payload_kbps 是 JPEG 应用吞吐量。遮挡还可能改变重传、等待和速率选择。不要仅据一个速率中位数拟合通用的每 Mbps 节能系数。
