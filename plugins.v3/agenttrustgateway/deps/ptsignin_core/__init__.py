"""内置 PT 签到核心（自给自足，不依赖其它 MoviePilot 插件）。

core/http/default_rules/piggo 源自 PT站点签到 3.1.17 的纯逻辑模块（MIT/AGPL，见原仓库），
随本插件打包以支持在未安装任何第三方签到插件时直接完成签到；本插件仅调用
resolve_rule / http_sign_auto / playwright_sign，不读取其它插件实例或配置。
"""
from . import core

__all__ = ["core"]
