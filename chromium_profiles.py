#!/usr/bin/env python3
"""chromium-profiles: lightweight, isolated Chromium profiles.

Each profile = its own --user-data-dir under ./data/profiles/<name>, with its
own settings file (proxy, WebRTC policy, hardware spoofing) inside it.
Stdlib only. Python 3.8+.
"""
import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlparse

# When built with PyInstaller, keep data/ and browser/ next to the .exe (portable)
APP = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
HOME = Path(os.environ.get("CHROMIUM_PROFILES_HOME", APP / "data"))
PROFILES = HOME / "profiles"
CONFIG = HOME / "config.json"
BUNDLED = APP / "browser"          # drop a portable Chromium here
TMP_CACHE = Path(tempfile.gettempdir()) / "chromium-profiles-cache"
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
PROXY_RE = re.compile(r"^(http|https|socks4|socks5)://[A-Za-z0-9.\-\[\]:]+:\d{1,5}$")

DEFAULTS = {
    "chromium": "",
    # minimal: tiny cache kept inside the profile, no create/delete churn (default)
    # temp:    cache in OS temp dir, wiped on exit
    # disk:    size-capped cache kept in the profile
    "cache": "minimal",
    "cache_mb": 100,
    "extra_args": [],
}

PROFILE_DEFAULTS = {
    "proxy": "",          # scheme://host:port
    "webrtc": "strict",   # strict | default
    "spoof": False,
    "cores": 8,
    "memory": 8,          # GB: 1, 2, 4 or 8 (Chromium caps deviceMemory at 8)
    "gpu": "NVIDIA GTX 1660",
}

GPUS = {
    "NVIDIA GTX 1660": ("Google Inc. (NVIDIA)",
        "ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 (0x00002184) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    "NVIDIA RTX 3060": ("Google Inc. (NVIDIA)",
        "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 (0x00002503) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    "AMD RX 580": ("Google Inc. (AMD)",
        "ANGLE (AMD, AMD Radeon RX 580 Series (0x000067DF) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    "Intel UHD 630": ("Google Inc. (Intel)",
        "ANGLE (Intel, Intel(R) UHD Graphics 630 (0x00003E92) Direct3D11 vs_5_0 ps_5_0, D3D11)"),
}

ROOT_JUNK = [
    "ShaderCache", "GrShaderCache", "GraphiteDawnCache", "DawnCache",
    "component_crx_cache", "extensions_crx_cache", "Crashpad", "BrowserMetrics",
    "OptimizationHints", "optimization_guide_model_store", "Safe Browsing",
    "SafetyTips", "CertificateRevocation", "FirstPartySetsPreloaded",
    "MEIPreload", "OriginTrials", "Subresource Filter", "ZxcvbnData",
    "TrustTokenKeyCommitments", "PrivacySandboxAttestationsPreloaded",
    "segmentation_platform", "AutofillStates", "hyphen-data",
    "OnDeviceHeadSuggestModel", "screen_ai", "pnacl", "Crash Reports",
]
CACHE_DIRS = [
    "Cache", "Code Cache", "GPUCache", "DawnCache", "GraphiteDawnCache",
    "Media Cache", "Service Worker/CacheStorage", "Service Worker/ScriptCache",
]
PROFILE_JUNK = [
    "optimization_guide_hint_cache_store", "Download Service",
    "Feature Engagement Tracker", "BudgetDatabase", "History Provider Cache",
    "VideoDecodeStats", "AutofillStrikeDatabase",
]


# ---------- config ----------
def load_config():
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(CONFIG.read_text()))
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg):
    HOME.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, indent=2))


def keeps_cache():
    return load_config()["cache"] != "temp"


def check_name(name):
    if not NAME_RE.match(name or ""):
        raise ValueError("Name must be 1-40 chars: letters, digits, _ . -")
    return name


def load_pcfg(name):
    pc = dict(PROFILE_DEFAULTS)
    try:
        pc.update(json.loads((PROFILES / name / "launcher.json").read_text()))
    except (OSError, ValueError):
        pass
    return pc


