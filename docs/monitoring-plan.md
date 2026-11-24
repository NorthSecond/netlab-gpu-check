# GPU 集群监控增强 — 实施计划（精简修订版）

> 状态：核心任务（P0–P3）可实施；Xid（P4）独立灰度，不阻塞核心监控上线。
> 原线上基线为 8 节点 / 64 卡、约 1111 series、301MB / 30 天；实施后以重新测量的数据为准。

## 0. 决策记录

| 决策项 | 结论 |
| --- | --- |
| 核心交付 | P0 部署现有 exporter → P1 核心遥测与进程归因 → P2 node_exporter 与目标拆分 → P3 告警与看板 |
| Xid | 保留需求，但作为独立 P4；先验证 `/dev/kmsg`，不承诺“不丢事件” |
| node_exporter | 使用 Ubuntu 发行版包 `prometheus-node-exporter` |
| 身份口径 | 以 LXC 容器名为身份，聚合使用 `container`；不增加 `user` 标签 |
| 进程命令 | 保留现有 `command`，**不采集完整 `cmdline`** |
| 归因边界 | 核心阶段只归因 NVML 报告的 GPU 相关进程，不声称覆盖容器内全部 CPU/内存消耗 |
| 记录规则 | 核心阶段不引入；出现可复现的慢查询后再按需求增加 |
| 告警链路 | Grafana 告警规则 → contact point `gpu-webhook` → feishu-relay → 飞书 |
| 看板权限 | `Admin` 目录的可见性由 `server/grafana/folder-acl.json` 声明并由 `grafana-acl` 作业对齐（默认匿名不可见）；但它只是看板层面的边界，**不是**数据面边界，不得当作敏感指标的保护措施 |
| 匿名数据面 | 接受：匿名 Viewer 可通过 `/api/ds/query` 查询全部指标（含进程/容器归因）。理由与重新评估触发条件见 README「决策记录：匿名数据面暴露」 |
| 提交与回滚 | 每阶段独立 commit；后续阶段依赖前面指标，回滚按依赖逆序执行 |

### 核心阶段不做

- 完整命令行、全系统进程 top-N、cgroup 全容器资源采集。
- 应用层训练吞吐、step time、data-loader wait 等指标。
- PCIe 链路/重传、ECC、编解码器利用率等扩展遥测。
- 记录规则、能耗账单、空闲浪费报表。
- NVLink/NVSwitch、主机 hwmon、常驻 DCGM/dcgm-exporter。
- 用 `vector(1)` 冒充外部 dead-man 心跳；如需覆盖 Prometheus/Grafana 整体失效，另行设计外部探测。

## 1. 硬件画像与目标

| 节点 | 卡型 | 数量 | 显存 | ECC 可用 |
| --- | --- | --- | --- | --- |
| S12 | RTX PRO 6000 Blackwell | 8 | 96GB | 是 |
| S53 / S750 / S98 | RTX 4090 | 各 8 | 24GB | 否 |
| S38 / S57 | RTX 3090 | 各 8 | 24GB | 否 |
| S650 | RTX A6000 | 8 | 48GB | 是 |
| S54 | RTX A6000 ×2 + RTX 5090 ×6 | 8 | 32 / 48GB | 部分 |

共计 64 卡，其中 GeForce 46 张、专业卡 18 张。异构混布时，Overview 需要支持按卡型分组，不能只看全局平均值。

目标：

1. 判断节点 CPU、内存、磁盘、网络是否成为瓶颈。
2. 判断哪些 NVML GPU 相关进程属于哪个容器，以及这些进程占多少 CPU、内存、显存和 GPU；不将其误称为容器全部资源消耗。
3. 发现掉卡、采集停滞、热降频和占卡空转；Xid 在 P4 补充。

## 2. P0 — 部署当前 exporter

线上旧版没有 `gpu_up`、`gpu_count` 和采集自检指标，先完成当前版本部署，不夹带新功能。

```bash
# 目录方式
scp -r client/ user@gpu01:/tmp/
ssh user@gpu01 'sudo bash /tmp/client/install.sh'

# 或单文件方式
scp remote-install.sh user@gpu01:/tmp/
ssh user@gpu01 'sudo bash /tmp/remote-install.sh'
```

