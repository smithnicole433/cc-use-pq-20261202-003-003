# 非急救转运身份交接台

出发机构登记转运区间、目的地、指定接收人和一次行程使用的患者代号。承运方安排具备资格的司机、随车照护人员和车辆。乘务人员须分别用自己的设备凭据确认，病区和随车人员共同完成起运签认，随车人员和指定接收人共同完成到达签认。每次接收都将当前责任、实际签认人、所用资格和办理版本写入冻结回执。系统处理合成的非急救转运和身份交接，不判断医疗需求，也不发送急救调度指令。

## 运行与操作

需要 Python 3.11 及其 SQLite 3.35 以上版本，无第三方依赖。从项目目录运行：

```sh
python3 -m unittest discover -s tests -v
python3 -m compileall -q transferdesk tests
python3 -m transferdesk demo
python3 -m transferdesk initialize
python3 -m transferdesk create-master
python3 -m transferdesk serve
```

演示启动回环服务，登记合成机构、人员与车辆，完成起运签认、在途资格暂停及复核，再在指定照护点确认到达。临时目录随演示结束清理。日常实例默认定位本机回环端口 8061。`--db` 和 `--master` 可为不同实例选择独立路径。服务信任本机管理员、系统时钟与文件权限，设备凭据只交付登记的设备持有人。

登记员使用 `import-roster` 导入权限为 `0600` 的 UTF-8 JSON。顶层是对象，可含下列表中的数组。每个数组最多 100 项，按名册依赖顺序处理，一项失败则整批回滚。

| 数组 | 每项字段 |
| --- | --- |
| `employers` | `code`、`label`、`kind`、`region` |
| `workers` | `code`、`employer`、`display`、`role` |
| `vehicles` | `code`、`carrier`、`label`、`capabilities` |
| `worker_certificates` | `code`、`worker`、`start`、`finish` |
| `vehicle_certificates` | `code`、`vehicle`、`start`、`finish` |

机构类型包括出发医院等服务机构 `facility`、承运机构 `carrier` 和家庭照护点 `household`。医院岗位有预约人 `planner`、病区交接人 `ward`、接收人 `receiver` 和审计员 `auditor`。承运机构可登记调度员 `dispatcher`、司机 `driver`、随车照护员 `escort` 和审计员。家庭照护点只登记接收人。车辆装备支持 `wheelchair`、`stretcher`、`lift`。

时间都是 UTC Unix 秒，以半开区间计算。预约窗口最长 12 小时，最晚可安排在当前时间之后 14 天。窗口重叠的转运不可占用同一位司机、随车照护员或车辆。已经承接但尚未交付的转运继续占用资源，哪怕原计划窗口已过。人员和车辆资格须覆盖派遣时核定的剩余计划区间，签认当下也需要有效。重新签认时会以当时登记的资格和照护事实为准。

## 设备与终端

登记员使用 `issue-badge` 为指定人员签发有到期时间的独占设备文件，命令只显示保存的位置。服务将设备与人员和登记代次关联，数据库中只保存关联元数据。停用人员、停用机构或登记设备退出会使旧凭据无效。主密钥单独保存，机构编号、患者代号和设备密钥不写入服务访问日志。

设备操作可用 `python3 -m transferdesk.client --help` 查看。终端的 `submit` 从文件或标准输入读取一项操作的 JSON。加上 `--badge` 指定经办人自己的凭据；`work` 列出本人可见转运，`pending` 列出本人参与的待签认交接。命令结果以 UTF-8 JSON 返回。

在网络暂时不可用时，`python3 -m transferdesk.terminal_queue --help` 中的 `prepare` 只在独占本机文件内暂存请求。恢复连接后由操作者运行 `send`，这时才取得服务挑战并签认。应用成功或明确业务拒绝后可通过 `status` 查看返回，连接或认证暂时失败会保留待发状态。重试原内容应沿用其请求编号。

## 回环 API

客户端先把 `badge`、`request`、`action` 和 `body` 作为 JSON 发送到 POST `/v1/challenges`。验证服务下发的操作、期限和正文摘要后，客户端针对一次性挑战和本次操作计算设备证明。它将同一请求加上 `challenge` 和 `response` 后发送到 POST `/v1/commands`。成功响应位于 `data`，拒绝位于带稳定代码的 `error`。命令用有效的新设备挑战重试，已成功的写操作按同一人员、请求编号和正文返回原结果。

