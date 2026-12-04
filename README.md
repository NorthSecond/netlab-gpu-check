# GPU Cluster Monitor

极简设计：Server 端 Docker Compose（Prometheus + Grafana），Client 端 systemd + Python venv。

```
client/    exporter.py + install.sh + install-node-exporter.sh +
           requirements.txt + gpu-exporter.service
server/    docker-compose.yml + prometheus.yml + targets.d/ + grafana/provisioning/
           proxy/grafana.conf       Grafana 对外入口（nginx，拦截泄漏端点）
           feishu-relay/relay.py    Grafana 告警 -> 飞书自定义机器人的格式转换
scripts/   embed-client.sh（生成 remote-*.sh 粘贴安装器）/ check-embedded.sh（校验未过期）
tests/     全部回归测试，`make test` 一条命令跑完（见 tests/README.md）
docs/      legacy/（已废弃配置存档）、optional-alerts.md（未启用的备选告警）、
           monitoring-plan.md（监控增强实施计划：node_exporter / 进程归因 / Xid / 看板）
```

告警链路：

```
Prometheus ──查询──> Grafana(告警规则) ──webhook──> feishu-relay ──> 飞书群自定义机器人
                                   └──> 浏览器访问统一经 grafana-proxy(:3000)
```

## 0. 首次配置（脱敏后必做）

### 0.1 先确认 `grafana-acl` 用的凭据（**不然后面的目录权限不会生效**）

`server/docker-compose.yml` 里的一次性作业 `grafana-acl` 要登录 Grafana 才能把
`Admin` 目录设成"匿名不可见"。它按这个顺序取凭据：

1. `GRAFANA_ACL_TOKEN`（推荐）：服务账号 token，不受下面那个"密码只在首次初始化
   生效"的坑影响。Grafana → **Administration → Users and access → Service accounts**
   → Add（role 选 **Admin**）→ Add token → 把 `glsa_...` 填进 `server/.env`。
2. 回退到 `GF_SECURITY_ADMIN_USER` / `GF_SECURITY_ADMIN_PASSWORD`。

> ⚠️ **之后再改 `.env` 里的密码不会生效**：`GF_SECURITY_ADMIN_PASSWORD` 只在 Grafana
> 数据库第一次初始化时写入。如果密码后来改过（UI 或 CLI），而 `.env` 里还是旧值，
> `grafana-acl` 会以旧密码登录失败并停成 `Exited (1)`。
> 处理方式二选一：
>
> ```bash
> # a) 把 .env 改成当前密码；或直接重置回 .env 里的值
> cd server && docker compose exec grafana grafana cli admin reset-admin-password '<当前密码>'
> # b) 用服务账号 token（推荐，之后改密码也不受影响）
> $EDITOR server/.env    # GRAFANA_ACL_TOKEN=glsa_...
> ```
>
> 每次 `docker compose up -d` 后确认一眼：
>
> ```bash
> cd server
> docker compose ps grafana-acl          # 应为 Exited (0)
> docker compose logs --tail 5 grafana-acl   # "permissions applied" 或 "already matches"
> ```
>
> 如果显示 `Exited (1)`，日志里会明确写是"密码不对"还是"token 无效"。

### 0.2 复制模板文件

仓库中真实的运行时配置（包含内网 IP、Grafana 凭据、Webhook）已通过 `.gitignore`
排除，只提交了 `*.example` 模板。首次部署时需要复制并按需修改：

```bash
# 服务端：抓取目标 + Grafana 凭据
mkdir -p server/targets.d
cp server/targets.json.example      server/targets.d/gpu-nodes.json
cp server/node-targets.json.example server/targets.d/node-nodes.json
cp server/.env.example              server/.env

# 用编辑器打开后填写真实值
$EDITOR server/targets.d/gpu-nodes.json    # GPU exporter(:9745) 目标
$EDITOR server/targets.d/node-nodes.json   # node_exporter(:9100) 目标
$EDITOR server/.env                        # 填 Grafana 管理员密码（必填，留空 compose 会拒绝启动）、Webhook 等
```

两个目标文件必须**分开**：`prometheus.yml` 里 `gpu-nodes` job 只读
`gpu-nodes.json`、`node-nodes` job 只读 `node-nodes.json`。以前共用一个
`*.json` glob，结果同一个目标被两个 job 各抓一次。两边请给同一台机器写**相同
的 `node` 标签**，否则 GPU 指标和节点指标关联不上。

| 文件 | 作用 | 是否提交 |
| --- | --- | --- |
| `server/targets.d/gpu-nodes.json` | `gpu-nodes` job 的 file_sd 目标（:9745） | ❌ 已 ignore |
| `server/targets.d/node-nodes.json` | `node-nodes` job 的 file_sd 目标（:9100） | ❌ 已 ignore |
| `server/targets.json.example` | GPU 目标模板（只有 :9745） | ✅ |
| `server/node-targets.json.example` | node_exporter 目标模板（只有 :9100） | ✅ |
| `server/.env` | Grafana 用户名/密码、`GRAFANA_ACL_TOKEN`、Webhook、端口覆盖 | ❌ 已 ignore |
| `server/.env.example` | 环境变量模板 | ✅ |
| `server/docker-compose.yml` | Compose 服务定义（读取 `.env`，镜像版本已固定） | ✅ |
| `server/prometheus.yml` | Prometheus 主配置（无敏感信息） | ✅ |
| `server/grafana/folder-acl.json` | Admin 目录的期望权限（匿名不可见） | ✅ |
| `server/grafana/folder-acl.py` | 把上面的权限对齐到 Grafana DB 的幂等作业 | ✅ |

