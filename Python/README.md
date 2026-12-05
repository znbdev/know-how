
**脚本**：`netcheck.py`（Python 3.8+ 单文件、仅标准库、已可执行）。它不是只报一个「下载 X Mbps」，而是分层排查后下结论：

- **测**：网关 → DNS → 公网 RTT/抖动/丢包 → Apple `networkQuality` 吞吐与 RPM → Ookla 交叉验证 → `curl` 单流/4 并发/代理对比 → traceroute → PMTU
- **判**：0–100 评分，按签约带宽（`--plan`）或默认 100/20 Mbps 基准判定是否理想
- **归因**：不理想时逐条给出「数值证据 → 原因机理 → 可执行建议」，并单列「已排除的因素」（分层排除法）
- **产出**：`report.html`、`report.md`、`result.json`、`raw/`（每条命令原始输出，可独立复核）

```
python3 netcheck.py                    # 标准体检，约 1–2 分钟
python3 netcheck.py --plan 1000/1000  # 按签约带宽算达成率
python3 netcheck.py --mode full       # 追加 traceroute / MTU
python3 netcheck.py --no-ookla        # 跳过第三方测速（更快）
```
