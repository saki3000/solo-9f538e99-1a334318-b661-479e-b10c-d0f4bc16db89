# Pod 配额划转值班台

跑批要多开 Pod 时，在两个命名空间之间划转 Pod 名额：值班台通过
Kubernetes API 修改两边预置的 ResourceQuota，先降转出端的 `pods` 上限，
等其生效后再提转入端，两边生效上限都达到目标才算完成。

## 规则

| 要求 | 实现 |
| --- | --- |
| 选方向、填名额、提交划转单 | 首页表单：方向（A→B / B→A）+ 正整数名额；提交后生成单号并立即执行第一步 |
| 只改两份预置 ResourceQuota 的 pods 上限 | `KubeClient.set_quota_pods()` 只发 `{"spec":{"hard":{"pods":N}}}` 合并补丁；两端由 `QUOTA_SIDE_A/B` 预置，值班台独占修改 |
| 名额填正整数，转出上限最低为 0 | 表单与 `TransferManager.create()` 双重校验：非正整数拒收；名额超过转出端当前设定上限时拒收（即转出目标最低 0） |
| 提交后显示单号和两边设定/生效上限 | 订单页实时读取两边 `spec.hard.pods`（设定）与 `status.hard.pods`（生效），并标出各自目标与是否达标 |
| 没有未完单且两边设定=生效才接新单 | `acceptance()` / `create()`：有未完单或任一边 `spec != status` 时拒单，首页同步禁用表单并说明原因 |
| 转出端生效上限降到目标后才提转入端 | 状态机 `LOWER_SOURCE → AWAIT_SOURCE → RAISE_DEST → AWAIT_DEST`：只有 `status.hard.pods` 降到目标才进入提转入端 |
| 两边生效上限都达到目标才显示完成 | `COMPLETE` 的唯一入口同时检查两边 `status.hard.pods` 达标；页面刷新（`observe`）也只读不改写 |
| 写入报错或丢应答可续办 | 出错记录在当前单上（步骤 + 原因），页面标出所处步骤并给出“按原单续办”；续办重新读取配额，已生效的写入跳过 |
| 重启可续办，重复提交只划转一次 | `QUOTA_STATE_FILE` 落盘单据（含目标值与步骤）；表单带隐藏 `request_id`，同一单重复提交返回原单；所有写入都是“设为目标值”的幂等写 |
| 演练端预置两份配额 | `simulator/` 预置 `batch-a/pods-quota`（20）与 `batch-b/pods-quota`（10），可分别“推进生效”（status 对齐 spec） |
| 演练丢应答 | 演练控制台可布设：下一次配额 PATCH 保存新值但返回 500 |
| 新建 Pod 按生效上限放行，降额不删 Pod | 演练端 Pod 创建按 `status.hard.pods` 准入；降额后用量可超上限，已有 Pod 保留，仅拒绝新建 |

## 启动（docker compose）

```bash
docker compose up --build
```

* 值班台：<http://localhost:8000>
* 演练控制台：<http://localhost:8080>

值班台在 compose 中通过 `QUOTA_KUBE_HOST=http://simulator:8080` 直连演练端，
无需 kubeconfig；单据经 `QUOTA_STATE_FILE=/data/orders.json` 落在命名卷里，
`docker compose restart console` 后仍可续办。

典型演练流程：

1. 值班台提交划转单（如 A→B 拨 5 个）——转出端设定上限立即下降。
2. 演练控制台对 `batch-a` 点“推进生效”——值班台点“推进”，转入端设定上限提高。
3. 演练控制台对 `batch-b` 点“推进生效”——值班台点“推进”，两边生效上限达标，单子完成。
4. 中途可在演练控制台布设“保存后丢应答”，观察值班台标出出错步骤，再按原单续办。

## 连接真实集群

