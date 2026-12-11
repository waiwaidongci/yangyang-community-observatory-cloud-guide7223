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

## 天气券承保动作

承保动作与引文动作走同一 POST 通道，规则与字段见
[天气券承保业务](UNDERWRITING.md)。

| 动作 | 说明 |
| --- | --- |
| `register-weather-term` | 登记券条款（`kind=voucher`）或联社保单条款（`kind=policy`），规则按晚首条命中 |
| `register-underwriting-policy` | 登记一份可售联社保单，引用保单条款并带保费 |
| `open-underwriting-desk` / `show-underwriting-desk` | 开柜记现金，或查现金、已押代币、已付保费与签单数 |
| `price-weather-cover` | 建批询价：返回每种券的最少/最多赔付与全批配对、逐档保费的最少押款和见证排法 |
| `sign-underwriting-order` | 按保费与押款两个预算及 `preference`（`premium` 或 `reserve`）选档签单 |
| `receive-pairing-stub` | 收晚到的同晚存根，重算同批订单押款，多出的代币当场退回柜台 |
| `read-underwriting-order` | 凭签单号回读签字时存根、保费、押款与保单号 |

`sign-underwriting-order`、三个登记动作声明为可重放动作，可带 Idempotency-Key；
签单同时以订单号为自然键，重试同号同输入回原单且不重复扣保费。
