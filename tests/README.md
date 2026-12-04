# 测试

一条命令跑完全部回归：

```bash
make test          # 或 ./tests/run-all.sh
```

```
static        29 passed  配置/脚本语法、promtool、目标拆分、embedded 同步、密钥扫描
relay         61 passed  Grafana -> 飞书/企微 relay 的渲染/加签/关键词/错误/多目标/畸形请求/占卡容器
exporter      80 passed  exporter 行为（mock NVML / 假 /proc / 假 kmsg / 看门狗，无需 GPU）
proxy         17 passed  nginx 前门：匿名被拦、登录放行、公开看板不受影响
install       25 passed  client/install.sh 端到端（容器内假 GPU 节点）
node-exporter 79 passed  client/install-node-exporter.sh（0.18.1/1.3.1/1.7.0 三档）
monitoring   375 passed  PromQL 回归 + 告警链路 + 看板查询（Grafana 数据源）
grafana-acl   30 passed  目录权限作业：匿名不可见 Admin、幂等、漂移纠正、失败路径
```

单独跑某一套：

```bash
make test-relay
./tests/run-all.sh static proxy     # 任意组合
./tests/run-all.sh --list           # 列出套件
./tests/run-all.sh --no-docker      # 跳过需要 docker 的套件
```

## 环境要求

| 套件 | 需要 |
| --- | --- |
| static | `python3` + `pyyaml`；`promtool` 检查额外需要 `prom/prometheus:v3.11.3` 镜像 |
| relay | `python3`（纯标准库，无需网络，不连真飞书） |
| exporter | `python3`（自动建 `tests/.venv` 并按 `client/requirements.txt` 安装钉死版本，需要一次网络；可用 `PYTHON=` 指定现成解释器） |
| proxy | `docker` + `nginx:1.28-alpine` |
| install | `docker` + `alpine:3.22`（容器内 `apk add` 需要网络） |
| node-exporter | `docker` + `alpine:3.22`（容器内 `apk add` 需要网络） |
| monitoring | `docker`（`prom/prometheus:v3.11.3`、`grafana/grafana:13.0.1`、`python:3.11-slim`）+ `python3` + `pyyaml` |
| grafana-acl | `docker`（`grafana/grafana:13.0.1`、`prom/prometheus:v3.11.3`、`python:3.11-slim`）+ `python3` |

镜像已固定版本，可用 `NGINX_IMAGE` / `ALPINE_IMAGE` / `PYTHON_IMAGE` /
`PROMETHEUS_IMAGE` / `GRAFANA_IMAGE` 覆盖。`monitoring` 大约需要 4-6 分钟
（要等真实抓取周期和告警 `for` 生效）。
宿主已有的 python 可通过 `PYTHON=/path/to/python make test-exporter` 指定。

## 各套件覆盖什么

### `tests/static/checks.sh`

- `remote-install.sh` / `remote-node-install.sh` / `remote-all-install.sh` 是否与 `client/` 分叉（历史 bug：曾长期装废弃的 `pynvml`）
- provisioning / prometheus / compose 的 YAML+JSON 能否解析
- `client/exporter.py`、`server/feishu-relay/relay.py` 能否编译
- 所有 shell 脚本语法（`bash -n` / `sh -n`）
- `promtool check config`（有镜像时）
- **扫描已跟踪文件里是否出现 webhook token 或内网 IP**（仓库是公开的）
- `server/.env`、`server/targets.d/{gpu,node}-nodes.json` 是否确实被 gitignore，`*.example` 是否会被提交

### `tests/relay/relay_test.py`

把 relay 作为**子进程**跑起来，对着 mock 飞书端点验证真实 HTTP 行为：

- 消息渲染（firing / resolved 分开发送、按节点聚合卡号、不展开注解、不残留未渲染的模板变量）
- 多条告警只展开前 8 条、其余汇总；超长消息截断
- 加签：`timestamp`/`sign` 与飞书文档算法逐字节一致
- 自定义关键词：消息以关键词开头
- 错误处理：飞书 `code!=0` / HTTP 500 → relay 返回 502（让 Grafana 记为投递失败）；
  未配置地址 → 500，`/healthz` → 503
- 多目标：一成功一失败返回 502 但成功目标确实收到；两个都成功返回 200 且各收 1 条

