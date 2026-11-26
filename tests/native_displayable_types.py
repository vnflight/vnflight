"""SDK types for small extracted-shim fixtures which supply no native classes.

Older fixtures declare Button/Text/etc locally, without a common imported SDK
base. Model their declared hierarchy at that test boundary only. Tests of the
classifier itself supply concrete native classes and never use these stand-ins.
Production cannot fall back to a class-name heuristic.
"""
from types import SimpleNamespace as NS


def install_fixture_types(renpy):
    def namespace(owner, name):
        if not hasattr(owner, name):
            setattr(owner, name, NS())
        return getattr(owner, name)

    class DeclaredSDKType(type):
        def __instancecheck__(cls, obj):
            return any(base.__name__ in cls._fixture_names for base in type(obj).__mro__)

    display = namespace(renpy, "display")
    behavior, layout = namespace(display, "behavior"), namespace(display, "layout")
    text = namespace(namespace(renpy, "text"), "text")
    for owner, name, names in (
        (behavior, "Button", ("Button", "ImageButton", "Hotspot")),
        (behavior, "ImageButton", ("ImageButton",)),
        (behavior, "Input", ("Input",)),
        (layout, "Window", ("Window", "Button", "ImageButton", "Hotspot")),
        (text, "Text", ("Text", "Input")),
    ):
        if not hasattr(owner, name):
            setattr(owner, name, DeclaredSDKType(name, (), {"_fixture_names": names}))