验收：

- 8 个目标可抓取，健康节点共有 64 条 `gpu_up`、8 条 `gpu_count`。
- 抽查 `gpu_exporter_last_success_timestamp_seconds` 持续更新。
- `make test` 全绿。

回滚：使用上一已部署版本的 `client/` 重跑 `install.sh`，并确认 `/metrics` 和服务状态恢复。

## 3. P1 — exporter 核心扩展

生产采集逻辑只改 `client/exporter.py`，沿用现有 5 秒采集循环，不增加守护进程。同步更新 mock、测试、服务注释，并重新生成 `remote-install.sh`。

### 3.1 硬件遥测

| 指标 | 类型 | NVML API | 标签 |
| --- | --- | --- | --- |
| `gpu_power_limit_watts` | gauge | `GetPowerManagementLimit` | `gpu_index` |
| `gpu_violation_seconds_total` | counter | `GetViolationStatus`，ns → s | `gpu_index,reason` |
| `gpu_performance_state` | gauge | `GetPerformanceState` | `gpu_index` |

`reason` 使用 `thermal`、`power`、`sync_boost`、`board_limit`。每项独立异常隔离；不支持的 API 沿用 `_drop()` 删除对应 series，不报 0，也不影响既有指标。

新增两个低开销自检指标：

| 指标 | 类型 | 标签 | 采集方式 |
| --- | --- | --- | --- |
| `gpu_exporter_build_info` | gauge=1 | `version` | 启动时设置一次；版本来自 exporter 内唯一版本常量，发布时必须更新 |
| `gpu_exporter_collect_duration_seconds` | gauge | 无 | 用单调时钟记录最近一次完整采集循环耗时，成功或失败都更新 |

采集循环永久阻塞时，耗时 gauge 也无法更新，仍由最后成功时间和节点存活告警兜底。

### 3.2 进程与容器归因

保留现有指标及其标签，避免破坏看板和兼容性测试：

- `gpu_process_info{gpu_index,pid,container,command}`
- `gpu_process_memory_bytes{gpu_index,pid,container}`

新增两个进程级指标。它们是进程整体数据，**不带 `gpu_index`**，避免多卡进程重复计算：

| 指标 | 标签 | 说明 |
| --- | --- | --- |
| `gpu_process_cpu_cores` | `pid,container` | 差分 `/proc/<pid>/stat` 的 utime+stime；多线程可大于 1 |
| `gpu_process_rss_bytes` | `pid,container` | 从 `/proc/<pid>/status` 读取常驻内存 |

新增四个容器聚合指标：

| 指标 | 标签 | 聚合口径 |
| --- | --- | --- |
| `gpu_container_memory_bytes` | `container` | 按 GPU、PID 汇总显存 |
| `gpu_container_cpu_cores` | `container` | 每个唯一进程只计算一次 |
| `gpu_container_processes` | `container` | 唯一 PID 数，不是 GPU-PID 记录数 |
| `gpu_container_gpus` | `container` | 唯一 `gpu_index` 数 |

实现约束：

- 进程内部身份使用 `(pid,starttime)`，PID 重用后重置 CPU 差分基线。
- 首次看到进程时先建立 CPU 基线，下一周期再发布差值。
- 同一进程出现在多张 GPU 时，CPU、RSS、进程数只计一次；显存和占卡数按 GPU 记录。
- 进程退出或容器变化时，删除旧 series，不保留陈旧值。
- `node`、`instance` 仍由 Prometheus 附加，exporter 不硬编码。

不采集完整 `cmdline`，因此不引入命令行中的凭据泄漏、脱敏绕过和额外高基数问题。当前匿名 Viewer 可以查询 Prometheus 数据源，不能仅靠“Public 不展示”保护指标。

这里的 CPU/RSS 和容器聚合只覆盖 NVML 报告的 compute/graphics 进程，可能漏掉数据加载、预处理及其他未使用 GPU 的容器内进程。若后续需要容器全部资源，应另做 cgroup 级聚合，不在本轮扩大为全 `/proc` 扫描。

### 3.3 验收与回滚

