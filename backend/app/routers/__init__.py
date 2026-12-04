"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。

配额周期核对路由包含 /api/quota/ 下的两段字面路径（如 /batches），必须先于
通用资源路由注册，否则会被 /api/{module}/{entry_id} 以 entry_id 类型校验拦截。
"""
from __future__ import annotations

from app.routers import quota_reconcile, reconcile_alias, resource

ROUTERS = [quota_reconcile, reconcile_alias, resource]