## 1. 配置告警推送（飞书 / 企业微信）

> ⚠️ **2026-06-30 起飞书旧接口已下线**：`https://www.feishu.cn/flow/api/trigger-webhook/...`
> （飞书机器人助手 / BotBuilder 触发器）现在一律返回 **HTTP 403 `服务已下线`**。
> 如果告警突然推不出去、Grafana 日志出现
> `Notify for alerts failed ... webhook response status 403 Forbidden`，就是这个原因，
> 与本项目的配置无关。

现在的链路是 **Grafana → feishu-relay → 飞书群自定义机器人**：

1. 在目标群里添加自定义机器人：**群设置 → 群机器人 → 添加机器人 → 自定义机器人**，
   复制 Webhook 地址（形如 `https://open.feishu.cn/open-apis/bot/v2/hook/xxxxxx`）
2. 填进 `server/.env`：

```bash
FEISHU_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/xxxxxx

# 多个群（逗号分隔，会分别投递）
# FEISHU_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/aaa,https://open.feishu.cn/open-apis/bot/v2/hook/bbb

# 机器人安全设置选「签名校验」时填密钥（与上面的 URL 按顺序对应）
FEISHU_SIGN_SECRET=

# 机器人安全设置选「自定义关键词」时填关键词（与上面的 URL 按顺序对应）
FEISHU_KEYWORD=
```

3. 生效并自测：

```bash
cd server
docker compose up -d feishu-relay

# 健康检查：configured 为 true 表示机器人地址已读到
docker exec feishu-relay python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/healthz').read().decode())"

# 手工发一条测试消息进群（不用等真告警）
docker exec feishu-relay python -c "
import json, urllib.request
body = {'status': 'firing', 'title': '[测试] 连通性检查',
        'alerts': [{'status': 'firing', 'labels': {'alertname': 'RelayTest'},
                    'annotations': {'description': '这是手工测试消息，可忽略'}}]}
urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:8080/webhook',
    data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'}))
print('sent')"

# 没收到消息就看 relay 日志，里面会原样打印飞书的拒绝原因
docker logs --tail 20 feishu-relay
```

### 企业微信（WeCom）

企微群机器人也走同一个 relay。群机器人 Webhook 形如
`https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxxxxx`，填进 `server/.env`：

```bash
WECOM_WEBHOOK_URL=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxxxxx
# 多个群用逗号分隔；企微不需要加签密钥或关键词
```

然后 `cd server && docker compose up -d feishu-relay`。飞书和企微可以同时配置，relay 会分别投递；
企微文本按官方限制截断到 **2048 个 UTF-8 字节**（不是 2048 个字符），返回的 `errcode` 非 0
会被记为投递失败并写进 relay 日志。

为什么需要 relay：飞书自定义机器人只接受

```json
{"msg_type": "text", "content": {"text": "..."}}
```

而 Grafana 的 webhook 通道只发自己的 JSON（`{"receiver":..., "alerts":[...]}`），
且 Grafana **没有原生飞书 contact point 类型**。`feishu-relay` 负责这两者之间的转换，
并同时支持加签、关键词、多群分发。

## 2. 启动 Server（当前机器）

```bash
cd server
docker compose up -d
```

- Prometheus: <http://<server-ip>:9090>
- Grafana:    <http://<server-ip>:3000> （凭据来自 `server/.env`）

如果 9090 / 3000 端口冲突，可以在 `server/.env` 中设置 `PROMETHEUS_PORT` /
`GRAFANA_PORT` 覆盖。

镜像版本已固定（`prom/prometheus:v3.11.3`、`grafana/grafana:13.0.1`、`nginx:1.28-alpine`），
避免重启时被 `latest` 静默升级。升级时改 tag 后 `docker compose up -d`。

Prometheus 没有开 lifecycle API（它会在无认证的端口上提供 `/-/quit` 和 `/-/reload`）。
加节点只需改 `targets.d/`，不用重载；改了 `prometheus.yml` 本身用
`docker compose kill -s HUP prometheus` 重载。

### Admin / Public 的可见性：取决于 DB 里的目录权限

实测（Grafana 13.0.1 + 本仓库 provisioning，`GF_AUTH_ANONYMOUS_ORG_ROLE=Viewer`）：

| 场景 | 匿名 `/api/search` | 匿名打开 Admin 看板 | 匿名 `POST /api/ds/query` |
| --- | --- | --- | --- |
| **全新部署**（空 `grafana-data`，仓库默认） | 列出 Public + Admin | 200 | 200（能查到 `gpu_process_info` 等新指标） |
| 已给 **Admin** 目录设过 ACL（如仅 Admin 角色可看） | 只列出 Public | 403 | 200（数据面不受目录权限影响） |
| 上述 ACL + 部署本次改动（新增 `node-detail`、13 条规则） | 只列出 Public | 403，`node-detail` 也是 403 | 200 |
| **跑过 `grafana-acl` 作业之后**（= 现在 compose 的默认行为） | 只列出 Public | 403 | 200 |

