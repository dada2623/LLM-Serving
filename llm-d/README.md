# LLM-D 三节点 K3s 集群部署

本目录负责将 NVIDIA 与 AMD 两端 vLLM 服务接入同一个 Linux K3s 集群，并通过 LLM-D Router（Envoy + EPP）对外提供统一的 OpenAI 兼容入口。

## 集群拓扑与目录结构

| 角色 | 数量 | 运行内容 |
| --- | ---: | --- |
| K3s Server | 1 | Kubernetes 控制面与集群调度 |
| NVIDIA GPU Agent | 1 | NVIDIA device plugin 与 vLLM 服务（申请 `nvidia.com/gpu`） |
| AMD GPU Agent | 1 | AMD device plugin 与 vLLM 服务（申请 `amd.com/gpu-rx-7800-xt`） |
| Router | 1 | LLM-D Router（Envoy 网关与 Endpoint Picker） |

GPU 节点通过 `llm-d.ai/gpu-vendor=nvidia|amd` 标签区分。标准配置下每张 GPU 独占运行一个 vLLM Pod（均采用 `Recreate` 更新策略）；如需单卡运行多实例，需先在对应 device plugin 中开启共享或时间片切分。

核心子目录分工如下：
- `manifests/modelserver/base`：NVIDIA 与 AMD vLLM 服务的公共定义
- `manifests/modelserver/overlays/small`：`Qwen3-0.6B` 轻量双卡联调配置
- `manifests/modelserver/overlays/9b`：`QuantTrio/Qwen3.5-9B-AWQ` 双卡服务配置
- `manifests/device-plugin`：NVIDIA 与 AMD GPU device plugin 清单
- `manifests/gateway-api-inference-extension`：Router 依赖的 Gateway / InferencePool CRD
- `router`：各模型档位对应的 LLM-D Router Helm values
- `scripts`：节点初始化、镜像导入、部署、状态检查、冒烟测试与清理脚本
- `pd` / `epp-opt`：[跨厂商 P/D 验证](pd/README.md) 与 [EPP-Opt 四路径预测路由](epp-opt/README.md)

## 1. 节点与运行时准备

操作机需安装 `kubectl`、`helm`、`curl` 和 `python3`（若本机未装 `kubectl`，可设置环境变量 `LLMD_KUBECTL_SSH_HOST=<ssh-host>`，由脚本经远端 SSH 执行转发和验证）。

### 打节点标签

```bash
kubectl label node <nvidia-node> llm-d.ai/gpu-vendor=nvidia --overwrite
kubectl label node <amd-node> llm-d.ai/gpu-vendor=amd --overwrite
```

### 准备模型权重与 GPU 环境

vLLM 以离线模式启动，两台 GPU 节点默认从以下本地路径挂载权重：
- `/srv/llm-serving/models/Qwen3-0.6B`
- `/srv/llm-serving/models/Qwen3.5-9B-AWQ`

在对应 GPU 节点上以 root 运行初始化脚本，可自动拷贝模型、校验 `model.safetensors` 的 SHA256，并核查驱动与 K3s Agent 状态（NVIDIA 节点检查 `nvidia-smi` 与 containerd runtime，AMD 节点检查 `rocminfo`）：

```bash
sudo MODEL_SOURCE_DIR=/path/to/Qwen3-0.6B ./llm-d/scripts/prepare-nvidia-node.sh
sudo MODEL_SOURCE_DIR=/path/to/Qwen3-0.6B ./llm-d/scripts/prepare-amd-node.sh
```

AMD 节点还需准备 `/opt/rocm` 与 `/srv/llm-serving/amd-runtime`，提供兼容库、vLLM ROCm 虚拟环境、NIXL 及 UCX 运行时，具体子目录需与 [amd-deployment.yaml](manifests/modelserver/base/amd-deployment.yaml) 中的 `hostPath` 一致。

### 配置镜像源或离线导入镜像

如果集群通过私有镜像源拉取镜像，可从现有 Docker 登录配置生成 K3s registry 配置：

```bash
sudo K3S_REGISTRY_MIRROR=registry.example.com \
  DOCKER_CONFIG_FILE=/path/to/docker/config.json \
  ./llm-d/scripts/configure-k3s-registry-from-docker-config.sh agent
```

离线环境下，可指定各节点的 SSH 主机名、归档路径及期望 SHA256，一键校验并导入预构建镜像：

```bash
NVIDIA_SSH_HOST='<nvidia-ssh-target>' \
AMD_SSH_HOST='<amd-ssh-target>' \
NVIDIA_ZT_DEVICE='<archive-disk-device>' \
NVIDIA_ZT_MOUNT='<archive-mount-point>' \
NVIDIA_ARCHIVE='<path-relative-to-mount>' \
AMD_VLLM_ARCHIVE='<amd-vllm-archive>' \
AMD_ENVOY_ARCHIVE='<envoy-archive>' \
NVIDIA_VLLM_SHA256='<sha256>' \
AMD_VLLM_SHA256='<sha256>' \
AMD_ENVOY_SHA256='<sha256>' \
./llm-d/scripts/import-prebuilt-images.sh
```

## 2. 部署、验证与清理

检查集群连通性并安装命名空间与 CRD：

```bash
./llm-d/scripts/check-cluster.sh
./llm-d/scripts/setup.sh
```

按需部署目标模型档位（`small` 为 `Qwen3-0.6B` 轻量验证；`9b` 与 `9b-rxe` 为 `Qwen3.5-9B-AWQ`，其中 `9b-rxe` 启用 Soft-RoCE 跨机 KV 传输，详见 [Soft-RoCE 配置](pd/soft-roce/README.md)）：

```bash
./llm-d/scripts/deploy.sh small linux
./llm-d/scripts/deploy.sh 9b linux
./llm-d/scripts/deploy.sh 9b-rxe linux
```

查看 Pod、InferencePool 与 Service 状态，运行冒烟测试，或在实验结束后回收资源：

```bash
./llm-d/scripts/status.sh
./llm-d/scripts/smoke.sh
./llm-d/scripts/stop.sh
```

## 3. 跨卡 P/D 与 EPP-Opt 路由

各 Linux 模型档位均为双端 vLLM 统一启用 `TRITON_ATTN` 与 `NixlConnector`：两张卡都能同时担任 Prefill 或 Decode，经 CPU 缓冲区与 UCX（TCP 或 Soft-RoCE）传输 KV Cache，并保留默认 NIXL 兼容性握手校验。

- 默认部署的 `llm-serving-epp` 在 NVIDIA 与 AMD 之间按整请求做负载均衡。
- 跨厂商双向 P/D 连通性配置与手动验收步骤见 [双向 P/D 验证](pd/README.md)。
- 在整请求与跨卡 P/D 之间按预测端到端耗时逐请求择优的扩展方案见 [EPP-Opt 文档](epp-opt/README.md)。
