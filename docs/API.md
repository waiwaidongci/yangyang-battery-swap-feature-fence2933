# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 早班领电票

早班每个自助仓只装一块电池。站长开班时提交若干种可能的到站次序（每班至多
四人、四仓、四种次序），服务独立模拟 1024 次开班，按站长给的三条底线决定是否
接单，并固定头一位可等待骑手的实票概率。

| 动作 | 作用 |
| --- | --- |
| `open-morning-shift` | 提交仓清单、报到次序预报、看好的队伍和三条底线，返回是否开班及规划明细 |
| `issue-morning-ticket` | 骑手到站凭票请求，返回实票（`firm`，立即占仓）或候补票（`standby`） |
| `collect-morning-battery` | 持票登记取走电池，实票占住的仓只认持票人 |
| `read-morning-ticket` | 按票号查询是直接领仓还是等过一个号，以及最终在哪个仓登记取走 |
| `close-morning-shift` | 收班，未决的候补票按空手离站（`expired`）处理 |

`open-morning-shift` 的三条底线以基点给出：`favorite_ratio_bp`（看好队伍的实领
人数与离线最优之比，默认 8000）、`worst_ratio_bp`（所有预报中最差的一班，默认
6500）、`firm_first_bp`（头一位当场拿到实票的机会，默认 6667）。无法兑现任一条
线时返回 `accepted=false` 且不接受开班；每种预报至少要有一人有仓可领，否则以
422 `unreachable_forecast` 拒绝。

实票一出立即占住本班那块电池；候补票在定仓前领不到电，下一位到站时两人一起定
仓，再没人来则空手离站。发票重试不会改换已发出的仓号：相同请求体的重试返回原
结果，请求体变化则以 409 `receipt_collision` 拒绝。对所有来客都能互换的同条件
仓，首票在各仓间等概率落位。