要点：

- **目录权限不在仓库里**：`dashboard.yml` 只创建目录，folder 权限存在 `grafana-data`
  卷的 `grafana.db` 中，文件化 provisioning 不管理它。所以"Admin 需登录"是**实例上的
  既有配置**；全新部署不会自动带出来，换服务器或重建 volume 会静默回到"匿名可看"。
- **升级不会丢**：换成新版 provisioning（新增看板、13 条规则）后 ACL 仍在，新增的
  `node-detail` 落在 Admin 目录里自动继承该 ACL（匿名 403），Public 看板不受影响。
- **目录权限挡不住数据**：Public 看板要匿名可看，就必须放行 `POST /api/ds/query`
  （grafana-proxy 明确允许），所以匿名仍可直接查任意指标。Grafana OSS 没有
  datasource 级权限，要真正限制只能在数据面做（见下面的决策记录）。

#### 决策记录：匿名数据面暴露 = 接受（2026-11）

**决定：保持匿名可查 Prometheus，不做数据面隔离。** 也就是说，匿名访客除了 Public
看板，还可以通过 `POST /api/ds/query` 查到全部指标——包括新加的进程归因
（`gpu_process_info` 的 pid/container/command、`gpu_process_memory_bytes`、
`gpu_process_cpu_cores`、`gpu_process_rss_bytes`、容器聚合）和节点指标。

理由与边界：

- 这些数据的敏感性属于"内部运维信息"级别（进程名、LXC 容器名、PID、显存占用），
  不是凭据或业务数据；集群在内网，`3000` 端口本身应限制在管理网段。
- 备选方案都有明确代价：关匿名（A）会失去 Public 看板免登录；匿名独立 org + 只含
  白名单指标的第二个 Prometheus（B）意味着客户端多一份抓取与一份 TSDB。
- **这不代表"Public 看板不变"就等于"数据不外泄"**：看板是内容分类，数据面始终开放。
  任何人若据此认定"未登录看不到 GPU 进程"，结论是错的。

重新评估的触发条件 / 做法：对外网暴露 Grafana、出现外部访客、或数据合规要求变化时，
按 A（`GF_AUTH_ANONYMOUS_ENABLED=false`）或 B（匿名 org + 白名单 Prometheus）处理；
`tests/grafana/folder_acl_test.py` 里有一条断言记录"匿名仍可查询"，改动数据面时它会
失败，提醒同步更新本节决策。

### 目录权限已固化（`server/grafana/folder-acl.json`）

因为上面那条风险（重建 volume 就回到"匿名可看"），权限现在**声明在仓库里**，由 compose
里的一次性作业 `grafana-acl` 在每次 `docker compose up -d` 时对齐：

| 文件 | 作用 |
| --- | --- |
| `server/grafana/folder-acl.json` | 期望的目录权限（默认：`Admin` 目录仅 Grafana 管理员可见） |
| `server/grafana/folder-acl.py` | 幂等作业：读当前 ACL → 不一致才 `POST` → 读回校验 |
| `server/docker-compose.yml` 的 `grafana-acl` 服务 | 一次性容器，失败只影响它自己 |

行为：

- **改权限请改 JSON**，不要只在 UI 里改——下一次 `docker compose up -d` 会把手工改动覆盖回去
  （我验证过 `up -d` 会重新运行这个停在 exited 状态的一次性容器）；
- 已一致时只打印 `already matches`，不写库；
- 想加同事：在 `items` 里加 `{"userLogin": "alice", "permission": "View"}` 或
  `{"team": "gpu-ops", "permission": "View"}`。**注意匿名访客的 org 角色就是 Viewer**，
  所以按 `role: Viewer` 授权无法区分"匿名"和"已登录 Viewer"，要"登录即可看"必须授权具体 user/team；
- 凭据优先用 `GRAFANA_ACL_TOKEN`（服务账号 token），否则回退到 `.env` 里的管理员口令；
  详见 0.1。作业用 `/api/user` 校验身份，不会把"匿名回退"当成成功。
- 失败排查：`docker compose ps` 会显示 `grafana-acl Exited (1)`，
  `docker compose logs grafana-acl` 里有具体原因（密码不对 / token 无效 / ACL 被 Grafana 拒绝）。

### 访问面与匿名访问

`GF_AUTH_ANONYMOUS_ENABLED=true`，这样 "GPU Cluster (Public)" 看板不用登录也能看。
代价是：Grafana 的 Viewer 角色（包括匿名访客）**被设计成可以读 contact points**，
而 contact point 里原来就放着飞书 webhook 地址明文。现在做了两层防护：

1. **数据层**：contact point 里不再有飞书地址，只指向内部 relay
   （`http://feishu-relay:8080/webhook`），真正的 token 只在 `server/.env` 里