| 操作 | 正文与条件 |
| --- | --- |
| `request-trip` | `code`、`destination`、`receiver`、`patient_alias`、`carrier`、`window_start`、`window_end`、`equipment` |
| `amend-trip` | 起运前提交 `trip`、`version`、`carrier`、`receiver`、`window_start`、`window_end` 和 `equipment` |
| `cancel-trip` | 本机构的预约人用 `trip`、`version` 和 `reason` 取消尚未起运的转运 |
| `assign-crew` | `trip`、`version`、新 `plan`、`driver`、`escort`、`vehicle` |
| `release-crew` | 调度员用 `trip`、`version`、`plan` 和撤回原因，释放起运前派遣。原因可选 `crew_unavailable`、`vehicle_not_present`、`schedule_conflict` |
| `acknowledge` | 两名乘务人员分别提交 `trip` 和 `plan` |
| `refresh-crew` | 在途中由调度员用 `trip`、`version` 和新 `plan` 重新核对同一组资源，之后再次确认两位乘务人员 |
| `open-custody` | `trip`、`version`、新 `ceremony`、`kind` 和 `patient_alias` |
| `confirm-custody` | 指定经办人提交 `ceremony` 和同一 `patient_alias` |
| `abort-custody` | 发起人员使用 `ceremony` 取消自己未完成的签认 |
| `review-trip` | 调度员或预约人用 `trip`、`version` 复核预约风险或在途资格 |
| `view-trip`、`list-trips` | 按 `trip` 查阅，或用可选的 `after`、`limit`、`stage` 查询 |
| `list-receipts` | `trip` 必填，可按回执序号 `after` 和 `limit` 查询 |
| `pending-stamps`、`view-audit` | 可选 `after` 和 `limit`，审计记录限定本方机构 |
| `register-offline` | 预约人或调度员用 `trip`、`version`、`grant`、`kind`、`first_badge`、`second_badge` 为一次指定行程与阶段登记限时离线资格，返回绑定当时派遣、交接对象和约定时间窗的资格包 |
| `report-offline` | 用 `grant` 和一至两份 `records`（规范事实、终端自报 `site_at` 与设备 HMAC 证明）上报；命令本身仍经在线挑战认证，允许一台在线设备中继另一台已停用设备的证明 |
| `list-offline-grants` | 按 `trip`、`stage`、`state`、`after`、`limit` 查阅本机构或本人被指定的离线资格 |
| `list-offline-cases` | 分页查阅离线裁决案件，可选 `state` 为 `awaiting`、`review`、`accepted`，默认只列未接受 |
| `view-offline` | `grant` 必填，返回登记快照、双方现场/接收时刻与重复次数、复核原因和最终回执 |

交接种类包括起运 `pickup` 和到达 `arrival`。病区只能把起运签认发给现任随车照护员。到达签认由现任随车照护员发给预先指定的接收人。两个阶段都要核对患者代号；系统仅在最相关环节向有权交接的人显示代号。签认发起后仍要在接收时重新核验原发起人的设备与资格。接收一经确认，责任、版本、回执和事件统一提交。

## 暂缓与对账

登记员用 `status`、`withdraw-cert` 和 `retire-badge` 停止对象的资格。起运前受影响的资源可释放并重新派遣。在途资格变动只暂缓进一步签认，当前责任和独占资源继续归原承运方。重新启用后由调度员重新核对原人员与车辆及目的地资格，乘务人员分别确认新派遣代次。先前的照护事实仍然存在。

`roster-report`、`qualification-history` 和 `review-active` 均接收独占 JSON 文件，分页上限为 80。名册报告需要 `employer` 和 `type`（`worker` 或 `vehicle`），可传 `at` 和标识游标 `after`。资格历史需要 `type` 和 `code`。派遣复核可按 `after` 继续处理下一页。时钟导致的资格过期即使尚未复核也会阻止新的窗口签认。`inspect` 在本机检查冻结回执、当前照护事实、内部引用和审计链。

## 限时离线签认

病区通道短时断网时，双边仍可凭登记员事前安排的离线资格当面完成签认；恢复连接后再上报，中心按现场时刻而不是上报时刻说明现场事实。整条链路不依赖外部设备或支付服务，`tests/test_offline.py` 用本机合成身份覆盖双边逆序到达、重复上报、在线确认与回传竞争，以及一名操作者在现场前后停用。

**登记（联网）。** 预约人（出发机构）或调度员（承运机构）在行程处于可交接状态（起运为 `ready`、到达为 `in_care`，资格与双确认齐备）时调用 `register-offline`，指定 `grant` 编号、阶段和两台操作者的设备编号。服务把当时的派遣代次（`plan` 及司机/随车照护员/车辆的资格与人员代次）、交接对象（起运为病区经办人与现任随车照护员，到达为现任随车照护员与指定接收人）、患者代号和约定现场时间窗（默认至多 1800 秒，并受行程窗口截止约束）写入 `offline_grants`，返回可保存为 JSON 文件的资格包。资格包中的 `fact` 是双方必须签署的同一份规范事实，`fact_digest` 为其摘要。同一行程同一阶段只能有一个生效中的登记。

