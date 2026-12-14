# /// script
# requires-python = ">=3.12"
# dependencies = ["numpy"]
#
# [tool.orcaslicer.plugin]
# name = "Support Fins"
# description = "Adds breakaway support fins, grip tines and a bed pad to a part as it sits on the plate, baked into the mesh, then loads the finned part back onto the plate. Support Fins is by Matthew Trahan (github.com/gittrahan/support-fins, printfins.com); the designed-in fin technique is Slant 3D's. OrcaSlicer port by Tommaso Bianchi."
# author = "Matthew Trahan (gittrahan), Slant 3D technique; Orca port by Tommaso Bianchi"
# version = "0.2.0"
# ///
"""Support Fins for OrcaSlicer.

Credits: Support Fins -- the app, its fin engine and everything in web/ -- is by
Matthew Trahan (https://github.com/gittrahan/support-fins, MIT). The technique it
automates, breakaway support fins designed into the part, is Slant 3D's. This file
is only the OrcaSlicer port (Tommaso Bianchi).

The fin engine is the browser app in web/ (the same code as printfins.com), run
unchanged inside Orca's dock panel. The host API is read-only, so:

  1. the plate objects' meshes are read through orca.host.model, with their
     instance/volume transforms applied, so the part arrives as oriented in Orca;
  2. a self-contained page (style + bundles composed by build_web.py, embedded by
     build.py in the single-file artifact) is opened in a dock panel beside the
     3D view. The page posts {command: "ready"} once its listener is armed, and the
     plugin replies with the session -- those meshes plus the slicer settings the
     fins depend on (layer height -> tine height, filament -> PLA/PETG, bed size);
  3. "Send to OrcaSlicer" posts the finned STL back over the same bridge, which is
     written under the data directory and loaded onto the plate the way a second
     launch would.
"""
import base64
import gzip
import json
import os
import re
import struct
import subprocess
import sys

try:
    import orca
except ImportError:          # imported by the offline test
    orca = None

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "web")

# The OrcaCloud build (build.py) composes web/ into one self-contained page and
# embeds it here (gzip + base64) on the placeholder line below. The checkout
# path (install.sh) instead reads orca-plugin/build/panel.html next to this file.
EMBEDDED_PANEL_HTML_GZ_B64 = ""


