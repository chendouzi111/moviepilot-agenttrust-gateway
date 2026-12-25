# 微信直连网关版（AgentTrustGateway）

<p align="center">MoviePilot v3 插件（ID：<code>AgentTrustGateway</code>）：在「微信直连标准版」的全部能力上，增加阿里云 ESA 自动配置、回源/CNAME 维护与免费 SSL 证书自动申请/续签；内置独立站点签到核心与定时签到，为「MP小程序直连版」提供直接访问 MoviePilot 的边缘网关能力。</p>

## 定位

- **微信直连网关版 = 微信直连标准版（授信/通知/微信推送/站点/插件/系统管理）+ ESA 边缘网关自动配置与免费证书。**
- 面向「MP小程序直连版」：小程序直接登录/访问你的 MoviePilot；本插件负责把 MoviePilot 通过阿里云 ESA 暴露为可访问的 HTTPS 域名。
- **不包含 Relay Gateway / 中转连接器**（那是「微信互联网关版」的职责）；直连版小程序不需要 NAS 绑定和端到端中转。
- **ESA 自动配置开关默认关闭**：关闭时隐藏全部 ESA 配置/证书页面内容，也不运行 ESA 服务；开启后才显示阿里云 AccessKey、DDNS/回源域名、证书等板块。

当前版本：**1.4.0**。

## 功能特性

- 与微信直连标准版完全一致的接口服务：授信名单/校验、通知聚合、微信订阅消息推送（openid 绑定、额度、outbox 推送）、站点状态/签到/刷新/保号现场查询、插件管理、系统状态、网络检测、定时自动站点签到。
- **自给自足站点签到**：内置独立签到核心（`deps/ptsignin_core`），不依赖 `PTSiteSignIn` 等第三方插件，自动签到所有启用站点；插件页可选择执行日期/时间（日期留空=每天），保存后自动转换为 cron 表达式；后台服务按时触发，插件页展示当前计划与最近触发结果。
- **ESA 自动配置（可选，默认关）**：
  - IPv6 双线路：线路一优先容器内每 10 分钟从测速站获取当前出口 IPv6，失败回退线路二（IPv6 文件）；插件页显示当前地址与实际线路；新地址需 ≥10 分钟稳定确认；
  - 只用填一个「网关访问域名」，自动派生回源子域名并维护 AAAA 记录；
  - 若 ESA 站点为 CNAME 接入（`AccessType=CNAME`），自动在阿里云 DNS 创建/更新 CNAME；
  - 自动创建/更新回源规则到 `DDNS域名:端口`；
  - 自动申请/续签 Let's Encrypt 免费证书，保存证书公钥 `cert.pem` 与 `meta.json` 到 `/config/agenttrust-gateway/certs`；
  - 插件页证书卡片 + 「🔄 立即续签证书」按钮 + 自动续签（默认提前 30 天）。
- 卸载插件时自动删除本地证书文件与 `ssl_cert` 数据，不保留证书。
- **内置保号规则与签到核心**：`deps/ptdepiler_rules/` 与 `deps/ptsignin_core/` 随插件打包，自动签到所有启用站点，无需安装或配置 `PTSiteSignIn` / `PTDepilerMp` 等第三方插件。

## 安装教程

### 通过索引仓库（推荐）

1. MoviePilot 插件市场源添加 `https://github.com/chendouzi111/MoviePilot-Plugins`。
2. 搜索「微信直连网关版」安装 `AgentTrustGateway` 1.4.0。

### 从本仓库安装

把 `https://github.com/chendouzi111/moviepilot-agenttrust-gateway` 加入插件市场源安装；或复制 `plugins.v3/agenttrustgateway/` 到 `/config/local-plugins/plugins.v3/` 并合并 `package.v3.json` 后重载。

## 配置

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `enabled` | 关 | 启用插件 |
| 智能助手权限 | — | 统一由 MoviePilot 用户管理 → 用户权限 → 智能助手控制 |
| `wechat_appid` / `wechat_appsecret` / `wechat_template_id` | 空 | 微信订阅消息与 `wx.login` 换 openid |
| `wechat_state` | trial | 推送跳转版本：developer / trial / formal |
| `auto_signin_enabled` | 关 | 定时自动站点签到开关 |
| `auto_signin_date` | 空 | 自动签到日期 `YYYY-MM-DD`，留空=每天 |
| `auto_signin_time` | 08:00 | 自动签到时间 `HH:MM`，保存后转换为 cron |
| `esa_enabled` | **关** | ESA 自动配置总开关 |
| `aliyun_access_key_id` / `aliyun_access_key_secret` | 空 | 阿里云 AccessKey（开启 ESA 后显示） |
| `gateway_domain` / `origin_port` | 空/3000 | 网关访问域名（只需填一个；绑定/回源/证书统一使用，回源子域名自动派生）、MoviePilot 端口 |
| `ipv6_file` | `/config/relay-allinone-host-ipv6.txt` | 线路二 IPv6 文件：线路一（容器内测速站）失败时读取 |
| `ssl_auto_enabled` / `ssl_renew_days` | 开 / 30 | 自动申请/续签证书与提前天数 |

