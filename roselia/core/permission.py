"""权限策略：可组合的判定对象。

设计上把两种表达力合在一起：

- **整数等级**（``LEVEL(n)``）：表达「信任用户」这种中间态，不用非黑即白。
  等级存在 SQLite 的 kv 表里，主人可以运行时调整，不用改配置重启。
- **可组合策略**（``& | ~``）：判定声明在路由上，不用每个 handler 里写一遍 if。

一个 ``Perm`` 就是一次判定，两种能力共用同一套接口。
"""

from __future__ import annotations

from typing import Any, Callable

__all__ = [
    "Perm", "EVERYONE", "MASTER", "ADMIN", "GROUP_ADMIN",
    "GROUP", "PRIVATE", "LEVEL", "IN_GROUPS", "FROM_USERS",
]


class Perm:
    """一次权限判定，可用 ``&`` / ``|`` / ``~`` 组合。

    ``~`` 取反要小心：``~ADMIN`` 的含义是「不是管理员」，
    它和``非管理员能做的事``不是一回事。组合时优先用正向条件。
    """

    __slots__ = ("_check", "_desc")

    def __init__(self, check: Callable[[Any], bool], desc: str = "") -> None:
        self._check = check
        self._desc = desc or getattr(check, "__name__", "perm")

    def __call__(self, ctx: Any) -> bool:
        try:
            return bool(self._check(ctx))
        except Exception:
            # 权限判定失败一律视为拒绝，不能因为字段缺失就放行
            return False

    def __and__(self, other: "Perm") -> "Perm":
        return Perm(lambda c: self(c) and other(c), f"({self._desc} & {other._desc})")

    def __or__(self, other: "Perm") -> "Perm":
        return Perm(lambda c: self(c) or other(c), f"({self._desc} | {other._desc})")

    def __invert__(self) -> "Perm":
        return Perm(lambda c: not self(c), f"~{self._desc}")

    def __repr__(self) -> str:
        return f"Perm({self._desc})"


# --------------------------------------------------------------------------- #
# 内置策略
# --------------------------------------------------------------------------- #

EVERYONE = Perm(lambda c: True, "everyone")
MASTER = Perm(lambda c: c.is_master, "master")
ADMIN = Perm(lambda c: c.is_admin, "admin")
GROUP_ADMIN = Perm(lambda c: c.is_group and c.is_group_admin, "group_admin")
GROUP = Perm(lambda c: c.is_group, "group")
PRIVATE = Perm(lambda c: not c.is_group, "private")


def LEVEL(minimum: int) -> Perm:
    """用户等级 >= ``minimum``。主人/admin 的等级恒为 999/100。"""
    return Perm(lambda c: c.level >= minimum, f"level>={minimum}")


def IN_GROUPS(*group_ids: int) -> Perm:
    """只在指定群里可用。"""
    ids = {int(g) for g in group_ids}
    return Perm(lambda c: c.is_group and c.group_id in ids,
                f"group in {sorted(ids)}")


def FROM_USERS(*user_ids: int) -> Perm:
    """只给指定用户。"""
    ids = {int(u) for u in user_ids}
    return Perm(lambda c: c.user_id in ids, f"user in {sorted(ids)}")


# --------------------------------------------------------------------------- #
# 等级读写
# --------------------------------------------------------------------------- #

LEVEL_MASTER = 999
LEVEL_ADMIN = 100
LEVEL_DEFAULT = 0


def user_level(bot: Any, user_id: int) -> int:
    """取用户等级：名单身份优先，其次是库里的自定义等级。"""
    config = bot.config
    if config.is_master(user_id):
        return LEVEL_MASTER
    if config.is_admin(user_id):
        return LEVEL_ADMIN
    key = f"perm:level:{int(user_id)}"
    raw = bot.memory.kv_get(key, 0)
    try:
        return max(0, min(LEVEL_ADMIN - 1, int(raw)))
    except (TypeError, ValueError):
        return LEVEL_DEFAULT


def set_user_level(bot: Any, user_id: int, level: int) -> int:
    """设置自定义等级，返回实际写入值（限定在 0..99）。"""
    value = max(0, min(LEVEL_ADMIN - 1, int(level)))
    bot.memory.kv_set(f"perm:level:{int(user_id)}", value)
    return value
