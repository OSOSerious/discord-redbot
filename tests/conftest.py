"""
conftest.py — pytest session bootstrap for NEXUS cache tests.

Installs lightweight stubs for redbot and discord into sys.modules before
any test module is collected.  This allows importing cogs.nexus_cache.*
without a live Red-DiscordBot installation.

The stubs expose only the symbols actually referenced at import time:
  redbot.core          → commands, Config
  redbot.core.bot      → Red
  discord              → Embed, Colour, Cog (via commands)

No test logic lives here — only import shims.
"""

from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock


def _make_stub(name: str) -> types.ModuleType:
    """Return a MagicMock masquerading as a module named *name*."""
    mod = types.ModuleType(name)
    # Attribute access on the stub returns a new MagicMock automatically,
    # which handles arbitrary dotted lookups like `commands.Cog`, etc.
    mod.__class__ = MagicMock  # type: ignore[assignment]
    return mod


def _install_redbot_stubs() -> None:
    """Populate sys.modules with minimal redbot + discord stubs."""

    # ------------------------------------------------------------------ #
    # discord stubs                                                        #
    # ------------------------------------------------------------------ #
    discord_mod = types.ModuleType("discord")

    class _Colour:
        """Minimal discord.Colour stub."""

        def __init__(self, value: int = 0) -> None:
            self.value = value

        @classmethod
        def blurple(cls) -> "_Colour":
            return cls(0x5865F2)

        @classmethod
        def green(cls) -> "_Colour":
            return cls(0x57F287)

        @classmethod
        def orange(cls) -> "_Colour":
            return cls(0xFEE75C)

        @classmethod
        def red(cls) -> "_Colour":
            return cls(0xED4245)

        @classmethod
        def greyple(cls) -> "_Colour":
            return cls(0x99AAB5)

    class _Embed:
        """Minimal discord.Embed stub."""

        def __init__(self, title: str = "", colour: object = None) -> None:
            self.title = title
            self.colour = colour
            self.fields: list[dict[str, object]] = []
            self._footer: str = ""

        def add_field(
            self, name: str = "", value: str = "", inline: bool = True
        ) -> "_Embed":
            self.fields.append({"name": name, "value": value, "inline": inline})
            return self

        def set_footer(self, text: str = "") -> "_Embed":
            self._footer = text
            return self

    discord_mod.Embed = _Embed  # type: ignore[attr-defined]
    discord_mod.Colour = _Colour  # type: ignore[attr-defined]
    sys.modules["discord"] = discord_mod

    # ------------------------------------------------------------------ #
    # redbot stubs                                                         #
    # ------------------------------------------------------------------ #
    redbot_mod = types.ModuleType("redbot")
    redbot_core_mod = types.ModuleType("redbot.core")
    redbot_core_bot_mod = types.ModuleType("redbot.core.bot")

    class _Red:
        """Minimal Red bot stub."""
        pass

    class _Config:
        """Minimal Config stub."""

        @classmethod
        def get_conf(cls, *args: object, **kwargs: object) -> "_Config":
            return cls()

    class _Context:
        """Minimal commands.Context stub."""
        pass

    class _Cog:
        """Minimal commands.Cog base class."""

        def __init_subclass__(cls, **kwargs: object) -> None:
            super().__init_subclass__(**kwargs)

    def _make_command_stub(fn: object) -> object:
        """Attach .command() and .error() helpers to *fn* so that
        @group.command(...) and @group.error sub-decorators work inside
        class bodies without raising AttributeError."""

        def _sub_command(*a: object, **kw: object) -> object:
            """Stub sub-command decorator — returns the wrapped function."""
            def decorator(sub_fn: object) -> object:
                return sub_fn
            if a and callable(a[0]):
                return a[0]
            return decorator

        def _error(sub_fn: object) -> object:
            return sub_fn

        try:
            fn.command = _sub_command  # type: ignore[attr-defined]
            fn.error = _error          # type: ignore[attr-defined]
        except (AttributeError, TypeError):
            pass
        return fn

    def _group(*args: object, **kwargs: object) -> object:
        """Stub for @commands.group — returns the function with .command() attached."""
        def decorator(fn: object) -> object:
            return _make_command_stub(fn)
        # @commands.group  (no parentheses)
        if args and callable(args[0]):
            return _make_command_stub(args[0])
        # @commands.group(name="cache", ...)
        return decorator

    def _command(*args: object, **kwargs: object) -> object:
        """Stub for @commands.command decorator."""
        def decorator(fn: object) -> object:
            return _make_command_stub(fn)
        if args and callable(args[0]):
            return _make_command_stub(args[0])
        return decorator

    def _admin_or_permissions(*args: object, **kwargs: object) -> object:
        """Stub for @commands.admin_or_permissions decorator."""
        def decorator(fn: object) -> object:
            return fn
        return decorator

    class _CommandsMod(types.ModuleType):
        """Namespace that acts as the `commands` sub-module."""
        Cog = _Cog
        Context = _Context
        group = staticmethod(_group)
        command = staticmethod(_command)
        admin_or_permissions = staticmethod(_admin_or_permissions)

    commands_mod = _CommandsMod("redbot.core.commands")

    redbot_core_mod.commands = commands_mod  # type: ignore[attr-defined]
    redbot_core_mod.Config = _Config  # type: ignore[attr-defined]
    redbot_core_bot_mod.Red = _Red  # type: ignore[attr-defined]

    sys.modules["redbot"] = redbot_mod
    sys.modules["redbot.core"] = redbot_core_mod
    sys.modules["redbot.core.bot"] = redbot_core_bot_mod
    sys.modules["redbot.core.commands"] = commands_mod

    # Make `from redbot.core import commands` work
    redbot_mod.core = redbot_core_mod  # type: ignore[attr-defined]
    redbot_core_mod.bot = redbot_core_bot_mod  # type: ignore[attr-defined]

    # Stub prometheus_client so nexus_cache_cog.py import doesn't error
    prom_mod = types.ModuleType("prometheus_client")

    class _Counter:
        def __init__(self, *a: object, **kw: object) -> None:
            pass
        def labels(self, **kw: object) -> "_Counter":
            return self
        def inc(self, amount: float = 1) -> None:
            pass

    class _Gauge:
        def __init__(self, *a: object, **kw: object) -> None:
            pass
        def set(self, value: float) -> None:
            pass

    prom_mod.Counter = _Counter  # type: ignore[attr-defined]
    prom_mod.Gauge = _Gauge  # type: ignore[attr-defined]
    sys.modules["prometheus_client"] = prom_mod


# Install stubs immediately when conftest is loaded (before collection).
_install_redbot_stubs()