def save_pcfg(name, pc):
    check_name(name)
    if pc["proxy"] and not PROXY_RE.match(pc["proxy"]):
        raise ValueError("Proxy format: scheme://host:port (http, https, socks4, socks5). "
                         "No user:pass in the URL; Chromium will prompt for credentials.")
    if pc["webrtc"] not in ("strict", "default"):
        raise ValueError("webrtc must be 'strict' or 'default'")
    if pc["gpu"] not in GPUS:
        raise ValueError("gpu must be one of: " + ", ".join(GPUS))
    if int(pc["memory"]) not in (1, 2, 4, 8):
        raise ValueError("memory must be 1, 2, 4 or 8")
    if not 1 <= int(pc["cores"]) <= 64:
        raise ValueError("cores must be 1-64")
    (PROFILES / name).mkdir(parents=True, exist_ok=True)
    (PROFILES / name / "launcher.json").write_text(json.dumps(pc, indent=2))


# ---------- profiles ----------
def list_profiles():
    if not PROFILES.exists():
        return []
    return sorted(p.name for p in PROFILES.iterdir() if p.is_dir())


def new_profile(name):
    check_name(name)
    if (PROFILES / name).exists():
        raise ValueError(f"Profile '{name}' already exists")
    save_pcfg(name, dict(PROFILE_DEFAULTS))


def delete_profile(name):
    check_name(name)
    shutil.rmtree(PROFILES / name, ignore_errors=True)
    shutil.rmtree(TMP_CACHE / name, ignore_errors=True)


