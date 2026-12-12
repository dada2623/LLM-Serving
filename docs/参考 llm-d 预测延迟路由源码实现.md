# 参考 llm-d 预测延迟路由源码实现

**本文梳理上游 `llm-d` 预测延迟路由（Predicted Latency Routing）的核心源码逻辑，以及本地 `EPP-Opt` 对其架构与实现方式的借鉴和改造。** 重点关注 EPP 调度插件链路、预测-观测-训练闭环以及 P/D sidecar 的 KV 交接机制。

## 1. 源码定位与参照版本

上游预测延迟路由的核心代码分布在两个仓库中，配置层由 `llm-d` 的 Helm values 串联：

| 仓库 | 参照版本 | 核心职责 |
|---|---|---|
| `llm-d-router` | `v0.9.0`（本地 `EPP-Opt` 固定基线 `8f372a856464be9cf6fb009b6b433d43af531ddb`） | EPP 调度主链路、`predictedlatency` 钩子、打分/过滤/终选插件、`disagg` 处理器与 `routing-proxy` P/D 代理 |
| `llm-d-latency-predictor` | `v0.9.0` | Python 训练服务（`training_server.py`）与预测服务（`prediction_server.py`），负责回归模型拟合、同步与在线推理 |
| `llm-d` | `guides/predicted-latency-routing/` | 声明插件组合的 Helm values（如 `predicted-latency-pd.values.yaml`、`predicted-latency.values.yaml`、`predicted-latency-slo.values.yaml`） |