2. **接入层**：`grafana-proxy`（nginx）把
   `/api/v1/provisioning/*`、`/api/v1/notifications/*`、
   `/apis/notifications.alerting.grafana.app/*` 收敛为"必须已登录"，
   匿名访问返回 401；其余路径（看板、`/api/ds/query`、`/apis/dashboard.grafana.app`）
   照常放行

因此 3000 端口现在是 nginx，Grafana 本身**不再监听 0.0.0.0**，只在
`127.0.0.1:3001` 留了一个应急直连口（`ssh -L 3001:127.0.0.1:3001 <server>` 后用
<http://127.0.0.1:3001> 直达，绕过代理，用于排查代理问题）。

如果哪天需要把 Grafana 完全关到登录之后，把 `.env` 里的
`GF_AUTH_ANONYMOUS_ENABLED` 设为 `false` 即可（Public 看板届时需要登录）。

## 3. 部署 Client（GPU 节点）

方式 A：复制目录

```bash
scp -r client/ user@gpu01:/tmp/
ssh user@gpu01
sudo bash /tmp/client/install.sh            # 默认监听 :9745
sudo bash /tmp/client/install.sh --port 9800
```

方式 B：单文件（由 `scripts/embed-client.sh` 从 `client/` 生成，内容与目录一致）

```bash
scp remote-install.sh user@gpu01:/tmp/
ssh user@gpu01 'sudo bash /tmp/remote-install.sh'
```

不上传也行：把 `remote-install.sh` 的**全部内容直接粘贴到节点的 SSH 会话里**。文件整体包在
一个 `bash <<'...'` 里，粘贴完就在子 shell 中执行，当前 shell 的状态不受影响；行宽不超过
76 列，不会被终端截断。粘贴后按提示输入 sudo 密码即可。

`install.sh` 会做前置检查（python3 / venv / nvidia-smi）、装 `requirements.txt`
里锁定的依赖（钉在同时支持 Ubuntu 20.04 的 Python 3.8 的版本上）、安装 systemd 服务，并在结束时**校验 `/metrics` 真的上报了
`gpu_info`**，失败就打印 `journalctl` 尾部并以非 0 退出。

> 修改 `client/` 下任何文件后，记得运行 `./scripts/embed-client.sh` 重新生成
> `remote-install.sh` / `remote-node-install.sh` / `remote-all-install.sh`；
> `./scripts/check-embedded.sh` 会检查它们是否已分叉。

验证：

```bash
curl http://localhost:9745/metrics | grep gpu_info
systemctl status gpu-exporter
journalctl -u gpu-exporter -f
```

### node_exporter（节点 CPU/内存/磁盘/网络）

同一台节点上再装一个发行版包提供的 node_exporter，用来判断“是不是机器本身成了
瓶颈”。用 Ubuntu/Debian 的 `prometheus-node-exporter` 包（受 apt 管理、有
systemd unit），参数由脚本生成：

```bash
scp client/install-node-exporter.sh user@gpu01:/tmp/
ssh user@gpu01 'sudo bash /tmp/install-node-exporter.sh'            # 默认 :9100
ssh user@gpu01 'sudo bash /tmp/install-node-exporter.sh --listen-address :9200'
```

不上传文件时，把 `remote-node-install.sh` 的**全部内容直接粘贴到节点的 SSH 会话里**即可：
它由 `scripts/embed-client.sh` 生成，内部是短行 base64 + heredoc，粘贴后在子 shell 中执行，
默认监听 :9100。

如果要一次完成“升级 GPU exporter + 安装 node_exporter”，改用 `remote-all-install.sh`：
同样整文件粘贴，先执行 GPU 升级、再执行 node_exporter 安装，任一步失败就停止。它使用默认
端口 :9745 / :9100；需要自定义端口时仍使用两个单独的安装器。

脚本做的事情：

- `apt-get install prometheus-node-exporter`，包不存在时按需启用 `universe`；
- 先读二进制自己的 `--help`，不按版本号硬编码任何参数名：
  - 有 `--collector.disable-defaults`（22.04 的 1.3.1、24.04 的 1.7.0）就用白名单；
    20.04 的 0.18.1 没有这个开关，改成对该版本 `--help` 里列出的每个 collector
    逐个 `--no-collector.*`；
  - diskstats 过滤参数名按版本探测：24.04 是 `device-exclude`，20.04/22.04 仍是
    `ignored-devices`；filesystem 是 `mount-points-exclude`（20.04 为
    `ignored-mount-points`）；
  - 生成的参数先跑一次 `<bin> <ARGS> --help` 预检，参数不被接受就直接失败，
    不会写进 unit 里变成重启循环；
- 白名单只有 `cpu meminfo loadavg filesystem diskstats netdev`（`stat` 没有任何看板或规则使用）；
- `diskstats` 只保留整块物理盘（排除 loop/ram/zram/fd/sr、分区、md/dm 重复设备），
  `filesystem` 排除 `dev/proc/sys/run/snap` 和容器运行时挂载（docker、lxc rootfs、lxcfs）；