```bash
# 集群内（ServiceAccount）
QUOTA_KUBE_MODE=in-cluster

# 运维机上的 kubeconfig
QUOTA_KUBE_MODE=kubeconfig QUOTA_KUBECONFIG=~/.kube/config QUOTA_KUBE_CONTEXT=prod

# 显式 API Server + Bearer Token
QUOTA_KUBE_MODE=host QUOTA_KUBE_HOST=https://10.0.0.1:6443 \
  QUOTA_KUBE_TOKEN_FILE=/var/run/secrets/token QUOTA_KUBE_CA_CERT=/etc/ca.crt
```

两边的 ResourceQuota 用环境变量指定（默认值即演练端预置）：

```bash
QUOTA_SIDE_A=batch-a/pods-quota QUOTA_SIDE_A_LABEL=A 端 \
QUOTA_SIDE_B=batch-b/pods-quota QUOTA_SIDE_B_LABEL=B 端
```

所需权限（Role，两个命名空间各一份）：

```yaml
rules:
  - apiGroups: [""]
    resources: ["resourcequotas"]
    resourceNames: ["pods-quota"]   # 与 QUOTA_SIDE_* 中的名字一致
    verbs: ["get", "patch"]
```

可选：`QUOTA_STATE_FILE=/data/orders.json` 将划转单（方向、目标值、所处
步骤、办理记录）落盘，进程重启后仍能按原单续办。集群仍是唯一事实来源：
续办时一定重新读取两份配额，已生效的写入不会重复执行。

## 本地开发

```bash
python3 -m pip install -r requirements.txt
python3 -m pip install -r tests/requirements-dev.txt   # pytest + httpx
python3 -m pytest
```

不装依赖直接跑演练端与值班台：

```bash
uvicorn simulator.main:app --port 8080
QUOTA_KUBE_HOST=http://127.0.0.1:8080 QUOTA_SIM_URL=http://127.0.0.1:8080 \
  uvicorn app.main:app --port 8000
```

## 单据步骤含义

| 步骤 | 含义 |
| --- | --- |
| 降低转出端设定上限 | 把转出端 `spec.hard.pods` 写为目标值（幂等） |
| 等待转出端生效上限下降 | 等转出端 `status.hard.pods` 降到目标；未到前不会动转入端 |
| 提高转入端设定上限 | 把转入端 `spec.hard.pods` 写为目标值（幂等） |
| 等待转入端生效上限上升 | 等转入端 `status.hard.pods` 升到目标 |
| 完成 | 两边生效上限都达到目标 |

任何一步写入报错或丢应答，单据停在该步骤并记录原因，页面给出“按原单
续办”；续办重新读取配额后继续，不会重复已生效的写入。

## 目录

```
app/
  main.py      FastAPI 路由（表单 POST + redirect，刷新不会重复写入）
  transfer.py  划转单状态机、接新单校验、续办逻辑
  kube.py      Kubernetes 客户端封装（读配额、合并补丁改 pods 上限）
  models.py    划转单与配额模型
  store.py     可选的单据落盘
  templates/   页面
simulator/
  main.py      本地 Kubernetes API 演练端 + 控制台
tests/         针对演练端的端到端测试
```

## 设计取舍

* **目标值落单，不写增量。** 单据保存的是两边的绝对目标上限，每次写入都
  是“设为目标值”。丢应答后续办先重读：已到目标就跳过，因此同一单重复
  提交、同一步重复执行都不会划第二次。
* **生效只认 status。** 转入端提额之前，必须看到转出端
  `status.hard.pods` 降到目标；完成也必须两边 `status.hard.pods` 达标。
  设定值（spec）永远不作为放行依据。
* **接新单前要求两边账平。** 有未完单、或任一边设定与生效不一致时拒单，
  保证目标值总是从一致的基线计算。
* **独占修改是前提。** 这两份配额的 pods 上限只由值班台写；RBAC 用
  `resourceNames` 把权限收敛到这两份配额，也是同一假设的体现。