- 扩展 mock NVML，覆盖新指标、不支持 API、既有指标名和标签完全兼容。
- 检查 build info 版本非空、采集耗时非负，失败采集也更新耗时。
- 覆盖 CPU 差分、首样本、PID 重用、多卡进程去重、进程退出和容器聚合。
- 单台灰度，核对 `/metrics`、Prometheus 查询、exporter CPU/RSS 和采集错误后再推全量。
- 回滚到上一版本 exporter 并重新生成、部署对应安装包；P3 中依赖新指标的告警和看板需先回滚。

## 4. P2 — node_exporter 与 Prometheus 目标拆分

### 4.1 安装

新增 `client/install-node-exporter.sh`：

- 使用 `apt-get install prometheus-node-exporter`；缺少包时按需启用 `universe`。
- 显式配置 `--web.listen-address=:9100`，参数写入 `/etc/default/prometheus-node-exporter` 的 `ARGS`。
- 先解析实际版本。支持 `--collector.disable-defaults` 时使用白名单；旧版本使用针对该版本明确列出的黑名单，不声称两者天然等价。
- 白名单只启用 `cpu`、`meminfo`、`loadavg`、`stat`、`filesystem`、`diskstats`、`netdev`。
- `diskstats` 只保留实际承载数据的物理盘、RAID/LVM 设备，排除 loop/ram/zram，并避免同时展示物理盘、分区和设备映射造成的重复曲线。
- 保留必要的挂载点过滤，排除 `dev/proc/sys/run` 和容器运行时挂载。
- 幂等重跑；安装前检测已有服务并备份已有 `ARGS`，不覆盖后无法恢复。
- 安装后同时检查实际进程参数、本机 metrics 和宿主 LAN IP 的 9100 端口。

新增 `tests/install/node_exporter_test.sh`，覆盖版本分档、参数生成、已有配置备份、幂等和失败路径。

回滚时：若服务原本存在，恢复原配置并重启；只有确认由本脚本新安装时才允许卸载软件包，同时移除 `node-nodes` 目标。

部署访问边界：在 GPU 节点和监控服务器上，分别通过现有防火墙、安全组或监听地址把 9745、9100、9090 限制到管理网段/Prometheus 来源。安装脚本不得擅自重写现有防火墙；可访问性验收必须从允许的网段执行。

### 4.2 目标文件与抓取配置

运行时目标拆成：

```text
server/targets.d/gpu-nodes.json   # 从现有 GPU 目标迁移，:9745
server/targets.d/node-nodes.json  # 新增，:9100，使用相同 node 标签
```

仓库模板分别维护：

- `server/targets.json.example`：继续只表示 GPU 目标。
- `server/node-targets.json.example`：新增 node_exporter 目标示例。

`server/prometheus.yml` 为两个 job 分别指定文件，避免继续共用 `*.json` 导致交叉抓取：

```yaml
scrape_configs:
  - job_name: gpu-nodes
    scrape_interval: 20s
    file_sd_configs:
      - files: ['/etc/prometheus/targets/gpu-nodes.json']
        refresh_interval: 1m

  - job_name: node-nodes
    scrape_interval: 60s
    scrape_timeout: 10s
    file_sd_configs:
      - files: ['/etc/prometheus/targets/node-nodes.json']
        refresh_interval: 1m
```

核心阶段不增加 `rule_files`、rules 挂载和记录规则，也不丢弃 exporter 自身的进程指标。

验收：

- `promtool check config` 通过，8 个 GPU 目标和 8 个 node 目标全部 up。
- `node_cpu_seconds_total`、`node_memory_MemAvailable_bytes`、`node_load1`、`node_filesystem_avail_bytes`、`node_disk_reads_completed_total`、`node_disk_read_bytes_total`、`node_disk_io_time_seconds_total`、`node_network_receive_bytes_total` 有数据。
- 两个 job 的 `node` 标签一致，可以通过 `node` 关联。

## 5. P3 — 核心告警与看板

### 5.1 告警

保留现有 `GPU Node Down`、`GPU Info Missing` 及其 `noDataState: Alerting`。新增以下 8 条（Xid 的三条在 P4 单独增加，合计 13 条）：

