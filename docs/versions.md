# 版本功能与区别（微信直连网关版）

## 版本历史

| 版本 | 说明 |
| --- | --- |
| **v1.1.0（当前）** | 新增定时自动站点签到：插件页选择日期/时间自动转 cron，后台服务按时执行并展示最近结果 |
| v1.0.0 | 初始版本：在微信直连标准版基础上增加阿里云 ESA 自动配置、回源/CNAME 维护与免费 SSL 证书 |

## 与其它版本的区别

| 版本 | 插件 ID | 小程序 | 连接方式 | ESA | 内嵌 Relay Gateway |
| --- | --- | --- | --- | --- | --- |
| 微信直连标准版 | `AgentTrust` | MP小程序直连版 | 直连 MoviePilot | 无 | 无 |
| **微信直连网关版（本仓库）** | `AgentTrustGateway` | MP小程序直连版 | 直连 MoviePilot（可经 ESA 边缘） | 可开关，默认关 | 无 |
| 微信互联基础版 | `AgentTrustRelayStd` | MP小程序公共版 | 出站 WSS → 外部 Relay Gateway | 无 | 外部网关 |
| 微信互联网关版 | `AgentTrustRelay` | MP小程序公共版 | 内嵌/外部 Relay Gateway | 可开关，默认关 | 内置可开关 |

## 配置兼容

- 新安装默认 `esa_enabled=false`：所有 ESA 字段/页面内容隐藏，插件仅作为直连标准版使用。
- 开启 `esa_enabled` 后才会注册 ESA 同步服务并显示证书卡片；关闭后不调用阿里云 API。
