"""The test-safe facade: lets tests patch `app.X` while the code that uses X lives in a srv module.

Tests patch the app module (`app.X = ...`, `monkeypatch.setattr(app, ...)`, `patch("app.X")`).
Once X moves into srv/<m>.py, app.X is only a re-export, and a plain patch would change that
binding while the moved code still calls its own X. The facade closes the gap with one rule:
setting or deleting a name on app also sets or deletes it on every srv module whose attribute of
that name IS (identity) the object app held before. That covers moved functions and constants,
module references such as `app.subprocess`, and both directions of mock.patch (apply, restore).

install() is called from app.py, once per import or reload of app.
"""

import gc
import sys
import types

_MISSING = object()


def _owners(name: str, old: object) -> list[types.ModuleType]:
    """The srv modules whose `name` is the very object `old` (srv.facade itself is skipped)."""
    if old is _MISSING:
        return []
    out = []
    for key, mod in list(sys.modules.items()):
        if key != "srv" and not key.startswith("srv."):
            continue
        if key == __name__ or mod is None:
            continue
        if vars(mod).get(name, _MISSING) is old:
            out.append(mod)
    return out


class Facade(types.ModuleType):
    """The class of the app module: __setattr__ and __delattr__ forward to the srv modules."""

    def __setattr__(self, name: str, value: object) -> None:
        """Set on app, then on every srv module that held the same object under this name."""
        old = vars(self).get(name, _MISSING)
        super().__setattr__(name, value)
        for mod in _owners(name, old):
            vars(mod)[name] = value

    def __delattr__(self, name: str) -> None:
        """Delete from app, then from every srv module that held the same object under this name."""
        old = vars(self).get(name, _MISSING)
        super().__delattr__(name)
        for mod in _owners(name, old):
            del vars(mod)[name]


def module_of(namespace: dict[str, object]) -> types.ModuleType:
    """The module object whose __dict__ is `namespace`, for a module nobody put in sys.modules.

    Tests load app.py with importlib.util.module_from_spec + exec_module and never register it, so
    `sys.modules[__name__]` does not exist; the only way back from its globals to the module is gc.
    """
    for obj in gc.get_referrers(namespace):
        if isinstance(obj, types.ModuleType) and vars(obj) is namespace:
            return obj
    raise LookupError("no module owns this namespace")  # unreachable while the caller runs inside it


def install(app_module: types.ModuleType) -> None:
    """Switch the app module to the Facade class; the program run as __main__ is also `import app`.

    Only __main__ is registered as 'app' (prod runs `python3 app.py`): a copy loaded under another
    name (test_hbfast, test_rel22) must never take the place `import app` resolves to.
    """
    if app_module.__name__ == "__main__":
        sys.modules.setdefault("app", app_module)
    app_module.__class__ = Facade