### `tests/exporter/verify.sh`

用 `tests/exporter/mock/pynvml.py`（可通过 JSON 场景文件控制）替代真实 NVML：

- **旧指标名与标签必须全部保留**（看板依赖；这里用固定清单比对，不依赖 git 历史）
- 自检指标 `gpu_count` / `gpu_up` / `gpu_exporter_last_success_timestamp_seconds` /
  `gpu_exporter_collect_errors_total`
- 进程退出后 series 被移除；GPU 掉卡时 `gpu_up=0`、`gpu_info` 保留、其余 series 移除，
  卡回来后 violation counter 以累计值重新发布
- systemd 看门狗：采集周期正常时持续 ping，周期停滞后停止 ping
- 可选指标不支持时只移除该 series，不影响同卡其它指标，也不留陈旧值
- 不支持查询的日志只报一次（不刷 journal）
- SIGTERM 退出码 0；NVML 初始化失败退出码 1（旧版会"装健康"）

### `tests/proxy/proxy_test.sh`

在 `nginx:1.28-alpine` 里加载真实的 `server/proxy/grafana.conf`，上游换成 mock
（带 session cookie 返回 200，否则 401），因此**两条路径都能验证**：

- 匿名访问 `/api/v1/provisioning/*`、`/apis/notifications.alerting.grafana.app/*` → 401
- 登录后同样端点 → 200（不能误伤管理员）
- 公开看板依赖的路径（`/`、`/api/ds/query`、`/apis/dashboard.grafana.app`、
  `/apis/folder.grafana.app`、`/api/folders`、`/api/search`）→ 200
- 内部子请求 `/_grafana_is_authenticated` 外部不可达

### `tests/install/node_exporter_test.sh`

在容器里把 `apt-get` / `dpkg-query` / `systemctl` 换成 stub，`prometheus-node-exporter`
换成一个**行为接近真实二进制**的替身：`--help` 打印 `tests/install/fixtures/` 里从上游
真实二进制抓下来的帮助输出（0.18.1 / 1.3.1 / 1.7.0），**未知参数像 kingpin 一样报
`unknown long flag` 并以非 0 退出**，`/metrics` 只包含这些参数实际启用的 collector。

这覆盖三个 Ubuntu 发行版的真实差异，并额外验证 `remote-node-install.sh` 可以像粘贴文本一样
从 stdin 交给交互式 bash 执行、参数能穿透到安装器：

| 版本 | `--collector.disable-defaults` | diskstats 过滤参数 | filesystem 过滤参数 |
| --- | --- | --- | --- |
| 20.04 (0.18.1) | 没有 → 逐 collector 黑名单 | `ignored-devices` | `ignored-mount-points` |
| 22.04 (1.3.1) | 有 → 白名单 | `ignored-devices` | `mount-points-exclude` |
| 24.04 (1.7.0) | 有 → 白名单 | `device-exclude` | `mount-points-exclude` |

其它断言：

- 0.18.1 不会生成该版本不存在的 `--no-collector.nvme/rapl/softnet/...`（否则真机会启动失败）
- 0.18.1 的 `--version`/`--help` 走 stderr，脚本仍能解析出版本
- 参数预检 `<bin> <ARGS> --help` 真的执行过
- 已有 `ARGS` 备份成 `*.pre-monitoring.bak`，只留一份、不被覆盖
- 幂等：重跑不改内容、不重复安装；marker 块只有一份
- 校验：运行中进程参数、本机 metrics 齐全、白名单外的 collector 真的关闭
- 失败路径：装不上包、进程参数不一致、`node_uname_info` 仍然输出 → 非 0 退出并说明原因

> 这些用例只能证明"脚本生成的参数与该版本帮助输出一致"。真实 apt 包在 20.04/22.04/24.04
> 上的安装仍要在真机验收（见 README）。

### `tests/grafana/folder_acl_test.py`

目录权限不在 provisioning 文件里（存在 `grafana-data` 卷的 DB 中），所以重建 volume 会静默
回到"匿名能看 Admin"。这个套件用**真实 Grafana 容器**验证 `server/grafana/folder-acl.py`：

