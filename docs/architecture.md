# 项目架构与连接架构（微信直连网关版）

## 整体连接架构

```text
┌────────────────────┐  HTTPS（用户 JWT）   ┌──────────────────────────┐   HTTP 回源   ┌────────────────────────────┐
│ MP小程序直连版      │ ──────────────────▶ │ 阿里云 ESA 边缘（可选）   │ ───────────▶ │ nas.example.com:3000        │
│ （直接登录 MP）     │ ◀────────────────── │ 自动证书/HTTPS/DDoS 防护  │ ◀─────────── │ MoviePilot v3 + 本插件      │
└────────────────────┘                     └──────────────────────────┘               └─────────────┬──────────────┘
                                                                                                      │
                                                                              ┌───────────────────────┴───────────────────────┐
                                                                              │ 本插件 AgentTrustGateway API（授信/通知/微信/   │
                                                                              │ 站点/插件/系统）与 EsaSync 服务（可开关）        │
                                                                              └───────────────────────────────────────────────┘
```

- ESA 开关关闭时：没有 ESA 依赖，直接由已有反向代理/公网入口把 HTTPS 转到 MoviePilot 即可；本插件等价于直连标准版。
- ESA 开关开启时：插件同步 AAAA、Aliyun DNS CNAME（CNAME 接入站点）、回源规则与免费证书；证书公钥保存在本地，私钥由阿里云托管。

## 项目架构

```text
plugins.v3/agenttrustgateway/
├─ __init__.py       插件本体：生命周期、配置/表单/页面、直连标准版全部 API、
│                    ESA 配置与证书服务、后台推送/签到/同步
├─ esa_sync.py       阿里云 ESA/AliDNS API 封装（find_site/ensure_record/
│                    ensure_dns_cname/ensure_origin/ensure_certificate）
├─ selfservice.py    站点签到/保号现场查询自给执行
└─ deps/             内置 PT 站点保号规则
```

## 关键流程

1. 直连小程序启动 → 登录 MoviePilot → 调本插件 `AgentTrustGateway` 的 `/check` 等接口。
2. 启用 ESA 后，`AgentTrustGateway.EsaSync` 每 60 秒检查：线路一优先容器内每 10 分钟测速站获取出口 IPv6，失败回退线路二（IPv6 文件）；新地址需 ≥10 分钟稳定确认：
   - `esa.sync(ipv6, ddns_domain, origin_domain, origin_port)` → AAAA/CNAME/回源规则；
   - `esa.ensure_certificate(...)` → 申请/续签证书并保存 `cert.pem`、`meta.json`。
3. 小程序访问 `https://origin_domain/api/v1/...` → ESA 边缘（HTTPS）→ 回源到 DDNS 域名:port → MoviePilot。
4. 卸载插件时清理 `/config/agenttrust-gateway/certs` 与 `ssl_cert` 数据行。

## 安全模型

- 与直连标准版相同：用户 JWT、插件 API 权限校验（`bear`/`apikey`）、管理员限制。
- 证书续签按钮使用一次性页面 nonce，匿名路由不会凭长期凭据被滥用。
- 仓库脱敏；不含真实云端密钥、域名、AppID/AppSecret 或用户数据。
