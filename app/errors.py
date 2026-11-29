"""可向用户展示的业务规则错误（HTTP 400 / flash 提示）。"""


class ServiceError(Exception):
    """业务规则不满足；由路由层转成中文提示并回跳。"""
