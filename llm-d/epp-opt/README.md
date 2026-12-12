# EPP-Opt

在 NVIDIA 与 AMD 混部集群里，单卡跑完整个请求和跨卡做 Prefill/Decode 分离（P/D）各有快慢：不同输入长度、输出长度和队列负载下，最优走法并不固定。

**EPP-Opt** 是基于 `llm-d` EPP 的异构路由扩展。它先用默认负载均衡选出一个保底的整请求节点，再调用独立预测服务估算四条候选路径的首字延迟（TTFT）与逐 token 延迟（TPOT），在不明显拉长首字等待的前提下，把请求切到预测总耗时（E2E）最短的路径。

可选的四条路径为：
- **AMD 整请求**：Prefill 与 Decode 都在 AMD 节点完成
- **NVIDIA 整请求**：Prefill 与 Decode 都在 NVIDIA 节点完成
- **AP-ND**：AMD Prefill → NVIDIA Decode
- **NP-AD**：NVIDIA Prefill → AMD Decode

## 1. 路由决策流程

每个请求进来后分两步选路（实现见 [handler.go](handler/handler.go)、[default_scorer.go](handler/default_scorer.go)、[e2e.go](model/e2e.go)）：

1. **选出保底基线**：`default` 调度器综合 KV 缓存空闲率、相对排队长度、前缀缓存命中率（权重 3）以及在途 token 负载（权重 1），先在 AMD 和 NVIDIA 之间挑出一个默认整请求节点。它既是后续比对的基准，也是预测超时或数据缺失时的回退目标。
2. **预测总耗时并择优切换**：一次性向预测服务批量查询四条路径的 `TTFT` 与 `TPOT`（35 ms 超时），结合请求的输出上限估算端到端耗时：

```text
预测 E2E = 预测 TTFT + max(输出上限 − 1, 0) × 预测 TPOT
```

只有同时满足以下两条时才会改走新路径，否则留在默认节点：
- **总耗时更短**：候选路径的预测 E2E < 默认节点预测 E2E
- **首字劣化上限**：候选路径的预测 TTFT ≤ 默认节点预测 TTFT + 5000 ms

```mermaid
flowchart TD
    A["请求进入 EPP"] --> B["按 KV 余量、排队、前缀命中选出默认整请求节点"]
    B --> C["批量预测各可用路径的 TTFT 与 TPOT（35 ms 超时）"]
    C --> D{"预测成功，且存在 E2E 更短、TTFT 最多慢 5 秒的路径？"}
    D -->|否 / 超时回退| E["直接发往默认整请求节点"]
    D -->|是| F["切换到预测 E2E 最短的路径"]
    F --> G{"选中的是否为跨卡 P/D？"}
    G -->|否| H["整请求直发目标节点"]
    G -->|是| I["经内置 P/D 代理先做 Prefill，再由 Decode 拉取 KV 并流式输出"]
```

跨卡 P/D 路径默认关闭。确认目标模型在当前环境下能正常完成 NIXL KV 传输后，再通过部署参数 `--verified-pd ap-nd` 或 `--verified-pd np-ad` 按方向开启。

## 2. 预测服务与在线更新

预测能力由独立 Python 服务 `epp-opt-predictor:8080` 提供，按 `(model, runtime, route)` 为每条路径分别维护一套 `TTFT` 和 `TPOT` 的 XGBoost 回归模型（沿用 `llm-d-latency-predictor` v0.9.0 的均值回归超参，见 [regression.py](predictor/regression.py)）。

- **输入特征（13 维）**：包含请求自身规模（输入 token 数、输出上限、全局在途请求数），以及 Prefill 端和 Decode 端各自的实时负载（扣除前缀命中的实际输入 token 数、运行与等待请求数、KV 缓存占用率、在途 token 数）。整请求路径的两端填入同一节点的状态。
- **流式实测回传（`/v1/observe`）**：流式请求正常结束后，网关把实测的 `TTFT`、`TPOT` 连同请求到达时的特征快照异步回传给预测服务。
- **样本分桶留存**：离线校准数据作为常驻种子长期保留；线上新样本按排队深度、KV 占用率和前缀命中率分桶滚动留存，防止单一流量形态把其他负载区间的历史样本冲掉（见 [contracts.py](predictor/contracts.py)、[storage.py](predictor/storage.py)）。
- **周期重训与门控上线**：后台默认每 60 秒检查一次新数据并切分验证集重训。只有新模型在验证集上误差达标且未比上一版退化时，才会原子切换线上快照；否则继续使用旧模型（见 [service.py](predictor/service.py)）。

