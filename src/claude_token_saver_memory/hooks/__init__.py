"""Cross-platform Claude Code lifecycle hooks and settings installer."""

from claude_token_saver_memory.hooks.installer import install_hooks, uninstall_hooks
from claude_token_saver_memory.hooks.pre_compact import handle_pre_compact
from claude_token_saver_memory.hooks.session_start import handle_session_start

__all__ = [
    "handle_pre_compact",
    "handle_session_start",
    "install_hooks",
    "uninstall_hooks",
]
