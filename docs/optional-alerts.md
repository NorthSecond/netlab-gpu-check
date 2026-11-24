# 可选告警规则（默认未加载）

`server/grafana/provisioning/alerting/rules.yml` 当前 provision 了 13 条规则，
覆盖节点存活、掉卡、卡数、采集停滞、热降频、空转、节点资源以及 Xid。
本文件只剩两条**没有**默认启用、按需手工合并的备选规则。

要启用某一条，把对应片段合并进 `rules.yml` 的 `groups[0].rules` 里（保持 `uid` 唯一），
然后重启 Grafana：

```bash
cd server && docker compose restart grafana
```

已经启用的规则（**不要**再从这里复制，否则会出现重复告警）：

| 规则 | 说明 |
| --- | --- |
| `gpu-exporter-stale` | 采集停滞：`time() - gpu_exporter_last_success_timestamp_seconds > 120` |
| `gpu-not-reporting` | 单卡消失：`gpu_up == 0` |
| `gpu-count-mismatch` | 卡数下降：`gpu_count < max_over_time(gpu_count[6h])` |
| `gpu-idle-holding-lock` | 占卡空转（带 `gpu_up == 1`） |
| `gpu-thermal-throttling` | 热降频 |
| `gpu-xid-event` / `gpu-xid-reader-down` / `gpu-xid-reader-overflow` | Xid 事件、读取器健康与 ring buffer 溢出 |

---

## 1. GPU 温度过高（示例，阈值按机型调整）

```yaml
      - uid: gpu-temperature-high
        title: GPU Temperature High
        condition: B
        data:
          - refId: A
            relativeTimeRange:
              from: 300
              to: 0
            datasourceUid: prometheus
            model:
              expr: 'gpu_temperature_celsius'
              refId: A
              instant: true
          - refId: B
            relativeTimeRange:
              from: 0
              to: 0
            datasourceUid: __expr__
            model:
              expression: A
              type: threshold
              refId: B
              conditions:
                - evaluator:
                    type: gt
                    params:
                      - 85
        noDataState: OK
        execErrState: Error
        for: 5m
        annotations:
          summary: "GPU 温度过高: {{ $labels.node }} GPU{{ $labels.gpu_index }}"
          description: "温度 {{ $value }}°C 持续 5 分钟超过 85°C。"
        labels:
          severity: warning
```

## 2. Prometheus 自身失联（dead-man，默认不启用）

现有规则都是 `execErrState: Error`：**Prometheus 挂掉时规则进入 Error 状态，
不会发出任何通知**，等于监控静默死亡。这条恒真告警靠「收不到心跳」本身报警，
需要配合较短的 `repeat_interval`（例如 1h）才有意义。

```yaml
      - uid: gpu-monitoring-watchdog
        title: GPU Monitoring Watchdog
        condition: A
        data:
          - refId: A
            relativeTimeRange:
              from: 300
              to: 0
            datasourceUid: prometheus
            model:
              expr: 'vector(1)'
              refId: A
              instant: true
        noDataState: Alerting
        execErrState: Alerting
        for: 0m
        annotations:
          summary: "GPU 监控心跳"
          description: "这条告警应当一直处于 firing 状态；不收到它说明 Grafana/Prometheus 出了问题。"
        labels:
          severity: info
```

> 注意：核心实施计划**明确不做** `vector(1)` 心跳（它只在 Grafana 自己还活着时才有
> 意义）。如果确实需要覆盖 Prometheus/Grafana 整体失效，请设计一个独立的外部探测，
> 而不是在 Grafana 里加恒真告警。
>
> 第 1 条是示例：`noDataState` 用 `OK`，避免和「节点/指标整体消失」的兜底规则重复告警。
