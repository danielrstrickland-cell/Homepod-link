"""MilkDrop presets inside HomePod Link, rendered by libprojectM 4 (LGPL-2.1).

projectM ships as its own library file (projectM-4.dll next to the app), loaded
here through ctypes, so it can be replaced independently as the LGPL requires.

Presets: "Cream of the Crop" by ISOSCELES (9,795 presets, 11 themes), read
straight out of presets.zip - no unpacking thousands of files at startup.
Textures: the MilkDrop texture pack, unpacked once to the user's app-data folder.
"""

import ctypes
import os
import random
import sys
import zipfile

THEMES = ["Dancer", "Drawing", "Fractal", "Geometric", "Hypnotic", "Particles",
          "Reaction", "Sparkle", "Supernova", "Waveform", "! Transition"]


def _bundle_dir():
    """Folder holding bundled files: PyInstaller's unpack dir, else next to this file."""
    return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


def _lib_path():
    """LGPL: a projectM-4.dll placed next to HomePodLink.exe replaces the built-in copy."""
    env = os.environ.get("HOMEPOD_PROJECTM_LIB")
    if env:
        return env
    name = "projectM-4.dll" if sys.platform == "win32" else "libprojectM-4.so"
    beside_exe = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), name)
    if getattr(sys, "frozen", False) and os.path.exists(beside_exe):
        return beside_exe
    return os.path.join(_bundle_dir(), name)


SWITCH_CB = ctypes.CFUNCTYPE(None, ctypes.c_bool, ctypes.c_void_p)
FAIL_CB = ctypes.CFUNCTYPE(None, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p)


class ProjectM:
    """Thin ctypes wrapper. Create it only while an OpenGL 3.3 context is current."""

    def __init__(self, width, height, texture_dirs=(), log=print):
        self.log = log
        lib = ctypes.CDLL(_lib_path())
        self.lib = lib
        H = ctypes.c_void_p
        sig = {
            "projectm_create": (H, []),
            "projectm_destroy": (None, [H]),
            "projectm_set_window_size": (None, [H, ctypes.c_size_t, ctypes.c_size_t]),
            "projectm_opengl_render_frame": (None, [H]),
            "projectm_opengl_render_frame_fbo": (None, [H, ctypes.c_uint32]),
            "projectm_pcm_add_float": (None, [H, ctypes.POINTER(ctypes.c_float), ctypes.c_uint, ctypes.c_int]),
            "projectm_load_preset_data": (None, [H, ctypes.c_char_p, ctypes.c_bool]),
            "projectm_set_texture_search_paths": (None, [H, ctypes.POINTER(ctypes.c_char_p), ctypes.c_size_t]),
            "projectm_set_preset_duration": (None, [H, ctypes.c_double]),
            "projectm_set_soft_cut_duration": (None, [H, ctypes.c_double]),
            "projectm_set_hard_cut_enabled": (None, [H, ctypes.c_bool]),
            "projectm_set_hard_cut_duration": (None, [H, ctypes.c_double]),
            "projectm_set_hard_cut_sensitivity": (None, [H, ctypes.c_float]),
            "projectm_set_beat_sensitivity": (None, [H, ctypes.c_float]),
            "projectm_set_preset_locked": (None, [H, ctypes.c_bool]),
            "projectm_set_mesh_size": (None, [H, ctypes.c_size_t, ctypes.c_size_t]),
            "projectm_set_fps": (None, [H, ctypes.c_int32]),
            "projectm_set_aspect_correction": (None, [H, ctypes.c_bool]),
            "projectm_set_preset_switch_requested_event_callback": (None, [H, SWITCH_CB, ctypes.c_void_p]),
            "projectm_set_preset_switch_failed_event_callback": (None, [H, FAIL_CB, ctypes.c_void_p]),
        }
        for name, (res, args) in sig.items():
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = res, args
        self.h = lib.projectm_create()
        if not self.h:
            raise RuntimeError("projectM could not start (OpenGL 3.3 needed)")
        lib.projectm_set_window_size(self.h, width, height)
        lib.projectm_set_aspect_correction(self.h, True)
        if texture_dirs:
            arr = (ctypes.c_char_p * len(texture_dirs))(*[d.encode() for d in texture_dirs])
            lib.projectm_set_texture_search_paths(self.h, arr, len(texture_dirs))
        self.on_switch = None
        self.on_fail = None
        self._sw = SWITCH_CB(lambda hard, _u: self.on_switch and self.on_switch(bool(hard)))
        self._fl = FAIL_CB(lambda f, m, _u: self.on_fail and self.on_fail((m or b"").decode("utf-8", "replace")))
        lib.projectm_set_preset_switch_requested_event_callback(self.h, self._sw, None)
        lib.projectm_set_preset_switch_failed_event_callback(self.h, self._fl, None)

    def resize(self, w, h):
        self.lib.projectm_set_window_size(self.h, int(w), int(h))

    def add_pcm(self, stereo):
        """stereo: float32 array (frames, 2), -1..1"""
        import numpy as np

        buf = np.ascontiguousarray(stereo, dtype=np.float32)
        self.lib.projectm_pcm_add_float(self.h, buf.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
                                        len(buf), 2)

    def load(self, text, smooth=True):
        self.lib.projectm_load_preset_data(self.h, text.encode("utf-8", "replace"), bool(smooth))

    def render(self, fbo_id=0):
        self.lib.projectm_opengl_render_frame_fbo(self.h, int(fbo_id))

    def settings(self, duration=20.0, hard_cuts=True, beat_sens=1.0, mesh=(64, 48), fps=60, locked=False):
        L, h = self.lib, self.h
        L.projectm_set_preset_duration(h, float(duration))
        L.projectm_set_soft_cut_duration(h, 3.0)
        L.projectm_set_hard_cut_enabled(h, bool(hard_cuts))
        L.projectm_set_hard_cut_duration(h, max(8.0, duration * 0.4))
        L.projectm_set_hard_cut_sensitivity(h, 2.0)
        L.projectm_set_beat_sensitivity(h, float(beat_sens))
        L.projectm_set_mesh_size(h, int(mesh[0]), int(mesh[1]))
        L.projectm_set_fps(h, int(fps))
        L.projectm_set_preset_locked(h, bool(locked))

    def destroy(self):
        if self.h:
            self.lib.projectm_destroy(self.h)
            self.h = None


