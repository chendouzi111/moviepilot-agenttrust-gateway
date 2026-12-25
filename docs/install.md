# 安装教程（微信直连网关版 / AgentTrustGateway）

## 1. 前置条件

- MoviePilot v3（`>=3.0.0`）。
- 使用 ESA 自动配置时：阿里云账号有 ESA 与 Aliyun DNS 权限的 AccessKey；域名已完成 ICP 备案并接入 ESA（站点若为 CNAME 接入，插件会自动维护 Aliyun DNS CNAME）。
- 主通道：容器内每 10 分钟访问测速站获取当前出口 IPv6（需给 MoviePilot 容器接入 `enable_ipv6: true` 的 Docker 网络，默认 IPv6 NAT）；回退：宿主机脚本把全局 IPv6 写入 `/docker/moviepilot-v2/config/relay-allinone-host-ipv6.txt`（容器内 `/config/relay-allinone-host-ipv6.txt`）。

## 2. 安装插件

1. 插件市场索引 `https://github.com/chendouzi111/MoviePilot-Plugins` → 搜索「微信直连网关版」→ 安装 `AgentTrustGateway` 1.4.0。
2. 或把本仓库 `https://github.com/chendouzi111/moviepilot-agenttrust-gateway` 加为市场源安装。
3. 或本地安装：复制 `plugins.v3/agenttrustgateway/` 到 `/config/local-plugins/plugins.v3/`，合并 `package.v3.json` 后重载。

## 3. 基础配置

在 MoviePilot 插件页填写并启用：

| 字段 | 说明 |
| --- | --- |
| 启用插件 | 开 |
| 授信用户 | 可使用智能体的普通用户（管理员默认可用） |
| 微信小程序 AppID / AppSecret / 模板 ID / 跳转版本 | 用于订阅消息与 openid 绑定；不需要推送可留空 |
| 启用 ESA 自动配置 | 默认关闭；需要自动维护 ESA/证书时再打开 |
| 定时自动站点签到 | 按需开启；选择日期（留空=每天）和时间，保存自动转换为 cron |

## 4. ESA 配置（开启开关后填写）

| 字段 | 示例 | 说明 |
| --- | --- | --- |
| 阿里云 AccessKey ID / Secret | — | 最小权限 RAM 用户即可（ESA + 云解析） |
| DDNS 域名 | `nas.example.com` | 指向 NAS IPv6 的域名 |
| 回源/小程序访问域名 | `mp.example.com` | 直连小程序访问的公共域名 |
| 回源端口 | `3000` | MoviePilot 对外端口 |
| 宿主 IPv6 文件（回退） | `/config/relay-allinone-host-ipv6.txt` | 测速站失败时读取；主通道为每 10 分钟测速站 |
| 证书提前续签天数 | `30` | 1–90 |
| 自动申请/自动续签免费 SSL 证书 | 开 | 关闭则只同步 DNS/回源，不申请证书 |

保存后等待首次同步（每 60 秒检查，首次可能耗时约 1 分钟申请证书）；插件页显示证书卡片。

## 5. 小程序端

- 使用本系列仓库 `moviepilot-agent-miniapp`（MP小程序直连版）。
- `utils/config.js`：`baseUrl` 填 `https://mp.example.com`；`pluginId` 可填 `AgentTrustGateway`（或保持 `AgentTrust`，小程序自动回退识别）。
- 微信公众平台 request 合法域名加入该 HTTPS 域名；上传并设为体验版/正式版。

## 6. 验证

```bash
# 插件权限接口
curl -H "X-API-KEY: $MP_API_TOKEN" http://127.0.0.1:3000/api/v1/plugin/AgentTrustGateway/trusted
# 插件页证书卡片（需启用 ESA 且已配置）
# 直接访问 https://mp.example.com/api/v1/system/ping 应经 ESA 到达 MoviePilot
```

## 7. 卸载与清理

- 卸载时插件会延迟检查已安装列表，若已卸载则删除 `/config/agenttrust-gateway/certs` 证书目录与 `ssl_cert` 数据；不会删除阿里云上的 ESA 记录/证书，如需删除请到阿里云控制台操作。

## Docker IPv6 网络（测速站主通道，方案一）

容器要访问 IPv6-only 测速站，需要给 MoviePilot 容器接入一个启用 IPv6 的 Docker 网络（默认 `gateway_mode_ipv6=nat`，容器出站自动 NAT 成宿主机当前公网 IPv6）。最小改动示例：

```yaml
services:
  moviepilot:
    networks:
      default: {}
      ipv6net: {}

networks:
  ipv6net:
    enable_ipv6: true
    ipam:
      config:
        - subnet: fd00:6d70:7669::/64
          gateway: fd00:6d70:7669::1
```

修改后执行 `docker compose up -d` 会重建 `moviepilot` 容器（PostgreSQL/Redis 不受影响），启动后容器内应能访问 `http://test6.ustc.edu.cn/results/result.php`。插件最多每 10 分钟请求一次该地址，并对新地址做 ≥10 分钟稳定确认；未配置该网络时自动回退宿主 IPv6 文件。