| 告警 | 表达式或条件 | for | 级别 |
| --- | --- | --- | --- |
| 占卡空转 | 10 分钟平均利用率 `< 5`，10 分钟平均显存 `> 4e9`，且 `gpu_up == 1` | 30m | warning |
| 单卡消失 | `gpu_up == 0` | 3m | critical |
| 卡数异常 | `gpu_count < max_over_time(gpu_count[6h])`，兜住 exporter 重启后无法记住已缺失 GPU 的情况 | 3m | critical |
| 采集停滞 | `time() - gpu_exporter_last_success_timestamp_seconds > 120` | 5m | warning |
| 热降频 | `increase(gpu_violation_seconds_total{reason="thermal"}[10m]) > 60` | 5m | warning |
| node_exporter 离线 | `up{job="node-nodes"} < 1` | 3m | warning |
| 节点内存紧张 | `node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes < 0.05` | 10m | warning |
| 根文件系统空间不足 | `node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"} < 0.1` | 10m | warning |

规则约束：

- 节点卡数并不一致（S54 是 A6000×2 + 5090×6），因此不能用全局常量 8，也不在仓库里
  维护每节点预期卡数；改为与该节点最近 6 小时见过的最大卡数比较：异构节点不误报，
  掉卡与 exporter 重启后少卡都能抓到。计划内的减卡最多告警 6 小时。
- 功耗撞墙先只看板展示，不直接告警；热降频与正常功耗限制分开处理。
- 普通指标查询使用 `noDataState: OK`，由现有节点失联规则兜底；`node_exporter 离线` 使用 `noDataState: Alerting`。
- 不为“CPU 打满”使用 load1 表达式；负载和 CPU 利用率只在看板分别展示。
- 不新增内部 `vector(1)` 心跳。当前通知策略的 `repeat_interval: 12h` 保持不变。
- 告警 annotation 带 `node`、`gpu_index`（存在时）和对应看板链接。

验收必须使用可控的假 exporter，而不是只添加不可达目标：

1. 分别让假 exporter 返回 `gpu_up=0`、`gpu_count=7`、陈旧成功时间和增长的 thermal counter，确认对应规则触发及恢复。
2. 停止假 node_exporter，确认 `node-nodes` 离线和资源规则行为符合预期。
3. 用 mock 飞书端点验证 Grafana → relay 的成功投递；relay 返回 500 只能作为失败路径测试，不能视为告警验收通过。
4. 在配置真实机器人后手工发送一次测试消息，验证实际群投递。
5. 检查规则数量、UID、标签、annotation 和恢复通知。

### 5.2 看板

新建 `Admin/Node Detail`（uid `node-detail`，变量 `$node`）：

- 节点资源：CPU 使用率、load1 与核数、内存、各挂载点容量、磁盘读写吞吐/IOPS/await/繁忙比例、网络收发及错误/丢包。
- GPU：每卡利用率、显存、温度、功耗与上限、performance state、violation，并通过 `gpu_info` 展示 UUID。
- 进程与容器：现有 `command`、GPU、显存、CPU 核、RSS，以及容器聚合指标。

改造 `Admin/GPU Cluster Overview`：

- 增加按卡型分组的卡数、平均利用率和显存占比。
- 将现有按容器显存排名扩展为显存、CPU 核、进程数、占卡数。
- 节点表增加 CPU、内存可用比例和根文件系统可用比例。

`Public` 看板保持不变。此处的“Admin/Public”仍只是内容分类，不作为安全承诺。

验收：

- 对所有面板检查查询结果中的具体错误和数据有效性，不能只检查 HTTP 200。
- 覆盖单卡、多卡进程、多容器和指标缺失场景。
- JSON/YAML 解析、静态检查和现有 proxy 匿名访问回归全部通过。

回滚：先回滚本阶段告警和看板并重启 Grafana，再按需回滚 P1/P2；不声称后续阶段可脱离依赖单独回滚。

## 6. P4 — Xid 独立灰度

Xid 是有价值的增强，但读取、去重和故障语义与核心任务不同，单独验收。

### 6.1 精简范围

第一版只读取 `/dev/kmsg`，不实现 `journalctl` 自动降级：

