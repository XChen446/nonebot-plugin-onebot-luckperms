"""Manual-code editor lifecycle; no implicit bridge or manager creation."""
from .sessions import EditorSessionManager, get_editor_manager, set_editor_manager

__all__ = ["EditorSessionManager", "get_editor_manager", "set_editor_manager"]