def dir_size(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


# ---------- cleaning ----------
def _rm(path):
    size = 0
    if path.is_dir():
        size = dir_size(path)
        shutil.rmtree(path, ignore_errors=True)
    elif path.exists():
        try:
            size = path.stat().st_size
            path.unlink()
        except OSError:
            pass
    return size


def clean(name, keep_cache=False):
    """Delete regenerable data. Returns bytes freed."""
    root = PROFILES / name
    freed = sum(_rm(root / j) for j in ROOT_JUNK)
    subs = [d for d in root.glob("*")
            if d.is_dir() and (d.name == "Default" or d.name.startswith("Profile "))]
    for sub in subs:
        junk = PROFILE_JUNK + ([] if keep_cache else CACHE_DIRS)
        freed += sum(_rm(sub / j) for j in junk)
    if not keep_cache:
        freed += _rm(TMP_CACHE / name)
    return freed


# ---------- hardware spoofing extension ----------
SPOOF_JS = r"""(() => {
const C = __CFG__;
const nat = new WeakMap();
const ots = Function.prototype.toString;
const fts = function toString() { return nat.has(this) ? nat.get(this) : ots.call(this); };
nat.set(fts, ots.call(ots));
Object.defineProperty(Function.prototype, 'toString', { value: fts, writable: true, configurable: true });
const named = (fn, n) => {
  Object.defineProperty(fn, 'name', { value: n });
  nat.set(fn, 'function ' + n + '() { [native code] }');
  return fn;
};
const spoofGetter = (proto, prop, val) => {
  const d = Object.getOwnPropertyDescriptor(proto, prop);
  if (!d || !d.get) return;
  const g = named(function () { return val; }, 'get ' + prop);
  Object.defineProperty(proto, prop, { get: g, set: d.set, enumerable: d.enumerable, configurable: d.configurable });
};
spoofGetter(Navigator.prototype, 'hardwareConcurrency', C.cores);
spoofGetter(Navigator.prototype, 'deviceMemory', C.memory);
const patchGL = (Ctx) => {
  if (!Ctx) return;
  const orig = Ctx.prototype.getParameter;
  const fake = named(function (p) {
    if (p === 0x9245) return C.vendor;
    if (p === 0x9246) return C.renderer;
    return Reflect.apply(orig, this, arguments);
  }, 'getParameter');
  Object.defineProperty(Ctx.prototype, 'getParameter', { value: fake, writable: true, configurable: true, enumerable: true });
};
patchGL(window.WebGLRenderingContext);
patchGL(window.WebGL2RenderingContext);
})();
"""

SPOOF_MANIFEST = {
    "manifest_version": 3, "name": "Profile helper", "version": "1.0",
    "content_scripts": [{"matches": ["<all_urls>"], "js": ["c.js"],
                         "run_at": "document_start", "all_frames": True,
                         "match_about_blank": True, "world": "MAIN"}],
}


def write_spoof_ext(name, pc):
    d = PROFILES / name / "_spoof_ext"
    d.mkdir(parents=True, exist_ok=True)
    vendor, renderer = GPUS[pc["gpu"]]
    js = SPOOF_JS.replace("__CFG__", json.dumps({
        "cores": int(pc["cores"]), "memory": int(pc["memory"]),
        "vendor": vendor, "renderer": renderer}))
    man = json.dumps(SPOOF_MANIFEST, indent=2)
    for fname, text in (("c.js", js), ("manifest.json", man)):
        f = d / fname
        if not f.exists() or f.read_text() != text:   # avoid needless writes
            f.write_text(text)
    return d


# ---------- launching ----------
def find_chromium(cfg):
    for c in (os.environ.get("CHROMIUM_PATH"), cfg.get("chromium")):
        if c and Path(c).exists():
            return c
    if BUNDLED.exists():
        names = {"chrome.exe", "chrome", "chromium", "Chromium"}
        for p in sorted(BUNDLED.rglob("*")):
            if p.name in names and p.is_file():
                return str(p)
    for exe in ("chromium", "chromium-browser", "chrome", "google-chrome"):
        found = shutil.which(exe)
        if found:
            return found
    system = platform.system()
    if system == "Darwin":
        paths = ["/Applications/Chromium.app/Contents/MacOS/Chromium"]
    elif system == "Windows":
        local, pf = os.environ.get("LOCALAPPDATA", ""), os.environ.get("PROGRAMFILES", "")
        paths = [rf"{local}\Chromium\Application\chrome.exe",
                 rf"{pf}\Chromium\Application\chrome.exe"]
    else:
        paths = ["/snap/bin/chromium", "/usr/lib/chromium/chromium"]
    for p in paths:
        if Path(p).exists():
            return p
    raise FileNotFoundError(
        "Chromium not found. Put a portable build in the 'browser' folder or run: "
        "chromium_profiles.py set-chromium <path>")


def build_cmd(name, cfg, extra=()):
    exe = find_chromium(cfg)
    pc = load_pcfg(name)
    udd = PROFILES / name
    mode = cfg["cache"]
    if mode == "temp":
        cache_dir, size = TMP_CACHE / name, 1
    elif mode == "disk":
        cache_dir, size = udd / "Default" / "Cache", int(cfg["cache_mb"]) * 1024 * 1024
    else:
        cache_dir, size = udd / "Default" / "Cache", 1
    cache_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        exe, f"--user-data-dir={udd}",
        f"--disk-cache-dir={cache_dir}", f"--disk-cache-size={size}",
        f"--media-cache-size={size}",
        "--no-first-run", "--no-default-browser-check",
        "--disable-component-update", "--disable-background-networking",
        "--disable-breakpad", "--disable-gpu-shader-disk-cache",
        "--disable-features=OptimizationHints,OptimizationGuideModelDownloading,"
        "OptimizationTargetPrediction,MediaRouter",
    ]
    if pc["webrtc"] == "strict":
        cmd += ["--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                "--enforce-webrtc-ip-permission-check"]
    if pc["proxy"]:
        host = urlparse(pc["proxy"]).hostname
        cmd += [f"--proxy-server={pc['proxy']}",
                # no local DNS lookups: everything except the proxy itself fails to resolve locally
                f"--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE {host}"]
    if pc["spoof"]:
        cmd.append(f"--load-extension={write_spoof_ext(name, pc)}")
    return cmd + list(cfg.get("extra_args", [])) + list(extra)


def launch(name, extra=()):
    check_name(name)
    if not (PROFILES / name).exists():
        raise ValueError(f"No such profile: {name}")
    return subprocess.Popen(build_cmd(name, load_config(), extra))


def run_and_clean(name, extra=()):
    launch(name, extra).wait()
    return clean(name, keep_cache=keeps_cache())


# ---------- GUI ----------
def gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk

    root = tk.Tk()
    root.title("Chromium Profiles")
    root.geometry("380x440")
    running, names = {}, []

    lb = tk.Listbox(root, font=(None, 14), activestyle="none")
    lb.pack(fill="both", expand=True, padx=8, pady=8)
    status = tk.StringVar(value="Double-click a profile to open it")
    tk.Label(root, textvariable=status, anchor="w").pack(fill="x", padx=8)

    def current():
        sel = lb.curselection()
        return names[sel[0]] if sel else None

    def refresh():
        nonlocal names
        sel = lb.curselection()
        names = list_profiles()
        lb.delete(0, "end")
        for n in names:
            pc = load_pcfg(n)
            tags = ("P" if pc["proxy"] else "") + ("S" if pc["spoof"] else "")
            dot = "● " if n in running else "   "
            lb.insert("end", f"{dot}{n}  [{tags}]  {human(dir_size(PROFILES / n))}")
        if sel and sel[0] < len(names):
            lb.selection_set(sel[0])

    def tick():
        refresh()
        root.after(5000, tick)

    def open_profile(_=None):
        n = current()
        if not n or n in running:
            return
        try:
            proc = launch(n)
        except Exception as e:
            messagebox.showerror("Cannot launch", str(e))
            return
        running[n] = proc

        def waiter():
            proc.wait()
            freed = clean(n, keep_cache=keeps_cache())
            running.pop(n, None)
            status.set(f"'{n}' closed, freed {human(freed)}")

        threading.Thread(target=waiter, daemon=True).start()
        refresh()

    def add():
        n = simpledialog.askstring("New profile", "Profile name:")
        if n:
            try:
                new_profile(n.strip())
            except ValueError as e:
                messagebox.showerror("Error", str(e))
            refresh()

    def remove():
        n = current()
        if not n:
            return
        if n in running:
            messagebox.showinfo("In use", "Close the browser first.")
        elif messagebox.askyesno("Delete", f"Delete '{n}' and ALL its data?"):
            delete_profile(n)
            refresh()

    def settings():
        n = current()
        if not n:
            return
        pc = load_pcfg(n)
        w = tk.Toplevel(root)
        w.title(f"Settings: {n}")
        v = {"proxy": tk.StringVar(value=pc["proxy"]),
             "webrtc": tk.StringVar(value=pc["webrtc"]),
             "spoof": tk.BooleanVar(value=pc["spoof"]),
             "cores": tk.StringVar(value=str(pc["cores"])),
             "memory": tk.StringVar(value=str(pc["memory"])),
             "gpu": tk.StringVar(value=pc["gpu"])}
        rows = [("Proxy (scheme://host:port)", ttk.Entry(w, textvariable=v["proxy"], width=30)),
                ("WebRTC", ttk.Combobox(w, textvariable=v["webrtc"], values=["strict", "default"], state="readonly")),
                ("Spoof hardware", ttk.Checkbutton(w, variable=v["spoof"])),
                ("CPU cores", ttk.Combobox(w, textvariable=v["cores"], values=["2", "4", "6", "8", "12", "16"])),
                ("RAM (GB)", ttk.Combobox(w, textvariable=v["memory"], values=["1", "2", "4", "8"], state="readonly")),
                ("GPU", ttk.Combobox(w, textvariable=v["gpu"], values=list(GPUS), state="readonly"))]
        for i, (label, widget) in enumerate(rows):
            ttk.Label(w, text=label).grid(row=i, column=0, sticky="w", padx=8, pady=4)
            widget.grid(row=i, column=1, padx=8, pady=4)

        def save():
            try:
                save_pcfg(n, {"proxy": v["proxy"].get().strip(), "webrtc": v["webrtc"].get(),
                              "spoof": v["spoof"].get(), "cores": int(v["cores"].get()),
                              "memory": int(v["memory"].get()), "gpu": v["gpu"].get()})
            except (ValueError, KeyError) as e:
                messagebox.showerror("Error", str(e), parent=w)
                return
            w.destroy()
            refresh()

        ttk.Button(w, text="Save", command=save).grid(row=len(rows), column=0, columnspan=2, pady=8)

    def clean_now():
        n = current()
        if n and n not in running:
            status.set(f"Freed {human(clean(n))}")
            refresh()

    def set_path():
        p = filedialog.askopenfilename(title="Select the Chromium binary")
        if p:
            cfg = load_config()
            cfg["chromium"] = p
            save_config(cfg)

    bar = tk.Frame(root)
    bar.pack(fill="x", padx=8, pady=8)
    for text, fn in (("Open", open_profile), ("New", add), ("Settings", settings),
                     ("Delete", remove), ("Clean", clean_now), ("Chromium…", set_path)):
        tk.Button(bar, text=text, command=fn).pack(side="left", expand=True, fill="x")
    lb.bind("<Double-Button-1>", open_profile)
    if not list_profiles():
        new_profile("default")
    tick()
    root.mainloop()


# ---------- CLI ----------
def main():
    ap = argparse.ArgumentParser(description="Lightweight isolated Chromium profiles")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("gui", help="open the profile picker (default)")
    sub.add_parser("list", help="list profiles and sizes")
    for c, h in (("new", "create a profile"), ("delete", "delete a profile and its data"),
                 ("clean", "delete regenerable data of a profile")):
        sub.add_parser(c, help=h).add_argument("name")
    r = sub.add_parser("run", help="open a profile (extra flags after --)")
    r.add_argument("name")
    r.add_argument("extra", nargs=argparse.REMAINDER)
    p = sub.add_parser("profile", help="show/change a profile's proxy, webrtc and spoof settings")
    p.add_argument("name")
    p.add_argument("--proxy", help="scheme://host:port, or '' to clear")
    p.add_argument("--webrtc", choices=["strict", "default"])
    p.add_argument("--spoof", choices=["on", "off"])
    p.add_argument("--cores", type=int)
    p.add_argument("--memory", type=int, choices=[1, 2, 4, 8])
    p.add_argument("--gpu", choices=list(GPUS))
    sub.add_parser("set-chromium", help="save the chromium binary path").add_argument("path")
    c = sub.add_parser("set-cache", help="cache mode: minimal (default), temp or disk")
    c.add_argument("mode", choices=["minimal", "temp", "disk"])
    c.add_argument("--mb", type=int, help="cache cap in MB for disk mode")
    a = ap.parse_args()

    try:
        if a.cmd in (None, "gui"):
            gui()
        elif a.cmd == "list":
            for n in list_profiles():
                print(f"{n:20} {human(dir_size(PROFILES / n))}")
        elif a.cmd == "new":
            new_profile(a.name)
            print(f"Created '{a.name}'")
        elif a.cmd == "delete":
            delete_profile(a.name)
        elif a.cmd == "clean":
            print(f"Freed {human(clean(a.name))}")
        elif a.cmd == "run":
            extra = [x for x in a.extra if x != "--"]
            print(f"Freed {human(run_and_clean(a.name, extra))} on exit")
        elif a.cmd == "profile":
            pc = load_pcfg(a.name)
            changes = {"proxy": a.proxy, "webrtc": a.webrtc, "cores": a.cores,
                       "memory": a.memory, "gpu": a.gpu,
                       "spoof": None if a.spoof is None else a.spoof == "on"}
            changes = {k: v for k, v in changes.items() if v is not None}
            if changes:
                pc.update(changes)
                save_pcfg(a.name, pc)
            print(json.dumps(pc, indent=2))
        elif a.cmd == "set-chromium":
            cfg = load_config()
            cfg["chromium"] = a.path
            save_config(cfg)
        elif a.cmd == "set-cache":
            cfg = load_config()
            cfg["cache"] = a.mode
            if a.mb:
                cfg["cache_mb"] = a.mb
            save_config(cfg)
    except (ValueError, FileNotFoundError) as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    main()
