from pathlib import Path


def resolve_regular_file(root, path):
    """Return the resolved regular file for a relative path inside root, or None."""
    relative = Path(path)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        return None
    try:
        root = root.resolve(strict=True)
        resolved = (root / relative).resolve(strict=True)
        if resolved.is_relative_to(root) and resolved.is_file():
            return resolved
    except (OSError, RuntimeError, ValueError):
        # Missing or unreadable path, symlink loop, or invalid path.
        pass