**本机签认（断网）。** 每台终端用自己的设备凭据对规范事实加上本侧设备编号和本机现场时刻 `site_at` 计算 HMAC-SHA256 证明，由 `python3 -m transferdesk.offline_terminal sign` 保存在 `--store` 指定的 `0600` 独占 SQLite 库中；`list`、`status` 可查看本机记录。终端只保存“本方已现场签认”，其状态机为 `signed → sent/accepted/review/refused`，其中 `accepted` 与 `review` 只能来自中心裁决结果；本机任何状态都不改变中心的照护责任。未被资格包指定的设备不能签认；另一行程、阶段或派遣的事实摘要与登记不符，上报时按 `offline_fact_mismatch` 拒绝。

**上报与裁决（恢复连接）。** `offline_terminal report` 用各记录自身编号作为幂等请求编号，经现有挑战/签名通道调用 `report-offline`；连接或认证暂时失败时记录回到 `signed` 待重试，业务拒绝标记 `refused`。一台仍在线的设备也可用 `submit_records`/批量正文中继另一台已停用设备的证明。中心收到声明后按登记快照中的人员代次重算设备密钥验证证明——因此签认之后才发生的停用不会使真实现场事实失效；但中心区分四类时间：终端自报的现场时刻 `site_at`（取双方较晚者作为现场完成时刻）、登记版本 `trip_version` 与 `registered_at`、中心收到时刻 `received_at`，以及承接责任的中心确认时刻 `adjudicated_at`（即回执 `transferred_at`）。

只有两份证明对应同一事实且均通过核验、双方 `site_at` 都落在事前约定期限内，并且登记后至现场完成前没有生效的设备/人员/机构停用、资格撤销或派遣变化，也没有同一行程阶段的另一份合法回执时，中心才在同一事务内写入 `source="offline"` 的冻结回执（含 `site_at`、`offline_grant`，`transferred_at` 即中心确认时刻）、补发对应的 `completed` 交接记录、把行程责任推进到下一阶段并追加审计事件。以下迟到材料一律进入 `offline_cases` 的 `review` 状态并保持既有照护事实：现场时间无法被登记窗口确认（`site_time_unconfirmed`）、已有在线或其他离线交接（`handoff_already_recorded`）、停用/撤回/派遣或行程变化在现场签认之前生效（`device_retired_before_site`、`operator_deactivated_before_site`、`qualification_revoked_before_site`、`dispatch_*_before_site` 等，明细含变化时刻）。

**幂等与查阅。** 同一 `grant` 的同一侧声明以 `(grant, side)` 去重，重复上报只累加 `report_count`；案件一旦 `accepted` 或 `review` 即返回原结论，真实离线交接无论收到多少次都只形成一份 `(trip, stage)` 唯一回执，可经 `list-receipts`、`view-offline` 同时查到 `site_at` 与 `confirmed_at`。`list-offline-grants`、`list-offline-cases` 和 `view-offline` 按机构与指定设备收窄：参与机构的预约/病区/调度/审计、被指定的操作者和目的地接收人可见，无关机构返回 `not_found`；审计员额外可见证明与完整声明。`inspect` 新增离线登记、声明、案件与回执的一致性检查，旧版数据库（user_version 1）首次初始化时自动迁移到结构版本 2。

命令示例（端口、徽章与库路径按本机实例调整）：

```sh
# 登记员在线登记，stdout 重定向为资格包
python3 -m transferdesk.client --badge planner.badge --port 8061 \
  submit register-offline reg-pickup-01 register-body.json > grant-pickup.json
# 两台设备在现场各自签认（可加 --site-at 用于合成校时）
python3 -m transferdesk.offline_terminal --badge ward.badge --store ward.off.sqlite3 \
  sign --grant grant-pickup.json --record-id ward-site-01
python3 -m transferdesk.offline_terminal --badge escort.badge --store escort.off.sqlite3 \
  sign --grant grant-pickup.json --record-id escort-site-01
# 恢复连接后上报（顺序可任意，可重复）
python3 -m transferdesk.offline_terminal --badge escort.badge --store escort.off.sqlite3 --port 8061 report
python3 -m transferdesk.offline_terminal --badge ward.badge --store ward.off.sqlite3 --port 8061 report
# 受限查阅与待复核队列（查询正文放在 JSON 文件，或用 - 读标准输入）
python3 -m transferdesk.offline_terminal --badge planner.badge --store planner.off.sqlite3 \
  --port 8061 lookup --what view --grant off-pickup-01
printf '%s' '{"state":"review","limit":80}' > review-cases.json
python3 -m transferdesk.client --badge auditor.badge --port 8061 \
  submit list-offline-cases query-cases review-cases.json
```