class Presets:
    """Playlist over presets.zip: shuffle within chosen themes, history, favourites."""

    def __init__(self, zip_path=None, favourites=()):
        self.zip = zipfile.ZipFile(zip_path or os.path.join(_bundle_dir(), "presets.zip"))
        self.all = sorted(n for n in self.zip.namelist() if n.lower().endswith(".milk"))
        self.favourites = set(favourites)
        self.themes = set(THEMES) - {"! Transition"}
        self.only_favs = False
        self.history = []
        self.pos = -1
        self._pool()

    def _pool(self):
        if self.only_favs and self.favourites:
            self.pool = [n for n in self.all if n in self.favourites]
        else:
            self.pool = [n for n in self.all if n.split("/")[0] in self.themes] or self.all

    def set_themes(self, themes):
        self.themes = set(themes) or set(THEMES)
        self._pool()

    def theme_counts(self):
        out = {}
        for n in self.all:
            t = n.split("/")[0]
            out[t] = out.get(t, 0) + 1
        return out

    def text(self, name):
        return self.zip.read(name).decode("utf-8", "replace")

    def current(self):
        return self.history[self.pos] if 0 <= self.pos < len(self.history) else None

    def next(self):
        if self.pos < len(self.history) - 1:
            self.pos += 1
        else:
            name = random.choice(self.pool)
            self.history.append(name)
            self.history = self.history[-500:]
            self.pos = len(self.history) - 1
        return self.current()

    def prev(self):
        if self.pos > 0:
            self.pos -= 1
        return self.current()

    def toggle_favourite(self):
        cur = self.current()
        if cur:
            if cur in self.favourites:
                self.favourites.discard(cur)
            else:
                self.favourites.add(cur)
        return cur in self.favourites if cur else False

    @staticmethod
    def pretty(name):
        if not name:
            return ""
        base = os.path.splitext(name.split("/")[-1])[0]
        return f"{name.split('/')[0]} · {base}"


def texture_dirs(log=print):
    """Unpack the MilkDrop texture pack once and return its folders."""
    src = os.path.join(_bundle_dir(), "textures.zip")
    root = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~/.cache")), "HomePodLink", "textures")
    if os.path.exists(src) and not os.path.isdir(os.path.join(root, "textures")):
        try:
            with zipfile.ZipFile(src) as z:
                z.extractall(root)
        except Exception as ex:
            log(f"MilkDrop textures unavailable: {ex!r}")
    dirs = [root]
    for d, subdirs, _files in os.walk(root):
        dirs += [os.path.join(d, s) for s in subdirs]
    return dirs