- 非阻塞读取；启动时只处理新事件，明确不回放历史。
- 按 `/dev/kmsg` 的记录序号和读取位置增量处理，不按文本内容去重；相同文本的新记录仍可能是独立事件。
- 空读（`EAGAIN`）是健康状态；溢出和其他读取错误必须记录并反映到读取器状态。
- 解析 `Xid` 和 `SXid`，规范化 NVML PCI bus ID 与内核日志 BDF 后映射 `gpu_index`。
- 未知 BDF 也产生事件，使用 `gpu_index="unknown"` 并保留 `pci_bus_id`，不能静默丢弃。
- 读取失败时明确上报读取器不可用；日志不能刷屏。
- exporter 重启后 counter 从 0 开始，由 PromQL 按普通 counter reset 处理；服务停机、缓冲区覆盖和启动前事件仍可能遗漏。

| 指标 | 类型 | 标签 | 说明 |
| --- | --- | --- | --- |
| `gpu_xid_events_total` | counter | `gpu_index,pci_bus_id,xid,kind` | `kind` 为 `xid` 或 `sxid`；无事件时无需预建 series；用于计数/rate，不用于告警 |
| `gpu_xid_last_event_timestamp_seconds` | gauge | `gpu_index,pci_bus_id,xid,kind` | 该标签组合最近一次事件的时间，**告警依据** |
| `gpu_xid_reader_up` | gauge | 无 | 最近一次读取状态；无事件时也必须存在 |
| `gpu_xid_reader_overflow_total` | counter | 无 | ring buffer 溢出次数（启动时置 0，保证 `increase()` 可用） |
| `gpu_xid_reader_errors_total` | counter | 无 | 读取失败次数（同上） |

告警增加：

- `time() - gpu_xid_last_event_timestamp_seconds < 300`，critical，5 分钟后自动恢复。
- `gpu_xid_reader_up == 0`，持续 5 分钟，warning（读取失败/不可打开）。
- `increase(gpu_xid_reader_overflow_total[10m]) > 0`，warning（事件已丢失）。

> 为什么不用 `increase(gpu_xid_events_total[5m]) > 0`：counter 的 series 由第一次事件创建、
> 初值就是 1，窗口里没有 0 样本时 `increase()` 恒为 0，**第一条 Xid 永远不会告警**
> （已用 `promtool test rules` 复现并固化为 `tests/monitoring/` 的回归用例）。
> `gpu_xid_reader_up` 也不足以覆盖溢出：溢出后下一次成功读取立刻把它恢复为 1，
> 20 秒抓取 + 5 分钟 `for` 很可能一次都看不到，所以改用累计计数器。

如果部分节点 `/dev/kmsg` 不可读，先修复权限或显式接受该节点未覆盖；不得在缺少去重设计时直接叠加 journalctl fallback。

### 6.2 验收与回滚

- mock 覆盖 Xid、SXid、BDF 大小写、未知 BDF、相同文本的新记录、空读、读取错误和重启语义。
- 单台验证读取器状态与真实内核日志，再逐台确认权限后灰度。
- 用受控事件样本验证告警和 relay，不在生产 GPU 上主动制造 Xid。
- 回滚 Xid 告警和 exporter 扩展即可，不影响 P0–P3 的核心指标。

## 7. 交付物与检查门槛

| 阶段 | 文件 |
| --- | --- |
| P0 | 无代码改动 |
| P1 | `client/exporter.py`、`client/gpu-exporter.service` 注释、`remote-install.sh`（生成）、`tests/exporter/*` |
| P2 | `client/install-node-exporter.sh`、`tests/install/node_exporter_test.sh`、`server/prometheus.yml`、`server/node-targets.json.example`、`tests/static/checks.sh` |
| P3 | `server/grafana/provisioning/alerting/rules.yml`、`admin/node-detail.json`、`admin/gpu-overview.json`、相关静态/看板检查、`README.md` |
| P4 | `client/exporter.py`、`remote-install.sh`（生成）、`tests/exporter/*`、Xid 告警与文档 |

每个阶段都必须：

1. 更新受行为变化影响的注释和 README，不留旧语义。
2. 运行 `make test`；需要真实 Grafana、Prometheus、节点或 relay 的验收不能只靠静态测试代替。
3. 独立 commit，记录灰度结果和回滚点。
4. 检查 `git status`，不提交运行时 targets、凭据、日志或测试产物。

