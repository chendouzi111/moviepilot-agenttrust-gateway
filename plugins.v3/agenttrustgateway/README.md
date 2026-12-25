# 微信直连网关版（AgentTrustGateway）

MoviePilot v3 插件：在「微信直连标准版」全部能力基础上，增加阿里云 ESA 自动配置（AAAA/CNAME/回源规则）与免费 SSL 证书自动申请/续签（ESA 开关默认关闭，关闭时全部 ESA 内容隐藏且不运行）。

- 配置：`enabled`、`trusted_users`、微信 AppID/AppSecret/模板 ID/跳转版本；`auto_signin_enabled/date/time` 定时自动站点签到（日期留空=每天，保存自动转 cron）；`esa_enabled`（默认关）、阿里云密钥、DDNS/回源域名、回源端口、IPv6 文件、证书续签天数。
- 证书公钥保存于 `/config/agenttrust-gateway/certs`；ESA 不返回私钥；卸载时清理本地证书文件与证书数据。
- 详细文档见仓库根目录 `README.md` 与 `docs/`。
