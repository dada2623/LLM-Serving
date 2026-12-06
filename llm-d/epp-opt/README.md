# EPP-Opt

**EPP-Opt** 是基于 `llm-d` EPP 的异构调度扩展，通过注册 `e2e-aware-pd-profile-handler` 插件（与上游 `disagg-profile-handler` 同级），在 **AMD 整请求、NVIDIA 整请求、AMD Prefill → NVIDIA Decode（AP-ND）和 NVIDIA Prefill → AMD Decode（NP-AD）** 四条路径之间做逐请求延迟预测与择优，以降低端到端耗时（E2E），同时约束首 token 延迟（TTFT）增量。

## 1. 调度与决策逻辑

EPP-Opt 不替代默认调度，而是复用默认 `default` profile（`prefix-cache-affinity-filter` + `token-load-scorer`）选出的整请求端点作为**比较基准与回退落点**，同时从 `epp-opt-candidates`（在前缀亲和过滤之前取全池就绪且角色兼容的端点）枚举四条路径参与竞争。

```mermaid
flowchart TD
    A["default profile 选出整请求基线端点"] --> B{"选点成功？"}
    B -->|否| C["沿用 EPP 无可用端点处理"]
    B -->|是| D["冻结输入长度、输出预算、各端缓存命中与负载快照"]
    D --> E["枚举 AMD / NVIDIA 整请求与已验证的 AP-ND / NP-AD"]
    E --> F["过滤快照过期或未认证的 P/D 路径"]
    F --> G["向预测 Pod 批量请求各路径 TTFT / TPOT（超时 35 ms）"]
    G --> H{"基线路径预测有效？"}
    H -->|否| I["回退到默认基线端点"]
    H -->|是| J{"存在 E2E 严格更低且 TTFT ≤ 基线 + 5000 ms 的路径？"}
    J -->|否| I
    J -->|是| K["选择预测 E2E 最低的路径（平局依次按 TTFT、端点 ID 排序）"]
    K --> L["整请求直发，或经 P/D 代理协调 Prefill 与 Decode"]
```

核心判定公式（所有延迟统一为毫秒）：

```text
预测 E2E = 预测 TTFT + max(输出预算 − 1, 0) × 预测 TPOT

允许改判当且仅当：
  1. 候选 E2E < 基线 E2E
  2. 候选 TTFT ≤ 基线 TTFT + 5000 ms
```

