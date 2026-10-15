"""Headless matplotlib backend setup for the legacy and pyqcm drivers."""

import matplotlib

AGG = 'agg'
_FORBIDDEN = 'tkagg'


def force_agg() -> None:
    """Switch matplotlib to Agg and make later TkAgg requests a no-op.

    Legacy code asks for TkAgg at import time, which raises on headless Linux. Call this before
    any src import. Safe to call twice.
    """
    matplotlib.use('Agg', force=True)
    original = matplotlib.use
    if getattr(original, '_harness_guard', False):
        return

    def guarded_use(backend: str, *args: object, **kwargs: object) -> None:
        # only the tk request is dropped, anything else goes through
        if str(backend).lower() == _FORBIDDEN:
            return None
        return original(backend, *args, **kwargs)

    guarded_use._harness_guard = True
    matplotlib.use = guarded_use


def assert_agg() -> None:
    """Raise if the active backend is not Agg.

    Raises:
        RuntimeError: when the backend is something else.
    """
    name = matplotlib.get_backend()
    if name.lower() != AGG:
        msg = f'matplotlib backend is {name!r}, expected Agg. Call force_agg() first.'
        raise RuntimeError(msg)
