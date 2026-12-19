# 转写字错率评测工具

使用前为每段音频准备人工核对的参考稿，并确认待评测转写对应同一段音频及时间范围。不要把不同样本直接拼接后计算距离：跨样本边界的对齐可能掩盖错误。样本来源、授权、模型、版本和对照条件应另行记录；本工具只计算文本差异，不能评判候选内容是否保留原意。

## 单样本

```powershell
.venv/Scripts/python tests/evaluation/cer.py --reference 参考稿.txt --hypothesis 分析结果.json --hypothesis-json
```

两份文件均为 UTF-8；去掉 `--hypothesis-json` 时，待评测文件为纯文本。分析 JSON 接受 `transcript.sentences` 或顶层 `sentences`，每条包含 `text`。计算前使用 Unicode NFKC、大小写折叠，并移除非字母数字字符；不会自动转换繁简体或同音词。参考稿为空时拒绝计算，空转写按全部删除计算；字错率可能超过 100%。

## 多样本

创建 UTF-8 JSON 清单，路径相对于清单所在目录，也支持绝对路径。样本编号应使用不含个人信息的代号。

```json
{
  "samples": [
    {"id": "sample-01", "reference": "ref-01.txt", "hypothesis": "result-01.json", "hypothesisFormat": "analysis-json"},
    {"id": "sample-02", "reference": "ref-02.txt", "hypothesis": "result-02.txt", "hypothesisFormat": "text"}
  ]
}
```

```powershell
.venv/Scripts/python tests/evaluation/cer_batch.py --manifest 清单.json
```

`hypothesisFormat` 可为 `text`（默认）或 `analysis-json`。每个样本独立计算，汇总字错率为各样本错误数之和除以参考字符数之和，而非各样本字错率的平均。样本读取失败或数据不合法时会列出失败状态，`summary.cer` 为 `null`、`complete` 为 `false`，命令返回非零退出码；`cerOfSuccessful` 仅反映成功样本，不能当作全体结果。所有样本失败时两者均为 `null`。报告不输出原文或路径，但会包含提供的样本编号。

每次最多 1000 个样本；单对文本各最多 20,000 个有效字符，字符数乘积最多 5,000,000，以限制计算资源。更长材料应按相同时间边界先切分，再用多样本方式汇总；切分边界会影响距离，不同方案比较前应固定分段和规范化规则。相同最短距离存在多种对齐时，替换、删除、插入的分配依固定顺序选择，总错误数不受影响。

本机短句冒烟的来源、实际结果和局限见 [真实语音验证记录](real-speech-verification.md)。正式指标与人工盲审要求见 [交付验收](07-delivery.md)。