- 参数写进 `/etc/default/prometheus-node-exporter` 的 `ARGS`（带 managed 块），
  原来的 `ARGS` 会先备份到 `...pre-monitoring.bak`，可重复执行；
- 装完校验**运行中进程的参数**、本机 `/metrics` 真有白名单指标、且
  `node_uname_info` 这类关闭的 collector 确实没有输出，最后再校验宿主 LAN IP 的
  9100 端口可达。

脚本**不改防火墙**。请用现有防火墙/安全组把 9745、9100、9090 限制到 Prometheus
来源或管理网段，验收也从允许的网段执行。

> 重跑安装脚本会重启 node_exporter（约 1 秒采集空档），不影响 GPU exporter。

## 4. 添加新机器到监控

在 `server/targets.d/` 里改 `gpu-nodes.json` 和 `node-nodes.json`，保存后
Prometheus 会在 1 分钟内热加载。两个文件的 `node` 标签要一致：

```json
[
  {
    "targets": ["gpu01.lab:9745"],
    "labels": {"node": "gpu01"}
  },
  {
    "targets": ["10.0.0.10:9745"],
    "labels": {"node": "gpu03"}
  }
]
```

```json
[
  {
    "targets": ["gpu01.lab:9100"],
    "labels": {"node": "gpu01"}
  },
  {
    "targets": ["10.0.0.10:9100"],
    "labels": {"node": "gpu03"}
  }
]
```

不要图省事把两个文件合并成一个 glob：`gpu-nodes` job 抓 :9745、`node-nodes` job
抓 :9100，交叉抓取会得到一堆 `up=0` 和重复 series。

之所以挂载**目录**而不是单个文件：`vim`、`sed -i`、`ansible copy` 这类编辑都会
替换文件 inode，单文件 bind mount 下容器会一直读到旧内容（静默失效）。目录挂载
没有这个问题，加节点不需要重启容器。

> 不要把真实节点写进 `*.example`——那是给新克隆者看的模板。

## 5. 查看看板与告警

浏览器打开 `http://<server-ip>:3000`：

- 看板 "GPU Cluster Overview"（Admin 目录）与 "GPU Cluster (Public)"（Public 目录）自动加载
- "Node Detail" 的 `Node` 变量从 `gpu_info` 取值，因此 node_exporter 尚未部署时也能选择节点；
  按卡曲线只显示 `gpu_up == 1` 的卡，图例带节点名，All 视图不会把不同节点的 GPU0 混在一起。
  节点指标 60 秒才抓一次，CPU/磁盘/网络的 `rate()` 固定使用 2 分钟窗口，避免窗口内不足两个样本。
- 告警规则在 **Alerting → Alert rules**
- 通知渠道在 **Alerting → Contact points**

## 6. 通知格式说明

**Grafana → feishu-relay**（Grafana 的 webhook 载荷，与 Prometheus/Alertmanager 不同）：

```json
{
  "receiver": "gpu-webhook",
  "status": "firing",
  "alerts": [
    {
      "status": "firing",
      "labels": {
        "alertname": "GPU Node Down",
        "instance": "gpu01.lab:9745",
        "severity": "critical"
      },
      "annotations": {
        "summary": "GPU 节点离线: gpu01.lab:9745",
        "description": "节点 gpu01.lab:9745 已超过 1 分钟无法连接，GPU 监控中断。"
      },
      "startsAt": "2024-01-01T00:00:00Z",
      "endsAt": "0001-01-01T00:00:00Z",
      "valueString": "[ var='B' labels={instance=gpu01.lab:9745} value=0 ]",
      "generatorURL": "http://grafana:3000/alerting/grafana/gpu-node-down/view",
      "fingerprint": "..."
    }
  ],
  "groupLabels": {},
  "commonLabels": {},
  "commonAnnotations": {},
  "externalURL": "http://grafana:3000",
  "version": "1",
  "orgId": 1,
  "title": "[FIRING:1] GPU Node Down",
  "state": "alerting",
  "message": "..."
}
```

**feishu-relay → 飞书 / 企微**：relay 把上面的载荷渲染成对应机器人的信封：

```json
{
  "msg_type": "text",
  "content": {
    "text": "【告警】GPU 空转占卡（GPU Idle Holding Lock，1 项）\nS53：GPU0(luowang)\n详情：http://<server-ip>:3000/alerting/grafana/gpu-idle-holding-lock/view"
  },
  "timestamp": "...",
  "sign": "..."
}
```

- 标题包含问题摘要和规则名；只保留节点和卡号，不展开 description/时间戳；同一节点的多张卡合并为一行
- `GPU Idle Holding Lock` 发送前会查一次 `gpu_process_info`，把当前占卡容器标成 `GPU0(luowang)`；查询失败只丢失这个补充信息，不阻断告警
- 每条消息末尾带 `generatorURL` 详情链接（由 `GF_SERVER_ROOT_URL` 决定对外地址）；触发和恢复都会发送，但拆成独立的 `【告警】` / `【恢复】` 消息
- 超长消息截断到 3000 字符（飞书对文本长度有限制）
- `timestamp`/`sign` 仅在配置了 `FEISHU_SIGN_SECRET` 时出现；企微不使用这两个字段
- 企微信封为 `{"msgtype":"text","text":{"content":"..."}}`，并按 2048 个 UTF-8 字节截断
- 需要改文案/排版，直接改 `server/feishu-relay/relay.py` 里的 `render_messages()`

