"""BGOS platform and tools for the fork's gateway."""
from tools.registry import registry

from hermes_channel_bgos.bgos_adapter import BGOSAdapter
from hermes_channel_bgos.connected_apps import register_connected_apps

register_connected_apps(registry.register)
__all__ = ["BGOSAdapter"]