EPP 与 Predictor 均通过 `/metrics` 暴露各路径预测值、RPC 耗时、样本桶规模及验证集误差（MAE / RMSE）。

## 3. 构建与部署

### 构建镜像

准备与 [upstream.rev](upstream.rev) 一致的 `llm-d-router` 源码目录，分别构建 Go 路由镜像（含 EPP 与 P/D 代理）和 Python 预测器镜像，并导入 K3s 节点（省略末尾 `.oci.tar` 路径则直接构建到本地 Docker）：

```bash
bash ./build.sh /path/to/llm-d-router docker.io/library/epp-opt:xgboost /path/to/epp-opt.oci.tar
bash ./build-predictor.sh docker.io/library/epp-opt-predictor:xgboost /path/to/predictor.oci.tar

sudo k3s ctr -n k8s.io images import /path/to/epp-opt.oci.tar
sudo k3s ctr -n k8s.io images import /path/to/predictor.oci.tar
```

### 渲染与部署

从集群现有的 `llm-serving-epp` 提取基础配置，渲染并部署 `epp-opt-predictor` 与 `epp-opt`（`--model` 为模型名，`--runtime` 用于区分不同的硬件与 vLLM 配置组合）：

```bash
workdir=$(mktemp -d)
kubectl -n llm-d-serving get deploy llm-serving-epp -o json > "$workdir/router.json"
kubectl -n llm-d-serving get cm llm-serving-envoy \
  -o 'jsonpath={.data.envoy\.yaml}' > "$workdir/envoy.yaml"

python3 render-deployment.py \
  --deployment "$workdir/router.json" \
  --envoy "$workdir/envoy.yaml" \
  --model Qwen3.5-9B-AWQ \
  --runtime 9b-rxe \
  --verified-pd ap-nd \
  --image docker.io/library/epp-opt:xgboost \
  --predictor-image docker.io/library/epp-opt-predictor:xgboost > "$workdir/epp-opt.json"

kubectl apply --server-side -f "$workdir/epp-opt.json"
kubectl -n llm-d-serving rollout status deploy/epp-opt-predictor
kubectl -n llm-d-serving rollout status deploy/epp-opt
```

部署完成后，集群内统一访问入口为 `epp-opt.llm-d-serving.svc.cluster.local:80`。

如果希望冷启动阶段直接具备预测能力，渲染时可通过 `--calibration /path/to/seed.jsonl`（小文件走 ConfigMap）或 `--calibration-pvc <pvc-name>`（大文件存为 PVC 根目录下的 `observations.jsonl`）注入离线校准种子。种子中的 `model` 和 `runtime` 需与部署参数一致，单条格式如下：

```json
{"request_id":"calibration-amd-001","features":{"model":"Qwen3.5-9B-AWQ","runtime":"9b-rxe","route":"amd","input_tokens":2048,"output_budget":256,"in_flight":2,"prefill":{"cached_tokens":576,"running":2,"waiting":0,"kv_cache_usage":0.25,"tokens_in_flight":1024},"decode":{"cached_tokens":576,"running":2,"waiting":0,"kv_cache_usage":0.25,"tokens_in_flight":1024}},"output_tokens":240,"ttft_ms":300,"e2e_ms":5080}
```

## 4. 固定路径校准模式

给新模型或新硬件采集冷启动种子数据时，需要绕过自动选路、强制把压测流量打到指定路径。渲染时加上 `--calibration-namespace <压测命名空间>`，会额外创建 `epp-opt-calibration` Service，通过四个端口分别锁定四条路径（跳过预测查询，但正常记录观测样本）：

| 固定路径 | 校准端口 |
| --- | ---: |
| AMD 整请求 | 18081 |
| NVIDIA 整请求 | 18082 |
| AP-ND | 18083 |
| NP-AD | 18084 |

发起压测的 Pod 需要带上标签 `epp-opt-calibration-client: "true"` 才能通过配套的 NetworkPolicy。采集结束后，去掉 `--calibration-namespace` 重新渲染并应用清单，再清理 `service/epp-opt-calibration` 与 `networkpolicy/epp-opt-calibration` 即可。
