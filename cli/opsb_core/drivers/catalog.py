"""The built-in Harness drivers, in their stable discovery order."""
from .antigravity_driver import AntigravityDriver
from .base import BaseDriver
from .claude_driver import ClaudeDriver
from .codex_driver import CodexDriver
from .dsh_driver import DeepSeekDriver
from .pi_driver import PiDriver

DRIVER_CLASSES: dict[str, type[BaseDriver]] = {
    driver.kind: driver
    for driver in (AntigravityDriver, CodexDriver, ClaudeDriver, PiDriver, DeepSeekDriver)
}
VALID_DRIVERS = tuple(DRIVER_CLASSES)