参考链接：[llm-d-router v0.9.0](https://github.com/llm-d/llm-d-router/tree/v0.9.0) · [llm-d-latency-predictor v0.9.0](https://github.com/llm-d/llm-d-latency-predictor/tree/v0.9.0) · [上游 predicted-latency-pd.values.yaml](https://github.com/llm-d/llm-d/blob/97fb21ea01d0a88764216421a0e30349889c8244/guides/predicted-latency-routing/router/predicted-latency-pd.values.yaml) · [本地基线版本](../llm-d/epp-opt/upstream.rev)

## 2. EPP 调度主链路与插件源码逻辑

在 `llm-d-router` 中，单次请求的调度依次经过 **DataProducer 准备 → ProfileHandler 多阶段编排 → Filter / Scorer / Picker 选点 → PreRequest 写回路由 Header**。

```mermaid
flowchart TD
    A["Director 运行 DataProducer：approx-prefix-cache 与 predicted-latency"] --> B["disagg-profile-handler.Pick() 先运行 Decode profile"]
    B --> C["Decode：decode-filter → tpot-scorer → weighted-random-picker"]
    C --> D["always-disagg-pd-decider 返回 true，触发 Prefill profile"]
    D --> E["Prefill：prefill-filter → loose-affinity-filter → ttft-scorer → weighted-random-picker"]
    E --> F["ProcessResults() 设 Decode 为主端点；PreRequest() 写入 x-prefiller-host-port"]
```

### 2.1 调度前的数据准备（`Director` + `DataProducer`）

`Director` 在进入 `Scheduler` 之前先对候选端点执行注册的 `DataProducer`（[director.go](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/epp/requestcontrol/director.go#L296-L320)）：

- `approx-prefix-cache-producer`：计算请求与各候选端点的近似前缀缓存命中块数。
- `predicted-latency-producer`：提取请求长度、缓存命中率、端点负载和在途 Prefill token 等特征，向预测服务发起批量预测，并将结果以 `LatencyPredictionInfo` 写入请求上下文，供后续 Filter 和 Scorer 读取（[dataproducer_hooks.go](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/epp/framework/plugins/requestcontrol/dataproducer/predictedlatency/dataproducer_hooks.go#L38)）。

### 2.2 Profile 编排与角色分工

YAML 中虽然通常先声明 Prefill profile，但 `disagg-profile-handler.Pick()` 在运行时**先执行 Decode profile**，再由 decider 插件（P/D 模式下为 `always-disagg-pd-decider`）决定是否继续执行 Prefill profile（[disagg_profile_handler.go](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/epp/framework/plugins/scheduling/profilehandler/disagg/disagg_profile_handler.go#L263-L340) · [always_disagg_pd_decider.go](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/epp/framework/plugins/scheduling/profilehandler/disagg/always_disagg_pd_decider.go)）：

| 阶段 | 插件组合 | 源码逻辑 |
|---|---|---|
| 选 Decode | `decode-filter` → `tpot-scorer` → `weighted-random-picker` | `ttftWeight: 0, tpotWeight: 1`，仅按预测 TPOT 打分 |
| 选 Prefill | `prefill-filter` → `loose-affinity-filter` → `ttft-scorer` → `weighted-random-picker` | `ttftWeight: 1, tpotWeight: 0`，结合前缀亲和过滤与预测 TTFT 打分 |
| 写回结果 | `disagg-profile-handler` + `disagg-headers-handler` | `ProcessResults()` 将 Decode 设为主端点；`PreRequest()` 将 Prefill 的 `IP:port` 写入 `x-prefiller-host-port` |

### 2.3 关键过滤、打分与终选逻辑

1. **缓存亲和的 TTFT 惩罚阈值（`loose-affinity-filter`）**：
   过滤器将前缀匹配块占比达到 `0.8` 的候选归为亲和组，其余为非亲和组。两组都存在且配置 `ttftSource: latencyPredictor` 时，比较两组各自最低的预测 TTFT：
   $$\text{亲和组最低预测 TTFT} - \text{非亲和组最低预测 TTFT} > \text{maxTTFTPenaltyMs (5000 ms)}$$
   当超过阈值（例如亲和组最低 6.2 s、非亲和组最低 0.8 s，差值 5.4 s）时，过滤器放弃强亲和限制，放开全体候选参与后续打分（[prefixcacheaffinity/plugin.go](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/epp/framework/plugins/scheduling/filter/prefixcacheaffinity/plugin.go#L165-L210) · [TTFT 数据来源](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/epp/framework/plugins/scheduling/filter/prefixcacheaffinity/plugin.go#L240-L267)）。
2. **延迟余量打分与回退（`latency-scorer`）**：
   基于预测延迟相对于 SLO 的余量计算得分：先按是否存在负余量分桶，在某一维度无差异时对权重进行重归一化；当所有候选都缺少有效预测时，自动回退到由 KV 利用率、队列长度和前缀缓存构成的复合评分（[scorer/latency/plugin.go](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/epp/framework/plugins/scheduling/scorer/latency/plugin.go#L153-L335)）。
3. **概率终选（`weighted-random-picker`）**：
   按打分结果做加权随机抽样，避免多个近似最优候选同时被单一热点打满（[weightedrandom/picker.go](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/epp/framework/plugins/scheduling/picker/weightedrandom/picker.go#L109)）。

## 3. 预测-观测-训练闭环源码逻辑

上游通过 Go 侧的请求控制钩子与 Python 侧的两个常驻容器（`training-server`、`prediction-server-1`）构成在线闭环：

1. **特征提取与批量预测（`Produce()`）**：
   收集输入 token 数、前缀匹配率、端点指标与在途 Prefill token 等特征，批量请求 `prediction-server`（Router Chart 默认 `localhost:8001`）获取各候选的 TTFT/TPOT，写入请求上下文供调度和后续观测共享（[prediction.go](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/epp/framework/plugins/requestcontrol/dataproducer/predictedlatency/prediction.go#L45)）。
2. **请求与流式响应观测（`PreRequest` + `ResponseBody`）**：
   `PreRequest` 冻结调度时的特征与选择；`ResponseBody` 在流式响应（`streamingMode: true`）中记录首 token 时间与 token 间隔。在 P/D 模式下，TTFT 样本定义为 **EPP 收到请求到看到首输出**的时间（覆盖排队、Prefill、KV 交接与 Decode 首输出），并在训练样本中关联到所选 Prefill 端点的状态；TPOT 则从 Decode 流式响应的 token 间隔采样（[requestcontrol_hooks.go](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/epp/framework/plugins/requestcontrol/dataproducer/predictedlatency/requestcontrol_hooks.go#L42) · [P/D TTFT 归因](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/epp/framework/plugins/requestcontrol/dataproducer/predictedlatency/requestcontrol_hooks.go#L253-L294)）。
3. **模型训练与跨容器同步**：
   `training-server`（默认 `localhost:8000`）接收观测样本并训练回归模型，落盘为 `/models/ttft.joblib` 和 `/models/tpot.joblib`；`prediction-server` 通过 HTTP 接口从训练端拉取模型同步至 `/server_models/` 并热加载。Chart 默认给两容器挂载 `emptyDir`，Pod 重建会清空已训练模型（[_latency-predictor.tpl](https://github.com/llm-d/llm-d-router/blob/v0.9.0/config/charts/routerlib/templates/_latency-predictor.tpl) · [training_server.py](https://github.com/llm-d/llm-d-latency-predictor/blob/v0.9.0/training/training_server.py#L1303) · [prediction_server.py](https://github.com/llm-d/llm-d-latency-predictor/blob/v0.9.0/prediction/prediction_server.py#L155)）。
4. **指标暴露**：
   Prometheus 暴露 `inference_objective_request_predicted_ttft_seconds` 与 `inference_objective_request_ttft_seconds` 等直方图，用于在线核对预测误差（[metrics.go](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/epp/framework/plugins/requestcontrol/dataproducer/predictedlatency/metrics.go)）。

## 4. P/D Sidecar 与 NIXLv2 KV 交接逻辑

虽然 EPP **先选 Decode、再选 Prefill**，但推理执行时**先做 Prefill、再做 Decode**，协调逻辑由 Decode Pod 内的 `routing-proxy` sidecar 完成：

1. EPP `disagg-headers-handler.PreRequest()` 把选中的 Prefill `IP:port` 写入请求头 `x-prefiller-host-port`（[disagg_headers_handler.go](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/epp/framework/plugins/scheduling/profilehandler/disagg/disagg_headers_handler.go#L90-L136)）。
2. 请求到达 Decode Pod 的 `routing-proxy`（`:8000`）后，`connector_nixlv2.go` 构造一个限量（`max_tokens=1`）、非流式的 Prefill HTTP 请求发往远端 Prefill 实例，并从返回体提取 `kv_transfer_params`（[chat_completions.go](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/sidecar/proxy/chat_completions.go#L61) · [connector_nixlv2.go](https://github.com/llm-d/llm-d-router/blob/v0.9.0/pkg/sidecar/proxy/connector_nixlv2.go#L54)）。
3. proxy 将 `kv_transfer_params` 注入本地 Decode 请求（`:8200`），并恢复原请求的输出预算与流式设置；Decode vLLM 的 `NixlConnector` 据此从远端 Prefill 进程拉取 KV cache，完成后续生成并流式返回。

## 5. 本地 EPP-Opt 如何参考与改造上游源码

本地 `EPP-Opt`（[llm-d/epp-opt](../llm-d/epp-opt/README.md)）复用了 `llm-d-router` 的 EPP 框架与 `NIXLv2` 编排能力，但针对**异构 GPU（AMD / NVIDIA）混合路径决策**做了以下源码级改造：

| 机制 | 上游预测延迟路由（`llm-d-router` + `predictor`） | 本地 `EPP-Opt` 改造实现 |
|---|---|---|
| **ProfileHandler 接入与决策目标** | `disagg-profile-handler` + `always-disagg-pd-decider` 固定走 P/D；角色内分别优化 TTFT（Prefill）与 TPOT（Decode） | 注册同级插件 `e2e-prediction-pd-profile-handler`（[handler.go](../llm-d/epp-opt/handler/handler.go)）。先由 `default` profile 选出整请求基线端点，再从 `epp-opt-candidates` 枚举 `amd`、`nvidia`、`ap-nd`、`np-ad` 四条路径，比较预测端到端耗时 `E2E = TTFT + max(budget-1, 0) × TPOT` 决定是否改判 |
| **5 秒 TTFT 阈值用法** | `loose-affinity-filter` 用 `maxTTFTPenaltyMs: 5000` 在 Prefill 角色内权衡“缓存亲和组 vs 非亲和组”的最低预测 TTFT | `model.Choose()`（[e2e.go](../llm-d/epp-opt/model/e2e.go)）借用 `TTFTPenaltyMS = 5000` 作为**跨路径改判护栏**：仅当候选路径 `E2E < baseline.E2E` 且 `TTFT <= baseline.TTFT + 5000 ms` 时才允许替换基线 |
| **预测触发点与超时回退** | `predicted-latency-producer` 在 `Director` 阶段提前预测，无预测时 `latency-scorer` 使用复合负载打分 | `Handler.ProcessResults()` 在 `35 ms` 内请求 `/v1/predict`。缺少输出上限、基线特征过期、预测失败或基线估算无效时返回 `default` 已选端点。`default` 复用上游 KV、队列、前缀复合得分，并合入官方在途 token scorer。[预测调用](../llm-d/epp-opt/handler/prediction.go) · [复合 scorer](../llm-d/epp-opt/handler/default_scorer.go) |
| **流式首 token 观测** | `requestcontrol_hooks.go` 依赖 EPP 原生 `FirstTokenTimestamp` 观测 TTFT 并归因到 Prefill | [prepare.sh](../llm-d/epp-opt/prepare.sh) 为上游 `pkg/epp/handlers/response.go` 补丁 `GeneratedTokenTimestamp`，通过 [epp_opt_stream.go](../llm-d/epp-opt/observation/epp_opt_stream.go) 过滤 SSE 空事件（role/finish/usage/keepalive），仅在首个真实生成 delta 到达时采样 TTFT，并核对 `x-epp-opt-executed-pd` 后异步上报 `/v1/observe` |
| **预测与训练服务架构** | Python 双容器（`training-server` + `prediction-server-1`）随 EPP Pod 运行，使用 `emptyDir` 和 `.joblib` | 独立 Python CPU 服务 `epp-opt-predictor:8080` 复用 v0.9.0 的 XGBoost `mean` 拟合，按 `(model, runtime, route)` 分组。Prefill 和 Decode 分别采集 KV 利用率与在途 token 数。样本按队列、KV 利用率和前缀匹配度分桶。保留流式标签、校准种子和 WAPE 发布门槛，模型快照写入原有 PVC。[预测器运行说明](../llm-d/epp-opt/README.md#2-预测服务与在线更新) |
| **P/D 代理动态 Decode** | `routing-proxy` 固定部署在 Decode Pod 内，本地固定转发到 `:8200` | 保留上游 `connector_nixlv2.go` 串行编排，通过 [epp_opt.go](../llm-d/epp-opt/sidecar/epp_opt.go) 增加 `EPP_OPT_DYNAMIC_DECODER=true` 模式：从 `x-epp-opt-decoder` 读取目标 Decode 地址，经 `allowlistValidator` 校验防 SSRF 后动态改写后端 `r.URL.Host`，并回写 `x-epp-opt-executed-pd` 供 EPP 验收 |
