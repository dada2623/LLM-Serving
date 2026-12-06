# vLLM 跨平台 P/D 部署与验证

本项目在 AMD（RX 7800 XT）与 NVIDIA（RTX 5070 Ti）Linux 节点之间验证了基于 vLLM + `NixlConnector` 的双向 Prefill/Decode（P/D）分离推理。

## 当前架构与配置

现网生产配置 `9b-rxe` 运行 **Qwen3.5-9B-AWQ**，通过 Soft-RoCE（`rc_verbs/rxe_llm:1`）传输 KV Cache（详见 [9B Soft-RoCE 配置](soft-roce/README.md)）；仓库同时保留 `small`（Qwen3-0.6B）配置用于轻量联调与 UCX TCP 基准测试。

跨平台 P/D 得以互通的关键运行时配置如下：

| 配置项 | 设置说明 |
| --- | --- |
| Attention backend | 双端统一使用 `TRITON_ATTN` |
| KV connector | `NixlConnector`（协议版本 `15`，`kv_role=kv_both`），保留默认兼容性检查 |
| 数据传输 | `kv_buffer_device=cpu`，经由 UCX（Soft-RoCE `rxe_llm:1` 或 TCP `eth0`）拉取 KV，side channel 走 Pod IP `:18080` |
| NVIDIA 运行时 | `vllm/vllm-openai:v0.33.0`（CUDA 13.0） |
| AMD 运行时 | `vllm/vllm-openai-rocm:v0.33.0`，通过 `hostPath` 挂载 `/opt/rocm` 及 `/srv/llm-serving/amd-runtime` 下的 vLLM、NIXL 1.5.0 ROCm 与 UCX 1.23.2 ROCm100（见 [AMD Deployment 清单](../manifests/modelserver/base/amd-deployment.yaml)） |

## 双向验证结论

`AMD Prefill → NVIDIA Decode` 与 `NVIDIA Prefill → AMD Decode` 两个方向均已验证通过：
- 两端日志均通过默认 NIXL 握手检查（`NIXL compatibility check passed`）；
- Prefill / Decode 两阶段 HTTP 请求均返回 200；
- Decode 侧 `/metrics` 显示成功传输次数、传输字节数与外部 KV tokens 正常增长，失败传输、失败通知及过期 KV 计数增量均为 0。

> 注：在 Qwen3.5-9B-AWQ 的混合缓存 CPU staging 诊断中，若遇到 Mamba 状态页填充与 NIXL 注册区间不一致的问题，可参考 [诊断补丁](patches/vllm-v033-nixl-mamba-host-staging.patch)。历史配置演进记录归档于 [production-config-history.md](production-config-history.md)。

## 手动验证 P/D 链路

如需绕过 Router 直接核验双端 Pod 间的 NIXL KV 传输（按 `NVIDIA → AMD` 与 `AMD → NVIDIA` 各测一次），可从集群内能访问 Pod IP 的客户端直连端口 `8000`：

1. **确认状态**：检查两个模型 Deployment 均为 Ready，`/v1/models` 返回预期模型名，记录双方 Pod IP。
2. **采集基线指标**：在发请求前抓取 Decode Pod 的 `/metrics`，作为 NIXL 传输计数基线。
3. **两阶段请求**：先向 Prefill Pod 发送请求获取包含远端 engine、Pod IP 与 KV block ID 的 `kv_transfer_params`，再将该参数连同相同 prompt 发给 Decode Pod 触发 `pull` 模式拉取。
4. **核对结果**：确认两阶段均返回 HTTP 200，Decode 日志出现握手成功记录，且 `/metrics` 中的 NIXL 成功传输次数、字节数和外部 KV tokens 出现正增量、错误计数增量为 0。