## 7. 告警规则

预置规则位于 `server/grafana/provisioning/alerting/rules.yml`：

| 告警名称 | 触发条件 | for | 严重程度 |
| --- | --- | --- | --- |
| GPU Node Down | `up{job="gpu-nodes"} < 1`（或指标整体缺失） | 1m | critical |
| GPU Info Missing | 节点不再上报 `gpu_info` | 2m | warning |
| GPU Idle Holding Lock | 10 分钟平均利用率 `<5%`、平均显存 `>4GB`，且 `gpu_up == 1` | 30m | warning |
| GPU Not Reporting | `gpu_up == 0`（某张卡从 NVML 消失） | 3m | critical |
| GPU Count Mismatch | `gpu_count < max_over_time(gpu_count[6h])`（比最近 6 小时见过的最大卡数少） | 3m | critical |
| GPU Exporter Stale | `time() - last_success > 120s`（采集停滞） | 5m | warning |
| GPU Thermal Throttling | `increase(gpu_violation_seconds_total{reason="thermal"}[10m]) > 60` | 5m | warning |
| Node Exporter Down | `up{job="node-nodes"} < 1` | 3m | warning |
| Node Memory Low | `node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes < 0.05` | 10m | warning |
| Node Root Filesystem Low | 根分区 `avail / size < 0.1` | 10m | warning |
| GPU Xid Event | `time() - gpu_xid_last_event_timestamp_seconds < 300` | 0m | critical |
| GPU Xid Reader Down | `gpu_xid_reader_up == 0` | 5m | warning |
| GPU Xid Reader Overflow | `increase(gpu_xid_reader_overflow_total[10m]) > 0` | 0m | warning |

`noDataState` 的取舍：

- `GPU Node Down`、`GPU Info Missing`、`Node Exporter Down` 用 **`Alerting`**——
  指标整体消失正是要告警的情况，**不要改成 `NoData`**。
- 其余规则用 `OK`，由上面三条兜底，避免同一个故障发两条通知。

几个刻意的取舍：

- 「占卡空转」必须带 `gpu_up == 1`：1.7 之前的 exporter 掉卡后会保留冻结的最后一次
  数值，不带这个条件就会把掉卡误报成空转（1.7 起 exporter 会移除掉卡的动态 series，
  这个条件仍然保留，规则不依赖 exporter 的清理行为）。利用率用 `< bool 5`，让后面的
  `>0` 阈值收到 1；显存用**过滤形式** `> 4e9`，不能写成 `> bool 4e9`——后者对低显存的
  卡也返回一条 0 值 series，而 `and` 只看标签是否存在，会把只占 0.5 GiB 的卡误报成空转。
  `gpu_up` 也必须用过滤形式 `== 1`，不能用 `== bool 1`（`tests/monitoring` 里有低显存和
  掉卡两组反向用例）。
- 「Xid 事件」用**事件时间戳**而不是 `increase(gpu_xid_events_total[5m])`：counter 的
  series 由第一次事件创建、初值就是 1，窗口内没有 0 样本时 `increase()` 恒为 0，
  第一条 Xid 永远不会告警。时间戳口径还能在 5 分钟后自动恢复。
- 卡数告警用 `gpu_count` 而不是数 `gpu_up`：exporter 重启后不记得曾经有一张卡不见了。
  卡数**不能写死**——节点之间并不相同（S54 是 A6000×2 + 5090×6，其它节点也可能不是 8 卡），
  写死 8 会在少卡节点上永久误报，所以改成「低于最近 6 小时见过的最大值」：异构节点不误报，
  掉卡/重启后少卡照样抓到。代价是卡被计划内拔掉后最多响 6 小时，确认后忽略即可。
- 热降频只看 `reason="thermal"`。`power`/`board_limit` 属于正常功耗管理，不告警；
  `gpu_power_draw_watts` 与 `gpu_power_limit_watts` 只在看板上展示对比。
- 不新增 `vector(1)` 之类的心跳告警，也不加「CPU load 过高」告警；CPU/负载在看板上
  分开展示。如需覆盖 Prometheus/Grafana 整体失效，要另做外部探测。

`docs/optional-alerts.md` 里保留的是**未启用**的备选规则（温度过高、监控自身心跳），
按需合并进 `rules.yml`。

## 8. Client 维护

```bash
# 升级：重跑 install.sh 即可（幂等：不会重建 venv，同路径同 unit 原地覆盖）
# 旧版安装器装的废弃 pynvml 包会被自动卸掉，再装钉死版本的 nvidia-ml-py
sudo bash install.sh
# 末尾会打印 exporter 版本，以及 /dev/kmsg 是否可读（gpu_xid_reader_up）
cat /opt/gpu-exporter/requirements.lock   # 实际安装的版本

# 查看状态 / 日志
systemctl status gpu-exporter
journalctl -u gpu-exporter -f

# 卸载
sudo systemctl stop gpu-exporter
sudo systemctl disable gpu-exporter
sudo rm -rf /opt/gpu-exporter /etc/systemd/system/gpu-exporter.service
sudo systemctl daemon-reload
```

