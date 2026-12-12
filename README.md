# LLM-Serving

基于三节点 Linux K3s 集群的异构 GPU 推理实验平台：在一台 **NVIDIA RTX 5070 Ti** 和一台 **AMD RX 7800 XT** 上同时部署 vLLM，结合 `llm-d` 与自研的 **EPP-Opt** 路由扩展，验证跨厂商 Prefill/Decode（P/D）分离推理与基于端到端延迟预测的请求调度。

## 集群与核心组件

集群由 1 台 NAS（K3s Server）和 2 台 CachyOS GPU 主机（K3s Agent）组成，所有推理与路由组件运行在 `llm-d-serving` 命名空间：

| 组件 | 角色说明 |
| --- | --- |
| `vllm-nvidia` | RTX 5070 Ti 推理节点，运行 `vllm/vllm-openai:v0.33.0`（挂载 `nvidia.com/gpu` 与 `llm-d.ai/soft-roce`） |
| `vllm-amd` | RX 7800 XT 推理节点，运行 `vllm/vllm-openai-rocm:v0.33.0`（挂载 `amd.com/gpu-rx-7800-xt` 与 `llm-d.ai/soft-roce`） |
| `llm-serving-epp` | 默认 Envoy/EPP 网关，结合前缀缓存亲和度与实时负载在双卡之间分配整请求 |
| `epp-opt` | 四路径延迟优化网关，在双卡整请求与跨厂商 P/D 之间逐请求择优 |

生产配置 `9b-rxe` 运行 **Qwen3.5-9B-AWQ**（`TRITON_ATTN`，16,384 上下文，每卡 8 个并发序列槽位）。执行跨机 P/D 时，控制面走 TCP，Decode 节点通过 UCX Soft-RoCE（`rc_verbs/rxe_llm:1`）经 CPU 缓冲区从 Prefill 节点拉取 KV Cache。`AMD → NVIDIA` 与 `NVIDIA → AMD` 双向握手和 KV 传输均已跑通，详见 [Soft-RoCE 配置](llm-d/pd/soft-roce/README.md) 与 [P/D 验证说明](llm-d/pd/README.md)。

## 快速部署与验收

GPU 节点完成驱动、权重与镜像准备后，在仓库根目录即可检查集群并拉起 `9b-rxe`：

```bash
./llm-d/scripts/check-cluster.sh
./llm-d/pd/soft-roce/deploy.sh rxe --dry-run
./llm-d/scripts/deploy.sh 9b-rxe linux
./llm-d/scripts/status.sh
./llm-d/scripts/smoke.sh
```

节点初始化、离线镜像导入与其他模型配置见 [集群部署说明](llm-d/README.md)。

## EPP-Opt 四路径选路

默认网关只在两张卡之间做整请求分发；EPP-Opt（[handler.go](llm-d/epp-opt/handler/handler.go)）在此基础上把 **AMD 整请求**、**NVIDIA 整请求**、**AP-ND（AMD Prefill → NVIDIA Decode）** 与 **NP-AD（NVIDIA Prefill → AMD Decode）** 纳入统一比对。

每次请求到达时，它先以默认打分选出的整请求节点作为保底基线，再向独立预测服务批量查询各可用路径的 `TTFT` 和 `TPOT`，按本次请求的输出上限估算总耗时：

```text
预测 E2E = 预测 TTFT + max(输出上限 − 1, 0) × 预测 TPOT
```

```mermaid
flowchart TD
    A["请求进入网关"] --> B["默认负载均衡选出保底的整请求节点"]
    B --> C["批量预测四条路径的 TTFT、TPOT 与总耗时 E2E"]
    C --> D{"有路径预测 E2E 更短，且 TTFT 最多慢 5 秒？"}
    D -->|否 / 预测超时| E["直接走默认整请求节点"]
    D -->|是| F["切到预测 E2E 最短的路径（整请求直发，或经代理做跨卡 P/D）"]
```

跨卡 P/D 路径默认关闭，确认目标模型在当前环境下通过 NIXL 传输验证后，再用 `--verified-pd ap-nd` / `--verified-pd np-ad` 按方向开启。实现细节与部署方法见 [EPP-Opt 文档](llm-d/epp-opt/README.md) 与 [插件配置](llm-d/epp-opt/epp-opt-benefit-plugins.yaml)。

## EPP-Opt 压测结论

基于 `Qwen3.5-9B-AWQ`（AMD 与 NVIDIA 各 8 个并发槽位），在两轮正式矩阵加 B1 共 **68 个自动路由配对波次**中，默认 `Envoy/EPP` 与 `EPP-Opt` 各完成 **640 条目标请求**。两者共用同一套 `default` 打分。

默认网关只在双卡整请求间选点，EPP-Opt 的 Predictor 额外在四条路径间择优切换。

- **同起点配对口径**：按同轮、同波次、同输入、同输出上限逐条配对，EPP-Opt 共触发 **14 对**满足条件的换路请求。
- **换路收益**：在 14 对同起点换路请求中，**13 对的实测 E2E 更短，换路成功率为 92.86%**，整体中位 E2E 从 **56.42 s 降至 40.66 s**。

下表各行的 E2E 中位数（P50）与胜出条数均基于该行对应的同一批配对请求逐对统计：

| Envoy/EPP 实走 → EPP-Opt 实走 | Envoy/EPP E2E P50 | EPP-Opt E2E P50 | E2E 更快 / 配对请求 |
| --- | ---: | ---: | ---: |
| AMD 整请求 → AMD Prefill / NVIDIA Decode | 44.04 s | 32.00 s | 11/11 |
| AMD 整请求 → NVIDIA Prefill / AMD Decode | 15.38 s | 18.68 s | 0/1 |
| AMD 整请求 → NVIDIA 整请求 | 68.85 s | 49.76 s | 2/2 |
| **合计** | **56.42 s** | **40.66 s** | **13/14（92.86%）** |