def _log(msg):
    # stderr is teed by the host into <datadir>/log/python_*.log
    print("[support_fins] " + msg, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ geometry

def stl_bytes(tris, name="support-fins"):
    """Binary STL from an (M, 3, 3) float array. The web app recomputes normals."""
    import numpy as np
    tris = np.ascontiguousarray(tris, dtype="<f4").reshape(-1, 9)
    rec = np.zeros(len(tris), dtype=[("n", "<f4", 3), ("v", "<f4", 9), ("a", "<u2")])
    rec["v"] = tris
    head = name.encode("ascii", "replace")[:79].ljust(80, b" ")
    return head + struct.pack("<I", len(tris)) + rec.tobytes()


def world_triangles(obj, instance=0):
    """All model-part triangles of `obj` in plate coordinates (mm), (M, 3, 3)."""
    import numpy as np
    inst = np.asarray(obj.instance(instance).matrix(), dtype=float)
    out = []
    for vol in obj.volumes():
        if not vol.is_model_part():
            continue          # modifiers, blockers, negative volumes are not geometry
        mesh = vol.mesh()
        v = np.asarray(mesh.vertices(), dtype=float)
        t = np.asarray(mesh.triangles())
        if not len(t):
            continue
        m = inst @ np.asarray(vol.matrix(), dtype=float)
        w = v @ m[:3, :3].T + m[:3, 3]
        tri = w[t]
        if np.linalg.det(m[:3, :3]) < 0:
            tri = tri[:, ::-1]    # a mirror flips the winding; flip it back
        out.append(tri)
    return np.concatenate(out) if out else np.zeros((0, 3, 3))


# ------------------------------------------------------------------ settings

def _cfg(key):
    try:
        v = orca.host.preset_bundle().full_config_value(key)
    except Exception as e:
        _log("config %s unreadable: %r" % (key, e))
        return None
    return v


def _nums(v):
    return [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", str(v))]


def slicer_settings():
    """The Orca settings the fin geometry has to agree with, as web-app values."""
    out = {}
    lh = _nums(_cfg("layer_height"))
    if lh:
        out["layer_height"] = lh[0]
    raw = _cfg("filament_type")
    if isinstance(raw, str) and raw.strip().startswith("["):
        try:
            raw = json.loads(raw)
        except ValueError:
            pass
    values = raw if isinstance(raw, (tuple,list)) else [raw]
    materials = list(dict.fromkeys(t.strip(' "').upper() for v in values
                                   for t in re.split(r"[,;]",str(v or "")) if t.strip(' "')))
    out["materials"] = materials
    families = set()
    for material in materials:
        if re.fullmatch(r"PLA(?:[ +_-].*)?",material):
            families.add("pla")
        elif re.fullmatch(r"(?:PETG|PCTG)(?:[ +_-].*)?",material):
            families.add("petg")
        else:
            families.add("manual")
    out["material"] = next(iter(families)) if len(families)==1 and "manual" not in families else None
    area = _nums(_cfg("printable_area"))        # "0x0,256x0,256x256,0x256"
    height = _nums(_cfg("printable_height"))
    if len(area) >= 4 and height:
        xs, ys = area[0::2], area[1::2]
        out["volume"] = [round(max(xs) - min(xs)), round(max(ys) - min(ys)), round(height[0])]
    return out


# ------------------------------------------------------------------ hand-off

def _orca_data_dir():
    """<datadir> for a plugin installed at <datadir>/orca_plugins/<name>/."""
    path = HERE
    while True:
        parent, leaf = os.path.split(path)
        if leaf == "orca_plugins":
            return parent
        if not parent or parent == path:
            return ""
        path = parent


def _instance_payload(paths):
    """instance_check's argv, unescape_strings_cstyle format; argv[0] is skipped."""
    argv = ["orca-slicer"] + list(paths)
    return ";".join('"%s"' % a.replace("\\", "\\\\").replace('"', '\\"') for a in argv)


def _orca_executable():
    """Absolute path of the running OrcaSlicer binary.

    Each OS has its own way to ask; sys.executable is the embedded interpreter's
    idea of it and is only the last resort.
    """
    if sys.platform == "darwin":
        import ctypes

        buf = ctypes.create_string_buffer(4096)
        size = ctypes.c_uint32(len(buf))
        if ctypes.CDLL(None)._NSGetExecutablePath(buf, ctypes.byref(size)) == 0:
            return os.path.realpath(buf.value.decode())
    elif os.name == "nt":
        import ctypes

        buf = ctypes.create_unicode_buffer(4096)
        if ctypes.windll.kernel32.GetModuleFileNameW(None, buf, len(buf)):
            return buf.value
    else:
        try:
            return os.path.realpath("/proc/self/exe")
        except OSError:
            pass
    return sys.executable or ""


def _handoff_windows(paths):
    """Deliver the files through WM_COPYDATA, the way a second launch would.

    GUI_App registers an MSW handler for WM_COPYDATA with dwData == 1 and passes
    the wide string straight to handle_message(). InstanceCheck finds the target
    by comparing instance hashes, but this code runs *inside* the target process,
    so matching our own PID identifies the window without any hash at all.
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetPropW.restype = wintypes.HANDLE
    user32.GetPropW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    user32.SendMessageW.restype = ctypes.c_longlong
    user32.SendMessageW.argtypes = [wintypes.HWND, ctypes.c_uint,
                                    ctypes.c_void_p, ctypes.c_void_p]

    class COPYDATASTRUCT(ctypes.Structure):
        _fields_ = [("dwData", ctypes.c_void_p),
                    ("cbData", wintypes.DWORD),
                    ("lpData", ctypes.c_void_p)]

    our_pid = kernel32.GetCurrentProcessId()
    found = []

    def _enum(hwnd, _lparam):
        name = ctypes.create_unicode_buffer(256)
        if user32.GetClassNameW(hwnd, name, 256) == 0 or name.value != "wxWindowNR":
            return True
        # Both properties are set on the main frame only (init_windows_properties).
        if not user32.GetPropW(hwnd, "Instance_Hash_Minor"):
            return True
        if not user32.GetPropW(hwnd, "Instance_Hash_Major"):
            return True
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value != our_pid:
            return True
        found.append(hwnd)
        return False

    proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(_enum)
    user32.EnumWindows(proc, 0)
    if not found:
        return False, "no OrcaSlicer main window found in this process"

    buf = ctypes.create_unicode_buffer(_instance_payload(paths))
    data = COPYDATASTRUCT(ctypes.c_void_p(1), ctypes.sizeof(buf),
                          ctypes.cast(buf, ctypes.c_void_p))
    # WM_COPYDATA. SendMessage blocks until the GUI thread has handled it, which
    # is fine from this worker thread and would deadlock only on the GUI thread.
    user32.SendMessageW(found[0], 0x004A, None, ctypes.byref(data))
    return True, ""


def _handoff_macos(paths):
    """Hand the files to the running app through LaunchServices.

    `open -a <bundle> <file>` sends an "open documents" Apple Event to the
    instance that is already running, which wxWidgets turns into MacOpenFiles().
    Orca only spawns a second slicer there for .3mf files, and models arrive as
    .stl/.step, so they load into this instance. This avoids reimplementing
    NSDistributedNotificationCenter in ctypes for no gain.
    """
    exe = _orca_executable()
    bundle = exe
    for _ in range(3):  # <bundle>.app/Contents/MacOS/<exe>
        bundle = os.path.dirname(bundle)
    if not bundle.endswith(".app"):
        return False, "not running from an .app bundle (%s)" % exe
    try:
        subprocess.Popen(["/usr/bin/open", "-a", bundle] + list(paths),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        return False, "open -a %s: %s" % (os.path.basename(bundle), e)
    return True, ""


def load_in_orca(path):
    """Put `path` on the running Orca's plate, the way a second launch would.

    Each OS has its own transport to the listener in InstanceCheck.cpp / GUI_App.
    Ported from Orca_plugin_Search_Engine, where only the Linux one ran on hardware.
    """
    if os.name == "nt":
        return _handoff_windows([path])
    if sys.platform == "darwin":
        return _handoff_macos([path])
    return _load_dbus(path)


def _load_dbus(path):
    """Linux: D-Bus AnotherInstance on the session bus."""
    try:
        names = subprocess.run(
            ["dbus-send", "--session", "--print-reply", "--dest=org.freedesktop.DBus",
             "/org/freedesktop/DBus", "org.freedesktop.DBus.ListNames"],
            capture_output=True, text=True, timeout=15).stdout
    except Exception as e:
        return False, "dbus-send unavailable: %s" % e
    found = re.findall(r"com\.orcaslicer\.OrcaSlicer\.InstanceCheck\.Object(\d+)", names)
    if not found:
        return False, "no running OrcaSlicer on the session bus"
    # With two Orcas open, only our own datadir's lock files say which one is us.
    cache = os.path.join(_orca_data_dir(), "cache")
    try:
        locks = sorted((f for f in os.listdir(cache) if f.endswith(".lock")),
                       key=lambda f: os.path.getmtime(os.path.join(cache, f)), reverse=True)
    except OSError:
        locks = []
    inst = next((f[:-5] for f in locks if f[:-5] in found), None)
    if inst is None:
        if len(found) > 1:
            return False, "%d OrcaSlicer instances running; can't tell which is this one" % len(found)
        inst = found[0]
    iface = "com.orcaslicer.OrcaSlicer.InstanceCheck.Object" + inst
    p = subprocess.run(
        ["dbus-send", "--session", "--type=method_call", "--dest=" + iface,
         "/com/orcaslicer/OrcaSlicer/InstanceCheck/Object" + inst,
         iface + ".AnotherInstance", "string:" + _instance_payload([path])],
        capture_output=True, text=True, timeout=15)
    if p.returncode != 0:
        return False, (p.stderr or "").strip()[:200]
    return True, ""


def out_dir():
    d = str(orca.host.plugin.storage())
    os.makedirs(d, exist_ok=True)
    return d


def _panel_html():
    """The dock-panel page: embedded (single-file build) or composed in the checkout."""
    if EMBEDDED_PANEL_HTML_GZ_B64:
        return gzip.decompress(base64.b64decode(EMBEDDED_PANEL_HTML_GZ_B64)).decode("utf-8")
    dev = os.path.join(HERE, "build", "panel.html")
    if not os.path.isfile(dev):
        raise RuntimeError("no dock-panel page; run `python3 orca-plugin/build_web.py` "
                           "(or build the single-file plugin with `python3 orca-plugin/build.py`)")
    return open(dev, encoding="utf-8").read()


if orca is not None:

    class SupportFinsScript(orca.script.ScriptPluginCapabilityBase):
        panel = None
        _session = None

        def get_name(self):
            return "Support Fins"

        def execute(self):
            model = orca.host.model()
            objects = []
            for obj in model.objects():
                if obj.instance_count() == 0:
                    continue
                tris = world_triangles(obj)
                if len(tris):
                    # Orca names an object after its file; the result gets "-fins.stl" added
                    name = re.sub(r"\.(stl|3mf|obj|stp|step|amf)$", "", obj.name or "", flags=re.I) or "part"
                    objects.append({"name": name,
                                    "stl": base64.b64encode(stl_bytes(tris, name)).decode()})
            if not objects:
                orca.host.ui.message("Add a part to the plate first, orient it the way you "
                                     "want to print it, then run Support Fins.",
                                     "Support Fins", "ok", "warning")
                return orca.ExecutionResult.skipped("empty plate")

            if not hasattr(orca.host.ui, "create_dock_panel"):
                orca.host.ui.message("This OrcaSlicer is too old for the Support Fins panel "
                                     "(orca.host.ui.create_dock_panel is missing). Update "
                                     "OrcaSlicer and try again.",
                                     "Support Fins", "ok", "warning")
                return orca.ExecutionResult.skipped("OrcaSlicer lacks create_dock_panel")

            self._session = {"command": "session", "session": slicer_settings(), "objects": objects}
            if self.panel is not None and self.panel.is_open():
                self.panel.post(self._session)            # refresh the open panel in place
            else:
                self.panel = orca.host.ui.create_dock_panel(
                    html=_panel_html(), title="Support Fins",
                    width=1400, height=900,
                    on_message=self.on_message, on_close=self.on_close, dock="right")
                self.panel.show()
                # Not posted now: the page's onMessage may not be armed when the panel
                # loads, and a session posted early would be dropped. The page posts
                # {command: "ready"} once it is listening, and on_message re-sends it.
            _log("panel refreshed with %d object(s)" % len(objects))
            return orca.ExecutionResult.success()

        def on_message(self, message):
            command = (message or {}).get("command")
            if command == "ready":
                # The page's onMessage is armed; hand it the session we withheld
                # at create_dock_panel time. A stale ready after a close is a no-op.
                if self._session is not None and self.panel is not None:
                    self.panel.post(self._session)
                return
            if command != "result":
                return
            name = re.sub(r"[^\w.\- ]", "_", message.get("name") or "").strip() or "part"
            try:
                data = base64.b64decode(message.get("b64") or "")
                if len(data) < 84:
                    raise ValueError("empty STL")
                folder = out_dir()
                for index in range(1,10001):
                    suffix = "" if index == 1 else f"-{index}"
                    path = os.path.join(folder, name[:75] + "-fins" + suffix + ".stl")
                    try:
                        with open(path, "xb") as fh:
                            fh.write(data)
                        break
                    except FileExistsError:
                        continue
                else:
                    raise ValueError("No available filename")
            except Exception as e:
                _log("result unreadable: %r" % e)
                self.panel.post({"command": "loaded", "ok": False,
                                "detail": "Could not read the finned part (%s)." % e})
                return
            try:
                ok, detail = load_in_orca(path)
            except Exception as exc:
                ok, detail = False, str(exc)
            _log("result %d bytes -> %s %s" % (len(data), path, detail))
            if ok:
                detail = ("Loaded onto the plate: %s\n\nThe original part is still "
                          "there -- delete it before slicing." % os.path.basename(path))
            else:
                detail = "Saved %s but could not load it (%s)." % (path, detail)
            self.panel.post({"command": "loaded", "ok": ok, "detail": detail})

        def on_close(self):
            self.panel = None

    @orca.plugin
    class SupportFinsPlugin(orca.base):
        def register_capabilities(self):
            orca.register_capability(SupportFinsScript)