### exporter 上报的指标

| 指标 | 说明 |
| --- | --- |
| `gpu_info{gpu_index,uuid,name,memory_total}` | GPU 静态信息 |
| `gpu_up{gpu_index}` | 该卡本轮是否被 NVML 看到（1/0），用于判断掉卡；掉卡后该卡的其余 series 会被移除，只留 `gpu_up=0` 和 `gpu_info` |
| `gpu_utilization_percent` / `gpu_memory_utilization_percent` | 利用率 |
| `gpu_memory_{used,free,total}_bytes` | 显存 |
| `gpu_temperature_celsius` / `gpu_power_draw_watts` / `gpu_power_limit_watts` / `gpu_fan_speed_percent` | 温度/功耗/功耗上限/风扇（不支持的卡上该 series 不出现） |
| `gpu_clock_{sm,memory}_mhz` | 频率 |
| `gpu_performance_state{gpu_index}` | NVML performance state（P-state，0 最高） |
| `gpu_violation_seconds_total{gpu_index,reason}` | 累计降频时间，`reason` 为 `thermal`/`power`/`sync_boost`/`board_limit` |
| `gpu_process_info{gpu_index,pid,container,command}` / `gpu_process_memory_bytes{...}` | 进程（LXC 名从 cgroup 解析）；compute 与 graphics 进程都统计 |
| `gpu_process_cpu_cores{pid,container}` / `gpu_process_rss_bytes{pid,container}` | 进程整体 CPU 核数/RSS。**不带 `gpu_index`**，多卡进程只算一次 |
| `gpu_container_{memory_bytes,cpu_cores,processes,gpus}{container}` | 按容器聚合：显存、CPU 核、唯一 PID 数、唯一 GPU 数 |
| `gpu_count` | NVML 当前报告的总卡数 |
| `gpu_exporter_build_info{version}` | 恒为 1；用来确认节点上的 exporter 版本 |
| `gpu_exporter_last_success_timestamp_seconds` | 最近一次采集成功时间戳 |
| `gpu_exporter_collect_duration_seconds` | 最近一次采集耗时（成功或失败都更新） |
| `gpu_exporter_collect_errors_total` | 采集失败次数 |
| `gpu_xid_events_total{gpu_index,pci_bus_id,xid,kind}` | 启动后读到的 Xid/SXid 事件（`kind`=`xid`/`sxid`）；重启后从 0 开始；用于计数/rate |
| `gpu_xid_last_event_timestamp_seconds{gpu_index,pci_bus_id,xid,kind}` | 该标签组合最近一次事件的时间戳，Xid 告警依据 |
| `gpu_xid_reader_up` | `/dev/kmsg` 读取器健康度（1/0），无事件时也存在 |
| `gpu_xid_reader_overflow_total` / `gpu_xid_reader_errors_total` | 溢出/读取失败累计次数（启动即为 0，`increase()` 可用） |

进程的 CPU/RSS 与容器聚合只覆盖 **NVML 报告为 GPU 使用者的进程**，不是容器内全部
资源消耗；数据加载、预处理等不碰 GPU 的进程不会被统计（那需要 cgroup 级采集，本
项目不做）。进程身份用 `(pid, starttime)`，PID 重用会重置 CPU 基线，首次看到的进程
只建立基线、下一周期才发布差值；进程退出或换容器时旧 series 立即删除。

`gpu_process_cpu_cores` 是「上一个采集周期内的平均核数」，5 秒粒度，用于判断谁在
占 CPU，不是精确的 CPU 时间计量；累计口径请看 exporter 自身的 `process_cpu_seconds_total`。

Xid 只读 `/dev/kmsg` 且不回放启动前的历史，所以 exporter 重启、ring buffer 溢出
或服务停机期间的事件可能丢失——`gpu_xid_reader_up` 用来暴露读不到的情况，不承诺
「不丢事件」。

Xid 的读取前提与边界：

- `/dev/kmsg` 的权限由发行版决定（Ubuntu 24.04 + 驱动 580 实测是 `0644 root:root`，
  直接可读；个别环境是 `0600`，那时只有 root 才读得到——exporter 的 unit 目前没有降权）。
  读不到时 `gpu_xid_reader_up=0`，`GPU Xid Reader Down` 会告警，而不是静默不报。
- 内核日志里的 BDF（如 `0000:3b:00.0`）会按 NVML 的 PCI bus id 映射成 `gpu_index`；
  映射不到的位置保留 `pci_bus_id`，`gpu_index="unknown"`，不会丢弃事件。
- 相同文本的新记录算新事件（按读取位置增量处理，不按内容去重）。
- exporter 重启后 `gpu_xid_events_total` 从 0 重新开始，PromQL 会当成普通 counter reset。
- 溢出（ring buffer 被覆盖）单独记 `gpu_xid_reader_overflow_total`：`gpu_xid_reader_up`
  会在下一次成功读取后立刻恢复，靠它做 5 分钟 `for` 的告警很可能漏掉溢出本身。

