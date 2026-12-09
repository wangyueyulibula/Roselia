"""插件加载器。

约定很宽松，一个文件就是一个插件：

    plugins/echo.py                 # 单文件插件
    plugins/weather/__init__.py     # 包插件

模块里只要暴露 ``PLUGIN`` / ``plugin`` / ``plugins`` 之一，或者一个
``setup() -> Plugin`` 工厂，就会被识别。没有这些也不会报错，直接跳过。
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import traceback
from typing import Any

from roselia.log import get_logger
from roselia.plugin.api import Plugin, plugin_of

log = get_logger("plugins")

__all__ = ["PluginManager"]


class PluginManager:
    def __init__(self, bot: Any) -> None:
        self.bot = bot
        self.config = bot.config
        self.root = self.config.root
        self._plugins: dict[str, Plugin] = {}
        self._modules: dict[str, str] = {}
        self._errors: dict[str, str] = {}

        if self.root not in sys.path:
            sys.path.insert(0, self.root)

    # ------------------------------------------------------------ 加载
    async def load_all(self) -> None:
        dirs = self.config.get("plugins.dirs") or ["plugins", "roselia/builtin"]
        for relative in dirs:
            await self.load_dir(str(relative))
        log.info("插件加载完成：%d 个（失败 %d）", len(self._plugins), len(self._errors))

    async def load_dir(self, relative: str) -> None:
        directory = self.config.path_of(relative)
        if not os.path.isdir(directory):
            log.debug("插件目录不存在，跳过：%s", directory)
            return

        for entry in sorted(os.listdir(directory)):
            if entry.startswith(("_", ".")):
                continue
            full = os.path.join(directory, entry)
            if os.path.isfile(full) and entry.endswith(".py"):
                await self.load_module_path(full)
            elif os.path.isdir(full) and os.path.isfile(os.path.join(full, "__init__.py")):
                await self.load_module_path(os.path.join(full, "__init__.py"))

    def _module_name(self, path: str) -> str:
        relative = os.path.relpath(os.path.dirname(path) if path.endswith("__init__.py") else path, self.root)
        parts = relative.replace("\\", "/").split("/")
        if parts and parts[-1].endswith(".py"):
            parts[-1] = parts[-1][:-3]
        return ".".join(p for p in parts if p and p != ".")

    async def load_module_path(self, path: str) -> list[Plugin]:
        module_name = self._module_name(path)
        disabled = {str(n) for n in (self.config.get("plugins.disabled") or [])}

        try:
            module = importlib.import_module(module_name)
            if module_name in sys.modules:
                module = importlib.reload(module)
        except Exception as exc:
            self._errors[module_name] = f"{type(exc).__name__}: {exc}"
            log.error("插件导入失败 %s：%s", module_name, exc)
            log.debug("%s", traceback.format_exc())
            return []

        try:
            plugins = plugin_of(module)
        except Exception as exc:
            self._errors[module_name] = f"setup 失败：{exc}"
            log.error("插件初始化失败 %s：%s", module_name, exc)
            return []

        if not plugins:
            log.debug("模块 %s 未声明插件，跳过", module_name)
            return []

        loaded: list[Plugin] = []
        for plugin in plugins:
            if plugin.name in disabled:
                plugin.info.enabled = False
                plugin.info.module = module_name
                log.info("插件已按配置禁用：%s", plugin.name)
                continue
            if plugin.name in self._plugins:
                log.warning("插件重名，跳过后者：%s（%s）", plugin.name, module_name)
                continue
            plugin.info.module = module_name
            try:
                await plugin.register(self.bot)
            except Exception as exc:
                plugin.info.error = str(exc)
                self._errors[plugin.name] = str(exc)
                log.error("插件注册失败 %s：%s", plugin.name, exc)
                continue
            self._plugins[plugin.name] = plugin
            self._modules[plugin.name] = module_name
            loaded.append(plugin)

        return loaded

    # ------------------------------------------------------------ 卸载 / 重载
    async def unload(self, name: str) -> bool:
        plugin = self._plugins.pop(name, None)
        if plugin is None:
            return False
        await plugin.unregister(self.bot)
        self._modules.pop(name, None)
        return True

    async def reload(self, name: str) -> bool:
        module_name = self._modules.get(name)
        if module_name is None:
            # 可能之前加载失败，尝试按名字重新扫一遍
            return False

        await self.unload(name)
        module = sys.modules.get(module_name)
        try:
            if module is not None:
                importlib.reload(module)
        except Exception as exc:
            self._errors[module_name] = str(exc)
            log.error("插件重载失败 %s：%s", name, exc)
            return False

        disabled = {str(n) for n in (self.config.get("plugins.disabled") or [])}
        if name in disabled:
            return False

        if module is None:
            return False
        for plugin in plugin_of(module):
            if plugin.name != name:
                continue
            plugin.info.module = module_name
            await plugin.register(self.bot)
            self._plugins[name] = plugin
            self._modules[name] = module_name
            log.info("插件已重载：%s", name)
            return True
        return False

    async def reload_all(self) -> int:
        count = 0
        for name in list(self._plugins):
            if await self.reload(name):
                count += 1
        return count

    async def unload_all(self) -> None:
        for name in list(self._plugins):
            await self.unload(name)

    # ------------------------------------------------------------ 查询
    def names(self) -> list[str]:
        return sorted(self._plugins)

    def get(self, name: str) -> Plugin | None:
        return self._plugins.get(name)

    def describe(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for plugin in self._plugins.values():
            info = plugin.info
            rows.append({
                "name": info.name,
                "description": info.description,
                "version": info.version,
                "author": info.author,
                "module": info.module,
                "handlers": info.handlers,
                "tools": info.tools,
                "enabled": True,
            })
        for name, error in self._errors.items():
            rows.append({
                "name": name, "description": "", "version": "",
                "author": "", "module": name, "handlers": 0, "tools": 0,
                "enabled": False, "error": error,
            })
        return sorted(rows, key=lambda r: r["name"])

    def set_enabled(self, name: str, enabled: bool) -> None:
        """写入配置，下次启动生效（运行期开关走 enable_runtime）。"""
        disabled = [str(n) for n in (self.config.get("plugins.disabled") or [])]
        if enabled:
            disabled = [n for n in disabled if n != name]
        elif name not in disabled:
            disabled.append(name)
        self.config.set("plugins.disabled", disabled)

    async def enable_runtime(self, name: str) -> bool:
        if name in self._plugins:
            return True
        module_name = self._modules.get(name)
        if not module_name:
            # 从错误表里捞
            module_name = self._errors.get(name, "")
        module = sys.modules.get(module_name)
        if module is None:
            return False
        for plugin in plugin_of(module):
            if plugin.name != name:
                continue
            await plugin.register(self.bot)
            self._plugins[name] = plugin
            self._modules[name] = module_name
            self._errors.pop(name, None)
            return True
        return False