- 仓库默认（空 DB）：匿名能列出并打开 Admin 看板 —— 即风险本身；
- 跑一次作业：匿名列表里没有 Admin 看板、`gpu-overview-v2` 与新增的 `node-detail` 都 403、
  Public 看板仍 200、ACL 只剩声明的那一条；
- 幂等：第二次运行打印 `already matches`；
- 漂移：手工把权限放回默认 → 匿名又能看 → 再跑作业 → 又被关回去；
- 不是数据面控制：匿名仍可 `POST /api/ds/query`（这才是"新指标对匿名可见"的真问题）；
- 服务账号 token：口令是错的也能成功（token 优先），token 无效则明确失败；
- 失败路径：管理员口令错（用 `/api/user` 校验登录名，避免把匿名回退当成成功）、
  配置里权限名非法、配置里引用不存在的 team（Grafana 拒绝创建）。

### `tests/monitoring/monitoring_test.py`

在私有 docker 网络上起 **真实** Prometheus + Grafana + relay，配 `tests/monitoring/mock_exporter.py`
作为可控假 exporter（一份 GPU、一份 node），飞书换成本地 mock 端点。覆盖：

- 13 条告警规则：UID/标题/表达式/阈值/`noDataState`/标签/annotation 与看板链接
- **PromQL 回归（`promtool test rules`）**：把 `rules.yml` 的"查询 + 阈值"翻译成
  Prometheus 规则，用合成 series 逐条验证触发/不触发，不需要等真实抓取。包含两个
  负向对照，防止用例空转：
  - `increase(gpu_xid_events_total[5m]) > 0` 对"series 首次出现在 1"的情况确实不告警
    （这正是线上会漏掉第一条 Xid 的原因）；
  - `gpu_up == bool 1` 会把掉卡的卡算成空转，必须用过滤形式 `gpu_up == 1`。
- 看板：`node-detail` 与 `gpu-overview-v2` 加载，每个面板表达式都真的去 Prometheus
  查一次（要求有结果，不是只看 HTTP 200），再经 Grafana 的 `/api/ds/query` 走一遍
  数据源与查询模型；`merge`/`organize` 转换里引用的 `Value #refId` 必须存在。
  `Public` 看板不含节点/新指标。
  （浏览器端的转换渲染无法在服务端验证，仍需真机打开面板确认。）
- 容器名带 `run_id` 后缀（`gpucheck-<base>-<pid>-<ts>`）并按标签清理，**不会**碰部署
  机器上同名的正式容器；只要这台的 docker 可用就可以在部署机上跑这个套件。
- 告警触发与恢复：假 exporter 切到掉卡/卡数 7/陈旧时间/热降频/内存不足/读取器不可用，
  用规则自己的表达式 + 阈值判定命中；Grafana 侧进入 firing，mock 飞书收到触发消息，
  恢复后再收到恢复消息
- 空转规则必须命中真正空转的卡，并且**排除**掉卡后残留的旧数值（`gpu_up == 1`）
- node_exporter 停机后 `Node Exporter Down` 告警，资源规则按 `noDataState: OK` 转 Normal

测试会在临时目录里复制 provisioning，**只**把规则 `for:` 时长和通知节奏缩短；
git 里的 `rules.yml` 本身不改（测试里会断言两者只差这些行）。

### `tests/install/install_test.sh`

在 alpine 容器里造一个假 GPU 节点（stub `nvidia-smi`、stub `systemctl` 会真的启动
exporter、mock `pynvml` 放在 `exporter.py` 旁边以覆盖真实包），然后：

- 正常安装：venv、`requirements.lock`、端口改写、`/metrics` 真有 `gpu_info`
- 幂等重跑：venv 不重建、端口回落默认、不重复创建
- 缺 `nvidia-smi` 时退出码 1 且有可操作提示；未知参数退出码 2

## 约定

- 每个套件以 `tests/common.sh` 的 `finish` 结尾（打印 `NN passed, N failed` 并以
  非 0 退出表示失败），`run-all.sh` 据此汇总。
- 断言用 `check "名字" "$实际" "$期望"`，失败会同时打印期望与实际。
- **不要在测试里连真实飞书、真实 Grafana 或真实 GPU**：relay 用 mock 端点，
  exporter 用 mock NVML，proxy 用 mock 上游，install 用 stub 二进制。
