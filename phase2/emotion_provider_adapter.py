# -*- coding: utf-8 -*-
"""Ophios Phase 2 生产 provider adapter 的显式代码注入位。

规则：
- 只有经过审查的真实 provider adapter 工厂，才允许在代码中赋值给
  PRODUCTION_PROVIDER_FACTORY；
- 本模块不读取任何环境变量，也没有 READY 开关；
- 默认值为 None：正式 server.py 入口拿到 None 时保持 fail-closed，
  不创建情绪数据库、不启动 worker、不预扣预算；
- 真实 adapter 工厂的签名必须为 factory(task) -> callable(inputs, timeout=None)，
  返回 Phase 2 BudgetedModelCaller 兼容的 model_caller；
- API Key、Token 等凭据必须由运行时安全配置注入，绝不能写入本文件或仓库。
"""

# 由经过审查的真实 adapter 模块在代码中显式替换；默认未配置。
PRODUCTION_PROVIDER_FACTORY = None


def get_production_provider_factory():
    """返回代码级注册的真实 provider 工厂；未配置或不是可调用对象时返回 None。"""
    factory = PRODUCTION_PROVIDER_FACTORY
    return factory if callable(factory) else None