采集周期 5s（Prometheus 抓取 20s），比抓取更频繁可避免每次抓到同一份旧快照。
exporter 在 NVML 初始化失败时会**非 0 退出**，由 systemd 重试，而不是假装健康地
返回空指标。采集循环跑在主线程：某个 NVML 调用卡住时 HTTP 仍会返回上一帧快照，
所以 unit 用 `Type=notify` + `WatchdogSec=90`——只要周期还在完成就持续 ping，周期
停了 systemd 就杀掉重启（"GPU Exporter Stale" 告警负责告诉你，看门狗负责自愈）。

## 9. 已废弃的配置

`docs/legacy/` 下是迁移到 Grafana Unified Alerting 之前的东西，**不会被任何组件加载**：

- `docs/legacy/prometheus-gpu-alerts.yml`：旧的 Prometheus 告警规则
  （`prometheus.yml` 已没有 `rule_files`，改了也没用）
- `docs/legacy/alertmanager.yml`：compose 里没有 alertmanager 服务

留着只为考古；要恢复旧方案请自行把服务加回 compose。

## 10. 故障排查

### 收不到飞书通知

```bash
# 1) 告警有没有触发？（Grafana 视角）
docker logs grafana --since 30m 2>&1 | grep -E "Sending alerts|Notify for alerts failed"

# 2) 投递失败的原因（relay 视角，会原样带上飞书的返回）
docker logs --tail 50 feishu-relay
```

按日志对症：

| 日志特征 | 原因 | 处理 |
| --- | --- | --- |
| `webhook response status 403 Forbidden` + 飞书返回 `服务已下线` | 还在用飞书 BotBuilder 触发器（2026-06-30 已下线） | 换成群自定义机器人，按第 1 节迁移 |
| relay 返回 `500 ... no webhook URL is configured` | `.env` 没填机器人地址 | 填 `FEISHU_WEBHOOK_URL` 或 `WECOM_WEBHOOK_URL` 后 `docker compose up -d feishu-relay` |
| relay 返回 `502 ... feishu code=19021 sign match fail` | 机器人开了「签名校验」但密钥不对/没配 | 填 `FEISHU_SIGN_SECRET`（与 URL 顺序对应） |
| relay 返回 `502 ... feishu code=19024` 之类 | 消息里缺少「自定义关键词」 | 填 `FEISHU_KEYWORD` |
| relay 返回 `502 ... connection refused/timeout` | relay 出不了网 | 检查服务器到 `open.feishu.cn:443` 的出网/DNS |
| `Sending alerts` 都没有 | 规则没触发或 Prometheus 没数据 | 查 `server/targets.d/`、`curl :9745/metrics` |

> 顺带一个容易踩的点：Grafana 的文件化 provisioning **不会删除**从 yaml 里移除的
> contact point。删掉一个 receiver 后它仍会继续被投递（若它指向失效地址，整条通知都会
> 判失败）。正确的删除方式是在 `contact-points.yml` 里加 `deleteContactPoints:`
> 指令并重启，生效后再把该指令注释掉（本仓库已经这么清掉过两个历史遗留 receiver）。

### Grafana 打不开 / 登录后告警页面异常

对外入口是 `grafana-proxy`，Grafana 本体只在 `127.0.0.1:3001`。排查时先直连应急通道：

```bash
ssh -L 3001:127.0.0.1:3001 <server>     # 本地浏览器打开 http://127.0.0.1:3001
docker logs grafana-proxy               # nginx 侧错误
```

如果确认是代理的问题，把 `docker-compose.yml` 里 grafana 的 `ports` 改回
`"${GRAFANA_PORT:-3000}:3000"` 并 `docker compose up -d grafana`，
再 `docker compose stop grafana-proxy` 即可回退。

## 11. 测试

改动本项目后（尤其是 exporter、relay、代理、provisioning）跑一次：

```bash
make test
```

```
static        29 passed   配置/脚本语法、promtool、目标文件拆分、embedded 同步、密钥扫描
relay         61 passed   Grafana -> 飞书/企微 relay 的渲染/加签/关键词/错误/多目标/畸形请求/占卡容器
exporter      80 passed   exporter 行为（mock NVML / 假 /proc / 假 kmsg / 看门狗，不需要 GPU）
proxy         17 passed   nginx 前门：匿名被拦、登录放行、公开看板不受影响
install       25 passed   client/install.sh 端到端（容器内假 GPU 节点）
node-exporter 79 passed   client/install-node-exporter.sh（0.18.1/1.3.1/1.7.0 三档参数）
monitoring   375 passed   PromQL 回归 + Prometheus/Grafana/relay 告警链路与看板查询
grafana-acl   30 passed   目录权限作业：匿名不可见 Admin、幂等、漂移纠正、失败路径
```

全部跑在 mock/容器里：不连真实飞书、不用真实 GPU，也不读取 `server/.env` 或真实
targets。`monitoring` 会起一份隔离的 Prometheus/Grafana/relay + 可控假 exporter，
验证规则真的触发、通知真的送达 mock 端点、恢复通知也送到。详见 `tests/README.md`。