其中 `5000 ms` 惩罚护栏借鉴了上游预测延迟路由的 `maxTTFTPenaltyMs` 思路（详见 [预测延迟路由源码分析](<../../docs/参考 llm-d 预测延迟路由源码实现.md#23-关键过滤打分与终选逻辑>)）。

P/D 路径默认关闭，需在对应模型与运行配置下通过实际推理与 NIXL 传输验证后，使用 `--verified-pd ap-nd` 或 `--verified-pd np-ad` 开启。P/D 代理会对目标地址做 InferencePool allowlist 校验，防止 SSRF。

## 2. 独立预测与在线更新闭环

预测与训练合并为一个独立的 CPU Go 服务 `epp-opt-predictor:8080`（[service.go](predictor/service.go) · [regression.go](predictor/regression.go)），借鉴了上游的批量预测与流式反馈闭环（[预测-观测-训练闭环](<../../docs/参考 llm-d 预测延迟路由源码实现.md#3-预测-观测-训练闭环源码逻辑>)）：

1. **在线预测（`/v1/predict`）**：EPP 在一次默认限时 **35 ms** 的 RPC 中发送所有合格路径的 9 维特征（输入长度、输出预算、Prefill/Decode 各自的未命中 token 与 running/waiting 负载、在途请求数）。服务超时、不可达、特征过期（超过 `metricsMaxAgeSeconds: 10`）或基线预测缺失时，直接回退到默认端点。
2. **流式观测与反馈（`/v1/observe`）**：EPP 仅在收到首个真实生成的 SSE delta 时记录实测 TTFT（过滤 role/finish/usage/keepalive 等空事件），在流式自然结束且拿到 `usage.completion_tokens` 后计算 `TPOT = (E2E - TTFT) / (输出 token - 1)`，校验 `x-epp-opt-executed-pd` 后异步上报给预测服务。
3. **KNN 回归与热更新**：按 `(model, runtime, route)` 分组拟合，在训练样本 min/max 覆盖范围内取最多 **12 个近邻**做距离加权回归。预测 Pod 启动时加载校准种子与 PVC 中的持久化样本，随后每分钟结合最近 8,192 条线上反馈重训；按请求 ID 划分约 25% 验证集检查 WAPE（冷启动要求 TTFT 与 TPOT 均不超过 50%），通过后持久化至 PVC 并原子切换内存模型版本。

## 3. 构建与部署

### 构建镜像

准备 `upstream.rev` 指定的 `llm-d-router` checkout，执行构建（包含 EPP、P/D 代理与预测服务；省略第三个参数则仅构建 Docker 镜像，传入 `.oci.tar` 路径则生成供 containerd 导入的归档）：

```bash
./build.sh /path/to/llm-d-router docker.io/library/epp-opt:four-path /path/to/epp-opt.oci.tar
```

将镜像导入 EPP 和预测 Pod 可调度的 K3s 节点 containerd。

### 渲染与部署

从现有 Router 提取配置并渲染部署清单（`--model` 指定模型名，`--runtime` 标识当前模型、GPU 与 vLLM/KV 配置组合）：

```bash
workdir=$(mktemp -d)
kubectl -n llm-d-serving get deploy llm-serving-epp -o json > "$workdir/router.json"
kubectl -n llm-d-serving get cm llm-serving-envoy \
  -o 'jsonpath={.data.envoy\.yaml}' > "$workdir/envoy.yaml"
python3 render-deployment.py \
  --deployment "$workdir/router.json" --envoy "$workdir/envoy.yaml" \
  --model Qwen3.5-9B-AWQ --runtime 9b-rxe \
  --verified-pd ap-nd \
  --image docker.io/library/epp-opt:four-path > "$workdir/epp-opt.json"
kubectl apply --server-side -f "$workdir/epp-opt.json"
kubectl -n llm-d-serving rollout status deploy/epp-opt-predictor
kubectl -n llm-d-serving rollout status deploy/epp-opt
```

部署后对外入口为 `epp-opt.llm-d-serving.svc.cluster.local:80`。如需携带冷启动校准数据，可加 `--calibration /path/to/calibration-seed.jsonl`（小于 1 MiB 走 ConfigMap 挂载），或将较大文件以 `observations.jsonl` 放入 PVC 后使用 `--calibration-pvc <claim-name>`。

单条样本格式示例（路径名支持 `amd`、`nvidia`、`ap-nd`、`np-ad`，整请求两端填写同一端点状态）：

```json
{"request_id":"calibration-amd-001","features":{"model":"Qwen3.5-9B-AWQ","runtime":"9b-rxe","route":"amd","input_tokens":2048,"output_budget":256,"prefill":{"cached_tokens":576,"running":2,"waiting":0},"decode":{"cached_tokens":576,"running":2,"waiting":0}},"output_tokens":240,"ttft_ms":300,"e2e_ms":5080}
```

## 4. 固定路径校准模式

校准模式与自动选路共用同一个 `epp-opt` Deployment。渲染时加上 `--calibration-namespace <压测命名空间>`，会额外暴露 `epp-opt-calibration` Service 的四个固定路径端口：

| 路径 | 校准端口 |
| --- | ---: |
| AMD 整请求 | 18081 |
| NVIDIA 整请求 | 18082 |
| AP-ND | 18083 |
| NP-AD | 18084 |

Envoy 在普通端口会剥离外部校准头，而在校准端口按端口写入目标路径并跳过预测查询；压测 Pod 需带有 `epp-opt-calibration-client: "true"` 标签以通过 NetworkPolicy。若高并发固定路径压测触发 EPP 在途排队限流（默认阈值 `5`），可在 `render-deployment.py` 中调整 `CALIBRATION_QUEUE_THRESHOLD`（如设为 `40`）覆盖 `epp-opt-calibration-utilization-detector` 的 `queueDepthThreshold`。

校准验收完成后，去掉 `--calibration-namespace` 重新渲染并应用配置，随后清理 `service/epp-opt-calibration` 与 `networkpolicy/epp-opt-calibration`。
