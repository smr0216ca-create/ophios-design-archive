# -*- coding: utf-8 -*-
"""Ophios Phase 2 独立 provider adapter 的显式代码注入位（默认关闭）。

当前生产路径已改为与主聊天共用同一次 DeepSeek 请求（emotion_shared_chat），
不再默认调用第二次模型。本模块仅保留显式代码注入边界，供隔离测试使用：
- 默认值为 None：正式 server.py 不再依赖它；没有显式代码注入时保持 fail-closed；
- 不读取任何环境变量，也没有 READY 开关；
- 构建器签名为 builder(runtime_config) -> factory(task) -> callable(inputs, timeout=None)；
- API Key、Token 等凭据绝不写入本文件或仓库。
"""
PRODUCTION_PROVIDER_FACTORY = None


def get_production_provider_factory():
    """返回代码级注册的 provider 构建器；未配置或不可调用时返回 None。"""
    factory = PRODUCTION_PROVIDER_FACTORY
    return factory if callable(factory) else None