## 使用教程

1. 安装并启用插件，填写授信用户、微信小程序配置（如使用微信推送）。
2. 在插件页按需开启「定时自动站点签到」并选择日期/时间（日期留空=每天），保存后自动转换为 cron 表达式。
3. 准备「MP小程序直连版」，`utils/config.js` 的 `baseUrl` 指向你的直连域名（例如 `https://mp.example.com`）；`pluginId` 可填 `AgentTrustGateway`（默认 `AgentTrust` 时会自动回退探测本插件）。
3. 如需自动配置 ESA：打开「启用 ESA 自动配置」后 ESA 配置会立即显示，填写阿里云 AccessKey、网关访问域名、回源端口、线路二 IPv6 文件与证书续签天数后保存即可（无需保存后重开）。
4. 保存后插件每 60 秒同步：AAAA 记录 → 阿里云 DNS CNAME（CNAME 接入站点）→ 回源规则 → 免费证书；插件页显示证书卡片。
5. 小程序直接登录 MoviePilot 使用全部功能；证书到期前按天数自动续签，也可在插件页手动续签。
6. IPv6 获取：主通道为容器内每 10 分钟查询测速站（需给 MoviePilot 容器接入 `enable_ipv6: true` 的 Docker 网络，默认 IPv6 NAT）；回退通道为宿主机脚本写入 `/docker/moviepilot-v2/config/relay-allinone-host-ipv6.txt`。

## 接口文档

插件路由前缀：`/api/v1/plugin/AgentTrustGateway`。除与标准版相同的授信/通知/微信/站点/插件/系统接口外，新增：

- `POST /cert/renew`（允许匿名，需要页面 nonce）：手动续签免费 SSL 证书；仅 `esa_enabled=true` 有效。

完整接口见 [docs/api.md](docs/api.md)。

## 项目架构

```text
plugins.v3/agenttrustgateway/
├─ __init__.py       插件生命周期、配置/表单/页面、标准版全部 API、ESA/证书服务
├─ esa_sync.py       阿里云 ESA/DDNS/AliDNS CNAME/证书 API 封装
├─ selfservice.py    站点签到/保号规则自给执行
└─ deps/             内置 PT 站点保号规则
```

连接架构：
```text
MP小程序直连版 ──HTTPS──▶ ESA 边缘（可选自动证书）──HTTP 回源──▶ nas.example.com:3000 ──▶ MoviePilot / 本插件
                                   ▲
                          线路二 IPv6 文件 → 本插件 EsaSync 同步 AAAA/CNAME/回源/证书
```

详细架构：[docs/architecture.md](docs/architecture.md)。

## 版本历史

- **v1.5.0（当前）**：ESA 开关即时联动无需保存重开；只填「网关访问域名」自动派生回源子域名；插件页显示当前 IPv6 地址与线路一/线路二来源。
- **v1.4.0**：智能助手权限统一读取 MoviePilot 用户管理 permissions.agent；移除插件内授信用户名单的权限判断，/check 返回官方权限状态
- **v1.3.0**：ESA IPv6 双通道获取（容器内每 10 分钟测速站优先、宿主文件回退）与 ≥10 分钟稳定性确认；只接受公网 IPv6，过滤临时地址轮换

- **v1.2.0**：站点签到改为内置独立签到核心，无需安装/配置第三方签到插件，自动签到所有启用站点；结果持久化到本地 JSON。
- v1.1.0：新增定时自动站点签到：插件页选择日期/时间自动转 cron，后台服务按时执行并展示最近结果。
- v1.0.0：初始版本：在微信直连标准版基础上增加阿里云 ESA 自动配置、回源/CNAME 维护与免费 SSL 证书。

## 版本区别

| 插件 | 小程序 | 连接方式 | ESA | Relay Gateway |
| --- | --- | --- | --- | --- |
| 微信直连标准版 | MP小程序直连版 | 直连 MoviePilot | ❌ | ❌ |
| **微信直连网关版（本仓库）** | MP小程序直连版 | 直连 MoviePilot + 可选 ESA 边缘/证书 | 可开关（默认关） | ❌ |
| 微信互联标准版 | MP小程序公共版 | 外部 Relay Gateway | ❌ | 外部 |
| 微信互联网关版 | MP小程序公共版 | 内嵌/外部 Relay Gateway | 可开关（默认关） | 内置可开关 |

## 隐私与安全

- 仓库不含真实 AccessKey、AppSecret、域名、AppID、模板 ID、API Key 或用户数据。
- ESA 免费证书私钥由阿里云托管，API 只返回证书公钥；本地仅保存 `cert.pem` 与 `meta.json`。
- ESA 关闭时不显示、不调用阿里云；卸载时清理本地证书目录与证书数据。

> 启用插件并打开 ESA 开关后，插件会立即按双线路自动检测 IPv6 并在插件页 IPv6 卡片显示当前地址与线路来源，无需等阿里云 AccessKey 填写完成；阿里云配置完整后再同步 ESA 解析、回源与证书。
