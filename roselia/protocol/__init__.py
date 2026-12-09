"""协议层。"""

from roselia.protocol.base import EmitFn, Protocol, ProtocolError
from roselia.protocol.milky import Milky
from roselia.protocol.onebot11 import OneBot11

__all__ = ["Protocol", "ProtocolError", "EmitFn", "OneBot11", "Milky", "create_protocol"]


def create_protocol(config, emit) -> Protocol:
    """按配置创建协议实例。"""
    kind = str(config.get("protocol.type", "onebot11")).lower()
    if kind in ("milky", "milky13", "milky_1.3"):
        return Milky(config, emit)
    return OneBot11(config, emit)
