# HD-EPIC 证据相位和分段消融

在已有 E0–E6 和 phases 结果的云端账户中执行

```bash
tmux new -ds epic-abl 'bash ~/esp32sense/collector/benchmarks/run-hdepic-ablation.sh'
tail -f ~/hdepic-14/run.log
```

默认只跑 action182 和 offline316 两套，每套 8 种前中后 1 / 4 fps 的组合。每条录制用固定哈希排序均衡分配一个 1 fps 相位，0、250、500、750 ms 各 27 条。全部组合共享录制时钟。仅用 `--full` 时才运行下文的旧版完整矩阵。可用 `--sections action182` 等参数指定阶段。按题原子写入，重跑跳过已完成的题。配置与旧结果有差异时会停止。用 `--check` 仅检查输入与采样计划，`--smoke` 在单独目录对部分样本的稀疏及最长输入做真实推理。

## 时间定义与可选完整矩阵

- phase 复用上一轮证据窗内的帧和已完成的预测。从证据末帧沿 4 fps 缓存往前按 250 ms 遍历所有离散偏移。五档 0.25、0.5、1、2、4 fps 分别为 16、8、4、2、1 个相位。相位 0 与最初对照一致。计入 299 题的裁剪版和 17 题的原片，保留原实验时间轴。
- action182 只用按时间边界匹配的 182 题。hdepic-action-times.csv 来自本地 logs/egostream-expansion/temporal/questions.csv 的唯一匹配，时间为裁剪视频内的毫秒数。HD-EPIC 标注排除勘误，起点须匹配证据起点、终点须匹配证据终点减 2 秒，容差 5 ms。实际匹配的边界与上述关系一致。该映射为推断。前段为动作前 2 秒，中段为动作本身，后段为动作后 2 秒。输入严格早于即时提问。
- offline316 的中段为整个官方证据窗，前后各 2 秒。后段允许看到提问之后，只作离线诊断。#1589 的后段只能取到约 1.57 秒，结果标记 truncated_post。
- 两套分段实验都从 30 fps 原片按原始录制的连续时钟生成 4 fps 候选帧，每个采样点取不晚于它的最近源帧，按真实 PTS 划分左闭右开区间。片段边界不重置采样相位。可以用原片恢复裁剪范围外的上下文，因此请在各自实验内配对比较。phase 的 phase_ms 表示相对末帧向前的偏移，分段实验则表示相对原始录制起点向后的偏移。
- 使用 `--full` 时，分段实验五档固定帧率均做前、中、后全部开关组合，共享无图基线。另以三段 1 fps 为基准，分别将一段提升至 2 或 4 fps，共 42 种配置。混合配置共用同一采样时钟，遍历最慢档的全部相位。根据每题有序帧编号复用相同输入的确定性预测，空输入使用之前的 E0。
- 模型及选项顺序沿用原实验。Qwen3-VL-8B-Instruct，256 px JPEG Q60，图像按时间顺序排列。仅模型输入含视频证据和问题选项，动作标签及时间信息只供构造实验及统计。

## 结果

默认输出至 `~/hdepic-14/<阶段>/`，使用 `--full` 则输出至 `~/hdepic-ablation/<阶段>/`。各目录保存每题原始记录 questions/*.json、相位明细 by_phase.csv、逐题均值 paired.csv、汇总 summary.csv。主准确率先题内平均，再对题等权平均。short40 和 long142 仅针对有匹配的题。pre、mid、post 为设定帧率，0 表示关闭。present_pct 为实际收到至少一帧的比例，empty_pct 表示整次输入无图，nonempty_accuracy_pct 只作诊断。phase 的 mid 表示官方证据窗。action_hit_pct 使用动作区间内至少一帧的判据。

分段另有 effects.csv。pre、mid、post 是改动前的帧率，changed 和 new_rate 给出变化，delta_pp 为按题配对的准确率百分点变化。improved 和 worse 统计题内平均分增加或减少的题数。extra_frames 为平均新增帧数。帧数不等时不宜单独归因于时机。