## 8. 采集开销与性能验收

### 8.1 理论开销

这套方案不向 CUDA kernel 插桩，不加载内核模块，不运行 DCGM，也不扫描全部 `/proc`。正常情况下主要是宿主机上的轻量读取，不能笼统声称“零开销”。

| 来源 | 频率与新增工作 | 预期影响 |
| --- | --- | --- |
| GPU 硬件遥测 | 每 5 秒、每卡**新增 7 次** NVML 调用（PCI bus id 1、功耗上限 1、P-state 1、violation 4——每个 reason 一次）；8 卡节点每轮新增 56 次，加上既有调用约 160 次/轮 | 本地 NVML 调用通常较轻，但会进入驱动；驱动异常时可能阻塞采集 |
| 进程归因 | 每 5 秒、每个唯一 GPU 进程新增读取 `stat` 和 `status`（原先已有 `cgroup`/`comm`）；多卡进程只读一次 | 都是 procfs 小文件，开销随唯一 GPU 进程数增长，不随 GPU-PID 记录数重复增长 |
| exporter 自检 | build info 启动时一次；每轮两次单调时钟读取并设置一个 gauge | 可忽略；`gpu_exporter_collect_duration_seconds` 覆盖 NVML 采集**和** Xid 读取 |
| node_exporter/diskstats | Prometheus 每 60 秒抓取时读取 procfs/sysfs 内核统计 | `diskstats` 不会真的对磁盘发起 I/O；常驻一个发行版服务，series 随设备数增长 |
| Xid（P4） | 每 5 秒非阻塞增量读取 `/dev/kmsg`，不启动 journalctl 子进程 | 无事件时空读很轻；异常日志洪泛时需要限流和读取器告警 |
| Prometheus/Grafana | GPU 20 秒、节点 60 秒抓取，告警和看板在服务端求值 | 主要增加服务端存储和查询压力，客户端只承担 metrics 抓取传输 |

新增 series 可按以下口径估算，而不是固定写成某个总量：

- 硬件遥测最多约 `8 × (1 + 1 + 4) = 48` 条/节点。
- 新自检指标 2 条/节点。
- 新进程与容器指标约 `2P + 4C` 条/节点，其中 P 是唯一 GPU 进程数，C 是有 GPU 进程的容器数。
- `diskstats` 与保留设备数成正比；节点指标采样间隔为 60 秒，样本密度是 GPU 指标的三分之一。
- Xid 无事件时只有读取器健康 series，事件 series 按实际 BDF、Xid 码和类型增长。

主要容量风险是进程 PID churn、误把大量 loop/分区纳入 diskstats，以及 node_exporter 在高核数机器上的 per-CPU series，不是 build info 或耗时 gauge。

### 8.2 灰度性能门槛

以下是**是否允许全量发布的测量预算，不是预先声称已经达到的实测结果**。选择有代表性的 GPU 任务，实施前后各观察至少 30 分钟：

1. `gpu_exporter_collect_duration_seconds` 的 Prometheus 采样 p95 目标小于 1 秒，且不能持续接近 5 秒采集周期；出现阻塞或持续超时则停止推广。
2. exporter 新增平均 CPU 目标小于单核的 1%，RSS 增量目标小于 20MB；利用保留的 `process_cpu_seconds_total`、`process_resident_memory_bytes` 和宿主测量交叉核对。
3. node_exporter 平均 CPU 目标小于单核的 1%，RSS 目标小于 50MB；版本不同只接受实测，不套用固定经验值。
4. GPU/node 抓取耗时明显小于各自超时，无持续采集错误、服务重启或 metrics 缺失。
5. 如果业务有可重复的训练/推理基准，对比实施前后吞吐和时延；没有基准时，只能说明采集器资源开销已测量，不能宣称已经实证“GPU 性能完全无损”。
6. 全量运行 24 小时后复核活跃 series、WAL/TSDB 增长、查询耗时和告警噪声。

任何一项持续超预算，都先停止全量发布并定位 NVML 调用、进程数量或设备过滤；必要时删减可选遥测或调整采集周期，不牺牲 `gpu_up`、最后成功时间和节点存活指标。
