# 接口文档（AgentTrustGateway / 微信直连网关版）

插件路由前缀：`/api/v1/plugin/AgentTrustGateway`。除 ESA 相关接口外，其余路由与「微信直连标准版（AgentTrust）」完全一致。

## 基础接口

认证：`bear` = 用户 JWT 或 `X-API-KEY`；`apikey` = `X-API-KEY`。

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| GET | `/trusted` | API Key | 授信名单与启用状态 |
| GET | `/check` | 登录 | 当前用户是否可使用智能体 |
| GET | `/notifications?limit=30` | 登录 | 通知聚合 |
| POST | `/wx/bind` | 登录 | `{code}`：绑定微信 openid |
| POST | `/wx/quota` | 登录 | `{count?, event_id?}`：上报订阅额度 |
| GET | `/wx/status` | 登录 | 绑定/剩余额度/推送就绪 |
| GET | `/site/status` | 管理员 | 站点状态与用户数据 |
| POST | `/site/signin/start` | 管理员 | 开始签到 |
| GET | `/site/signin/result` | 管理员 | 签到结果 |
| POST | `/site/refresh/start` | 管理员 | 开始站点刷新 |
| GET | `/site/refresh/result` | 管理员 | 刷新结果 |
| POST | `/site/keep/start` | 管理员 | 开始保号现场查询 |
| GET | `/site/keep/result` | 管理员 | 保号结果 |
| GET | `/admin/plugins` | 管理员 | 已安装插件列表 |
| POST | `/admin/plugin/toggle?id=&enabled=0|1` | 管理员 | 启用/停用插件（配置位） |
| POST | `/admin/plugin/reload?id=` | 管理员 | 重载插件 |
| GET | `/admin/system` | 管理员 | 系统状态摘要 |
| POST | `/net/check` | 管理员 | GitHub 等网络检测 |

## ESA 相关接口

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| POST | `/cert/renew` | 页面 nonce（匿名） | 手动续签免费 SSL 证书；body `{nonce}`；仅 `esa_enabled=true` 有效 |
| GET | （插件页内渲染） | 管理员页面 | 证书状态卡片、自动续签状态、手动续签按钮 |

> ESA 开关关闭时：`/cert/renew` 返回失败提示；表单/页面不显示 ESA 内容；后台不注册 EsaSync 服务。

## 与直连标准版的 API 关系

直连小程序 `utils/api.js` 会优先调用配置的 `pluginId`（默认 `AgentTrust`）；若返回 404 会自动尝试另一个直连插件 ID（`AgentTrust` / `AgentTrustGateway`）。因此安装本插件后，直连小程序无需改代码即可回退使用本插件接口。

## 示例

```bash
curl -H "X-API-KEY: $MP_API_TOKEN" \
  http://127.0.0.1:3000/api/v1/plugin/AgentTrustGateway/trusted
curl -H "Authorization: Bearer $USER_JWT" \
  https://mp.example.com/api/v1/plugin/AgentTrustGateway/check
```
