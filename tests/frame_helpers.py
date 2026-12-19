"""Frame capture without changing the engine screenshot state."""
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions


class Frame(str):
    def __new__(cls):
        return str.__new__(cls, 'frame')

    def get_size(self):
        return (1280, 720)


def frame_namespace(size):
    calls = []
    surface_state, clear_state = object(), True
    iface = NS(started=True, surftree=object(), screenshot=object(),
               screenshot_surface=surface_state, clear_screenshot=clear_state)

    def save_png(surface, stream, compress):
        stream.write(('png:%s' % (surface,)).encode())

    renpy = NS(
        game=NS(interface=iface),
        exports=NS(screenshot_to_bytes=lambda size: pytest.fail('engine screenshot state')),
        display=NS(draw=NS(screenshot=lambda tree: calls.append(('read', tree)) or Frame()),
                   scale=NS(smoothscale=lambda surface, dims: calls.append(('scale', dims)) or 'scaled'),
                   module=NS(save_png=save_png)))
    ns = load_shim_functions('_vnf_frame_png', namespace={'renpy': renpy})
    return ns, iface, calls
