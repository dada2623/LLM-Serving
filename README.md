# LLM-Serving

这是一个运行在三节点 Linux K3s 集群上的异构 GPU 推理实验平台，使用 **NVIDIA RTX 5070 Ti** 与 **AMD RX 7800 XT** 部署 vLLM，并通过 `llm-d` 与自研的 **EPP-Opt** 调度插件验证跨厂商 Prefill/Decode（P/D）分离推理与端到端延迟优化路由。

## 集群与核心组件

NAS 运行 K3s Server，两台 CachyOS 主机作为 GPU Agent，模型服务与路由组件均部署在 `llm-d-serving` 命名空间：

| 组件 | 说明 |
| --- | --- |
| `vllm-nvidia` | RTX 5070 Ti，运行 `vllm/vllm-openai:v0.33.0`，申请 `nvidia.com/gpu` 与 `llm-d.ai/soft-roce` |
| `vllm-amd` | RX 7800 XT，运行 `vllm/vllm-openai-rocm:v0.33.0`，申请 `amd.com/gpu-rx-7800-xt` 与 `llm-d.ai/soft-roce` |
| `llm-serving-epp` | 默认 Envoy/EPP 入口，基于前缀亲和与负载在双端之间分配整请求 |
| `epp-opt` | 实验性四路径优化调度入口，支持在整请求与跨厂商 P/D 之间逐请求择优 |

生产配置 `9b-rxe` 运行 **Qwen3.5-9B-AWQ**（`TRITON_ATTN`，16,384 上下文，每端 8 个并发序列槽位）。跨节点 P/D 分离推理时，Decode 端通过 UCX Soft-RoCE（`rc_verbs/rxe_llm:1`）经 CPU staging buffer 从 Prefill 端拉取 KV Cache，控制面元数据走 TCP。双向（`AMD → NVIDIA` 与 `NVIDIA → AMD`）P/D 握手与 KV 传输均已通过验证，详情见 [Soft-RoCE 配置](llm-d/pd/soft-roce/README.md) 与 [P/D 验证说明](llm-d/pd/README.md)。

## 快速部署与验收

完成 GPU 节点准备、模型权重拉取和镜像导入后，可在仓库根目录检查集群并部署 `9b-rxe`：

```bash
./llm-d/scripts/check-cluster.sh
./llm-d/pd/soft-roce/deploy.sh rxe --dry-run
./llm-d/scripts/deploy.sh 9b-rxe linux
./llm-d/scripts/status.sh
./llm-d/scripts/smoke.sh
```

验收 `epp-opt` 入口：

```bash
LLMD_ROUTER_SERVICE=epp-opt ./llm-d/scripts/smoke.sh
```

更多节点准备与部署细节见 [LLM-D 部署说明](llm-d/README.md)。

## EPP-Opt 四路径自动调度

EPP-Opt 在 EPP 中注册了 `e2e-aware-pd-profile-handler` 插件（[handler.go](llm-d/epp-opt/handler/handler.go)），以默认 Router 选出的整请求端点作为基线和回退保底，同时向独立预测 Pod 批量请求各候选路径的 TTFT 与 TPOT，结合本次请求的输出预算计算端到端耗时：

```text
预测 E2E = 预测 TTFT + max(输出预算 − 1, 0) × 预测 TPOT
```

```mermaid
flowchart TD
    A["默认 Router 选择整请求基线端点"] --> B{"基线可用？"}
    B -->|否| C["沿用 EPP 默认处理"]
    B -->|是| D["枚举四条路径并批量预测 TTFT / TPOT / E2E"]
    D --> E{"存在预测 E2E 严格更低且 TTFT 增量 ≤ 5000 ms 的路径？"}
    E -->|否| F["保留默认基线端点"]
    E -->|是| G["切换至预测 E2E 最低的路径（整请求直发或经代理协调 P/D）"]
```

可选路径包括 **AMD 整请求**、**NVIDIA 整请求**、**AMD Prefill → NVIDIA Decode（AP-ND）** 与 **NVIDIA Prefill → AMD Decode（NP-AD）**。P/D 方向默认关闭，需经过对应模型与运行配置的实测验证后，通过 `--verified-pd ap-nd` / `--verified-pd np-ad` 显式启用。详细设计与构建方式见 [EPP-Opt 文档](llm-d/epp-opt/README.md) 与 [E2E 插件配置](llm-d/epp-opt/epp-opt-benefit-plugins.yaml)。

## EPP-Opt 压测结论

在 Qwen3.5-9B-AWQ（每端 8 个并发槽位）的 27 波配对压测中，原始 Envoy/EPP 与 EPP-Opt 均完成 **306/306** 条目标请求。EPP-Opt 自动将 **13 条长上下文/长输出请求（2048 输入 / 2048 输出）** 调度至 `AMD Prefill → NVIDIA Decode`，执行去向与 Decode 侧 NIXL 传输均已核验（[完整压测报告](benchmark/baseline/20261128-benefit/REPORT.md) ）：

| 指标 | 原始 Envoy/EPP | EPP-Opt | 变化 |
| --- | ---: | ---: | ---: |
| AMD 整请求 / NVIDIA 整请求 / AP-ND | 144 / 162 / 0 | 142 / 151 / 13 | P/D +13 条 |
| E2E P50 | 26.34 s | 25.65 s | −2.62% |
| TPOT P50 | 29.42 ms/token | 27.78 ms/token | −5.59% |
| TTFT P50 | 0.76 s | 0.94 s | +24.17% |
| TTFT ≤ 5 s 达标数 | 266/306 | 251/306 | −15 条 |

在触发 AP-ND 的长请求上，原本走 AMD 整请求的 6 条请求 E2E P50 从 **69.19 s 降至 56.91 s**，原本走 NVIDIA 整请求的 7 条从 **56.21 s 变为 56.66 s**。

实际 P/D 的收益在当前本地环境中相对有限，主要受限于硬件条件：两台部署 vLLM 的物理机仅通过 2.5G 交换机互联，KV Cache 交换走需要经过 CPU buffer 的 Soft-RoCE（RXE）协议。
若更换为支持硬件 RDMA 的高速网卡，两端交换 KV Cache 的速度会有极大提升，优化效果也会随之改变；而不同硬件条件下各路径的实际优劣，正是由模型的校准环节自动测量并识别的。
