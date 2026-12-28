"""DaVinci Yoink: paste a video link, and it lands on your DaVinci Resolve timeline.

Workspace > Scripts > DaVinci Yoink. Paste a URL (YouTube or any site yt-dlp supports), pick a quality and
press Yoink. The file downloads to your Yoink folder, goes into a "Yoinked" bin in the Media Pool, and drops onto the
current timeline at the playhead: picture and sound each on the first track that is free there, linked together.

- 1080p H.264 + AAC by default (the smaller side capped at 1080, so vertical videos keep their full resolution).
  "Best quality" takes the source's top stream (often VP9 or AV1 at 4K). "Audio only" saves a WAV.
- Auto-dubbed videos: the ORIGINAL-language audio track is preferred over the dubs.
- Every yoink is logged (time, URL, title, file, quality) in yoink_log.csv inside the download folder.
- Yoinking the same link at the same quality again reuses the clip already in the bin.
- Linux: Resolve does not decode AAC there, so the audio is converted to PCM in a .mov after the download.

Requirements: yt-dlp with its default extras (pip install -U "yt-dlp[default]") and ffmpeg. Node.js or Deno lets
yt-dlp answer YouTube's player challenges. Common install folders (Homebrew, pip --user) are searched even when
Resolve was started from the Dock or Start menu with a short PATH.

Download folder: DAVINCI_YOINK_DIR, else the folder written by `install.py --folder`, else ~/Videos/DaVinci Yoink
(Windows, Linux) or ~/Movies/DaVinci Yoink (macOS).

Without Resolve (a small desktop window, or one command for scripts and AI assistants):
    python davinci_yoink.py                                      opens the window
    python davinci_yoink.py get <url> [<url> ...] [--quality 1080|best|audio] [--start 1:20 --end 1:45]
                                [--folder DIR] [--json] [--resolve]
    python davinci_yoink.py info <url> [--json]                  title, length and sizes; downloads nothing
    python davinci_yoink.py check                                is everything it needs installed?
--resolve also puts the clip in the open Resolve Studio project (external scripting set to Local).
The older form still works: --headless <url> [--quality ...] [--no-timeline]
Check the setup (and, with Resolve Studio reachable, what Resolve's own Python sees):
    python davinci_yoink.py --doctor

MIT License. See LICENSE.
"""
import csv, datetime, glob, json, os, platform, re, shutil, subprocess, sys

__version__ = "1.2.0"
DEFAULT_DIR = None                     # install.py --folder writes a path here in the installed copy
BIN = "Yoinked"
ORIG = "[format_note*=original]"
FORMATS = {
    "1080": f"bv*[vcodec^=avc1]+ba[ext=m4a]{ORIG}/bv*[vcodec^=avc1]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
    "best": f"bv*+ba[ext=m4a]{ORIG}/bv*+ba/b",
    "audio": f"ba[ext=m4a]{ORIG}/ba[ext=m4a]/ba",
}
SYSTEM = platform.system()
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# never a per-user install: from inside an AI desktop app on Windows it lands where Resolve cannot see it
PIP_FIX = 'python -s -m pip install --no-user -U "yt-dlp[default]"'


def _menu_folder():
    """the folder install.py --folder wrote into the menu copy, so headless runs and --doctor use it too"""
    import ast
    try:
        m = re.search(r"^DEFAULT_DIR = ('.*?'|\".*?\")", open(menu_path(), encoding="utf-8").read(), re.M)
        return ast.literal_eval(m.group(1)) if m else None
    except (OSError, ValueError, SyntaxError):
        return None


def out_dir():
    d = os.environ.get("DAVINCI_YOINK_DIR") or DEFAULT_DIR or _menu_folder()
    if d:
        return os.path.abspath(os.path.expanduser(d))
    sub = "Movies" if SYSTEM == "Darwin" else "Videos"
    return os.path.join(os.path.expanduser("~"), sub, "DaVinci Yoink")


def tool_env():
    """PATH with the usual tool folders added: Resolve started from the Dock, Finder or Start menu often sees only a
    short system PATH, so Homebrew, pip --user and similar installs would be invisible"""
    home = os.path.expanduser("~")
    extra = [os.path.join(home, ".local", "bin"), os.path.join(home, ".deno", "bin")]
    if SYSTEM == "Darwin":
        extra += ["/opt/homebrew/bin", "/usr/local/bin"] + sorted(glob.glob(os.path.join(home, "Library", "Python", "*", "bin")))
        extra += sorted(glob.glob("/Library/Frameworks/Python.framework/Versions/*/bin"), reverse=True)   # python.org
    elif SYSTEM == "Windows":
        appdata = os.environ.get("APPDATA", os.path.join(home, "AppData", "Roaming"))
        local = os.environ.get("LOCALAPPDATA", os.path.join(home, "AppData", "Local"))
        extra += sorted(glob.glob(os.path.join(appdata, "Python", "Python3*", "Scripts")))
        extra += sorted(glob.glob(os.path.join(local, "Programs", "Python", "Python3*")))
        extra += sorted(glob.glob(os.path.join(local, "Programs", "Python", "Python3*", "Scripts")))
        extra += [r"C:\Program Files\nodejs", os.path.join(local, "Microsoft", "WinGet", "Links")]
    else:
        extra += ["/usr/local/bin"]
    env = dict(os.environ)
    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    add = [p for p in extra if os.path.isdir(p) and p not in parts]
    # macOS: the added folders go FIRST, so Homebrew's tools win over /usr/bin (whose python3 is a stub that pops the
    # "install command line developer tools" dialog when those tools are missing)
    env["PATH"] = os.pathsep.join(add + parts if SYSTEM == "Darwin" else parts + add)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _apple_dev_tools():
    """True when /usr/bin/python3 is a real interpreter; on macOS it is a stub until the command line tools exist"""
    if SYSTEM != "Darwin":
        return True
    try:
        return subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True).returncode == 0
    except OSError:
        return False


def ytdlp_cmd(env):
    """yt-dlp as an executable, else as a module of a Python on PATH. Resolve's own interpreter is not used (inside
    Resolve, sys.executable is Resolve itself); the Microsoft Store python stub is skipped"""
    path = env["PATH"]
    override = os.environ.get("DAVINCI_YOINK_YTDLP")
    if override:
        found = shutil.which(override, path=path) or (override if os.path.isfile(override) else None)
        if not found:
            raise RuntimeError(f"DAVINCI_YOINK_YTDLP is set to {override}, which does not exist")
        return [found]
    exe = shutil.which("yt-dlp", path=path)
    if exe:
        return [exe]
    names = ("py", "python", "python3") if SYSTEM == "Windows" else ("python3", "python")
    for name in names:
        p = shutil.which(name, path=path)
        if not p or "WindowsApps" in p or (p.startswith("/usr/bin/") and not _apple_dev_tools()):
            continue
        r = subprocess.run([p, "-c", "import yt_dlp"], capture_output=True, env=env, creationflags=NO_WINDOW)
        if r.returncode == 0:
            return [p, "-m", "yt_dlp"]
    raise RuntimeError("yt-dlp not found: install it with  " + PIP_FIX)


def js_runtime(env):
    for rt in ("deno", "node"):
        if shutil.which(rt, path=env["PATH"]):
            return ["--js-runtimes", rt]
    return []


def private_copy(path):
    """True when a packaged app's private storage holds a copy of this AppData file. Windows redirects AppData writes
    made from inside packaged apps (such as AI desktop apps) into Packages\\<app>\\LocalCache, and other programs never
    see them. From inside that app both the real file and the private one look present, so this is a warning there;
    the doctor's Resolve view (which sees only real files) is the proof either way."""
    if SYSTEM != "Windows" or not path:
        return False
    pkgs = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Packages")
    for base, sub in ((os.environ.get("APPDATA"), "Roaming"), (os.environ.get("LOCALAPPDATA"), "Local")):
        if base and os.path.normcase(os.path.abspath(path)).startswith(os.path.normcase(base) + os.sep):
            rel = os.path.relpath(path, base)
            try:
                apps = os.listdir(pkgs)
            except OSError:
                return False
            return any(os.path.exists(os.path.join(pkgs, a, "LocalCache", sub, rel)) for a in apps)
    return False


def menu_path():
    """where install.py puts the copy that Resolve lists under Workspace > Scripts (per user)"""
    home = os.path.expanduser("~")
    if SYSTEM == "Windows":
        base = os.path.join(os.environ.get("APPDATA", os.path.join(home, "AppData", "Roaming")),
                            "Blackmagic Design", "DaVinci Resolve", "Support", "Fusion", "Scripts")
    elif SYSTEM == "Darwin":
        base = os.path.join(home, "Library", "Application Support", "Blackmagic Design", "DaVinci Resolve",
                            "Fusion", "Scripts")
    else:
        base = os.path.join(home, ".local", "share", "DaVinciResolve", "Fusion", "Scripts")
    return os.path.join(base, "Utility", "DaVinci Yoink.py")


def menu_paths():
    """the per-user copy first, then the system-wide Scripts folder (an install there is listed too)"""
    system = {"Windows": os.path.join(os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "Blackmagic Design",
                                      "DaVinci Resolve", "Fusion", "Scripts"),
              "Darwin": "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion/Scripts",
              "Linux": "/opt/resolve/Fusion/Scripts"}.get(SYSTEM)
    return [menu_path()] + ([os.path.join(system, "Utility", "DaVinci Yoink.py")] if system else [])


def python_path():
    """the interpreter behind this Python (its base install, not a venv; inside Resolve, the Python Resolve loaded)"""
    base = getattr(sys, "base_prefix", sys.prefix)
    return os.path.join(base, "python.exe") if SYSTEM == "Windows" else os.path.join(base, "bin", "python3")


def menu_version(path=None):
    try:
        m = re.search(r'^__version__ = "([^"]+)"', open(path or menu_path(), encoding="utf-8").read(), re.M)
        return m.group(1) if m else "unknown"
    except OSError:
        return None


def check(inside_resolve=False):
    """what DaVinci Yoink can find, the way it finds it at download time. inside_resolve: running in Resolve's own
    Python, which sees only real files, so the private-storage warnings do not apply there."""
    env = tool_env()
    rep = {"version": __version__, "python": sys.version.split()[0], "python_path": python_path(),
           "venv": sys.prefix != getattr(sys, "base_prefix", sys.prefix),
           "yt-dlp": None, "ffmpeg": None, "js": None, "folder": out_dir(), "menu": None, "problems": [], "warnings": []}
    found = [(p, menu_version(p)) for p in menu_paths()]
    found = [(p, v) for p, v in found if v is not None]
    if not found:
        rep["problems"].append("not installed in Resolve's Scripts menu: python install.py")
    else:
        p, mv = found[0]
        rep["menu"] = f"{p} (version {mv})"
        if mv != __version__:
            rep["problems"].append(f"the menu copy is version {mv} and this one is {__version__}: python install.py")
        if not inside_resolve and private_copy(p):
            rep["warnings"].append(f"a packaged app's private storage holds a copy of {p}; if Resolve does not list "
                                   "DaVinci Yoink, start Resolve once, then run python install.py again")
    try:
        cmd = ytdlp_cmd(env)
        where = cmd[0]
        if cmd[1:2] == ["-m"]:                                  # yt-dlp as a module: locate the module itself
            r = subprocess.run([cmd[0], "-c", "import yt_dlp; print(yt_dlp.__file__)"], capture_output=True,
                               text=True, env=env, creationflags=NO_WINDOW)
            where = r.stdout.strip() or cmd[0]
        rep["yt-dlp"] = where
    except RuntimeError as e:
        rep["problems"].append(str(e))
    rep["ffmpeg"] = shutil.which("ffmpeg", path=env["PATH"])
    if not rep["ffmpeg"]:
        rep["problems"].append("ffmpeg not found: " + {"Windows": "winget install Gyan.FFmpeg",
                                                         "Darwin": "brew install ffmpeg"}.get(SYSTEM, "install ffmpeg"))
    rep["js"] = next((shutil.which(rt, path=env["PATH"]) for rt in ("deno", "node") if shutil.which(rt, path=env["PATH"])), None)
    if not inside_resolve:
        for name in ("yt-dlp", "ffmpeg"):
            if private_copy(rep[name]):
                rep["warnings"].append(f"a packaged app's private storage holds a copy of {name} ({rep[name]}); if "
                                       f"Resolve's view below misses it, reinstall with  {PIP_FIX}")
    return rep


def _doctor():
    """print what this Python finds, then ask Resolve's own Python (Resolve Studio, external scripting on)"""
    import tempfile, time
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # paths with any characters print when piped
    me = os.path.abspath(__file__)
    rep = check()
    print(f"DaVinci Yoink {rep['version']} (this shell, Python {rep['python']}: {rep['python_path']}"
          f"{', a virtual environment' if rep['venv'] else ''})")
    for k in ("yt-dlp", "ffmpeg", "js", "menu", "folder"):
        print(f"  {k:7} {rep[k] or 'MISSING'}")
    for w in rep["warnings"]:
        print("  warning: " + w)
    try:
        r = _scripting_module().scriptapp("Resolve")
    except Exception:
        r = None
    res = None
    if r is None:
        print("Resolve: not reachable (it needs Resolve Studio open with external scripting set to Local).")
    else:
        tmp = tempfile.gettempdir()
        out = os.path.join(tmp, "davinci_yoink_doctor.json")
        probe = os.path.join(tmp, "davinci_yoink_doctor.py")
        if os.path.exists(out):
            os.remove(out)
        with open(probe, "w", encoding="utf-8") as f:              # load this very file by path, write atomically
            f.write("import importlib.util, json, os\n"
                    f"spec = importlib.util.spec_from_file_location('davinci_yoink_probe', {me!r})\n"
                    "d = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(d)\n"
                    f"tmp = {out!r} + '.part'\n"
                    "json.dump(d.check(inside_resolve=True), open(tmp, 'w', encoding='utf-8'))\n"
                    f"os.replace(tmp, {out!r})\n")
        r.Fusion().RunScript(probe)
        for _ in range(75):
            if os.path.exists(out):
                try:
                    with open(out, encoding="utf-8") as fh:
                        res = json.load(fh)
                    break
                except ValueError:
                    pass
            time.sleep(0.2)
        for f in (probe, out, out + ".part"):                    # the probe only reads; leave nothing behind
            try:
                os.remove(f)
            except OSError:
                pass
        if res:
            print(f"Resolve's own Python {res['python']} ({res['python_path']}) sees:")
            for k in ("yt-dlp", "ffmpeg", "js", "menu"):
                print(f"  {k:7} {res[k] or 'MISSING'}")
            if os.path.normcase(res["python_path"]) != os.path.normcase(rep["python_path"]):
                print(f"note: Resolve runs a different Python than this shell; if anything is missing, run "
                      f"install.py with {res['python_path']}")
        else:
            print("Resolve: answered but did not run the probe (its Python could not load DaVinci Yoink).")
    if res is None:                                           # never certify without Resolve's own view
        print("PROBLEMS (this shell):\n  " + "\n  ".join(rep["problems"]) if rep["problems"] else
              "this shell finds everything.")
        print("NOT VERIFIED from Resolve's side: open Workspace > Scripts > DaVinci Yoink; its status line reads "
              "'ready' when everything is found.")
        sys.exit(2)
    problems = res["problems"]
    print("OK: ready to yoink" if not problems else "PROBLEMS:\n  " + "\n  ".join(problems))
    sys.exit(1 if problems else 0)


def ytdlp_python(cmd):
    """the Python that owns this yt-dlp, None for a standalone build (Homebrew, winget)"""
    if cmd[1:2] == ["-m"]:
        return cmd[0]
    here = os.path.dirname(os.path.realpath(cmd[0]))           # <python>/Scripts/yt-dlp.exe or <prefix>/bin/yt-dlp
    py = os.path.join(os.path.dirname(here), "python.exe") if SYSTEM == "Windows" else os.path.join(here, "python3")
    return py if os.path.isfile(py) else None


def ytdlp_env():
    """tool_env, plus: when that Python has its own yt-dlp, ignore a per-user copy. A forgotten per-user copy loads
    first and hides every update."""
    env = tool_env()
    py = ytdlp_python(ytdlp_cmd(env))
    if py and subprocess.run([py, "-s", "-c", "import yt_dlp"], capture_output=True, stdin=subprocess.DEVNULL, env=env,
                             creationflags=NO_WINDOW).returncode == 0:
        env["PYTHONNOUSERSITE"] = "1"
    return env


def update_ytdlp(env, status=print):
    """bring yt-dlp up to date with the Python that owns it; True when the version changed"""
    cmd = ytdlp_cmd(env)
    py = ytdlp_python(cmd)
    if not py:
        return False                                           # Homebrew, winget and the like update it themselves

    def version():
        return subprocess.run(cmd + ["--version"], capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env,
                              creationflags=NO_WINDOW).stdout.strip()
    before = version()
    status("updating yt-dlp ...")
    try:
        r = subprocess.run([py, "-s", "-m", "pip", "install", "--no-user", "-q", "-U", "yt-dlp[default]"],
                           capture_output=True, stdin=subprocess.DEVNULL, env=env, creationflags=NO_WINDOW, timeout=180)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and version() != before


def _time_tag(t):
    return re.sub(r"[^0-9.]+", ".", str(t))


def _fetch(url, quality, folder, env, status, start=None, end=None):
    """one yt-dlp run; returns (path, title)"""
    tag = "" if quality == "1080" else f" {quality}"            # each quality keeps its own file
    if start is not None or end is not None:                   # each part keeps its own file too
        tag += f" {_time_tag(start or 0)}-{_time_tag(end) if end is not None else 'end'}"
    cmd = ytdlp_cmd(env) + js_runtime(env) + [
        "--encoding", "utf-8", "--no-playlist", "-I", "1", "-f", FORMATS[quality],
        "-P", folder, "-o", f"%(title).90B [%(id)s]{tag}.%(ext)s",
        "--print", "after_move:%(filepath)j", "--print", "after_move:%(title)j",
        "--progress", "--newline", "--progress-template", "download:YOINK %(progress._percent_str)s"]
    if quality == "1080":
        cmd += ["-S", "res:1080"]                              # the SMALLER side capped: vertical videos stay sharp
    cmd += ["-x", "--audio-format", "wav"] if quality == "audio" else ["--merge-output-format", "mp4"]
    if start is not None or end is not None:
        cmd += ["--download-sections", f"*{start or 0}-{end if end is not None else 'inf'}", "--force-keyframes-at-cuts"]
    cmd += ["--", url]
    status("downloading ...")
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8",
                         errors="replace", env=env, creationflags=NO_WINDOW)
    lines, printed = [], []
    for line in p.stdout:
        line = line.rstrip()
        lines.append(line)
        if line.startswith("YOINK"):
            status("downloading " + line[5:].strip())
        elif line.startswith('"'):
            try:
                printed.append(json.loads(line))
            except ValueError:
                pass
    p.wait()
    path = next((x for x in printed if isinstance(x, str) and os.path.isfile(x)), None)
    if p.returncode != 0 or not path:
        tail = [l for l in lines if l.startswith("ERROR")][-2:] or [l for l in lines if not l.startswith("YOINK")][-4:]
        raise RuntimeError("yt-dlp failed: " + " | ".join(tail))
    title = next((x for x in printed if isinstance(x, str) and x != path), os.path.basename(path))
    return path, title


def download(url, quality="1080", folder=None, status=print, start=None, end=None):
    """download one link; returns (path, title). start / end (seconds or 1:20 style) keep only that part.
    Sites change often and an old yt-dlp is the usual reason a link stops working, so a failure updates it once and
    tries again."""
    quality = quality if quality in FORMATS else "1080"
    folder = folder or out_dir()
    os.makedirs(folder, exist_ok=True)
    env = ytdlp_env()
    if not shutil.which("ffmpeg", path=env["PATH"]):
        raise RuntimeError("ffmpeg not found: install it and put it on your PATH")
    try:
        path, title = _fetch(url, quality, folder, env, status, start, end)
    except RuntimeError as e:
        passing = "403" in str(e) or "ffmpeg exited" in str(e)  # YouTube refuses a stream now and then
        if not update_ytdlp(env, status) and not passing:
            raise
        status("trying again ...")
        path, title = _fetch(url, quality, folder, env, status, start, end)
    if SYSTEM == "Linux" and quality != "audio":               # Resolve on Linux does not decode AAC
        mov = os.path.splitext(path)[0] + ".mov"
        if not os.path.exists(mov):
            status("converting the audio to PCM for Resolve on Linux ...")
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", path, "-c:v", "copy",
                            "-c:a", "pcm_s16le", mov], check=True, env=env)
        path = mov
    log = os.path.join(folder, "yoink_log.csv")
    new = not os.path.exists(log)
    with open(log, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "url", "title", "file", "quality"])
        w.writerow([datetime.datetime.now().isoformat(timespec="seconds"), url, title, path, quality])
    return path, title


def _frames(tc, fps, drop=False):
    """timecode -> absolute frame count; drop-frame timecodes (29.97 / 59.94 DF) use the drop-frame formula"""
    h, m, s, f = (int(x) for x in re.split(r"[:;.]", tc))
    r = int(round(fps))
    if drop or ";" in tc:
        d = 2 * (r // 30)                                      # frames dropped per minute: 2 at 29.97, 4 at 59.94
        total_min = 60 * h + m
        return ((h * 3600 + m * 60 + s) * r + f) - d * (total_min - total_min // 10)
    return ((h * 60 + m) * 60 + s) * r + f


def _num(x, default):
    try:
        return float(str(x).split()[0])
    except (ValueError, IndexError):
        return default


def place(resolve, path, to_timeline=True, status=print):
    """import into the Yoinked bin and drop on the current timeline at the playhead"""
    project = resolve.GetProjectManager().GetCurrentProject()
    mp = project.GetMediaPool()
    root = mp.GetRootFolder()
    prev_folder = mp.GetCurrentFolder()
    folder = next((f for f in root.GetSubFolderList() if f.GetName() == BIN), None) or mp.AddSubFolder(root, BIN)
    mp.SetCurrentFolder(folder)
    try:
        norm = os.path.normcase(os.path.abspath(path))
        item = next((c for c in (folder.GetClipList() or [])
                     if os.path.normcase(os.path.abspath(c.GetClipProperty("File Path") or "")) == norm), None)
        if item is None:
            items = mp.ImportMedia([path]) or []
            if not items:
                raise RuntimeError(f"Resolve could not import {path}")
            item = items[0]
    finally:
        if prev_folder:
            mp.SetCurrentFolder(prev_folder)
    tl = project.GetCurrentTimeline()
    if not to_timeline or tl is None:
        status("in the Yoinked bin" + ("" if tl else " (no timeline open)"))
        return item, []
    fps = _num(tl.GetSetting("timelineFrameRate"), 24.0)
    drop = str(tl.GetSetting("timelineDropFrameTimecode")) == "1"
    ph = _frames(tl.GetCurrentTimecode(), fps, drop)
    cfps = _num(item.GetClipProperty("FPS"), fps)
    nfr = int(_num(item.GetClipProperty("Frames"), 0))
    dur = int(round(nfr * fps / cfps)) if nfr else int(fps * 10)

    def free_track(kind):
        for n in range(1, (tl.GetTrackCount(kind) or 0) + 1):
            if tl.GetIsTrackLocked(kind, n):
                continue
            if not any(it.GetStart() < ph + dur and it.GetEnd() > ph for it in (tl.GetItemListInTrack(kind, n) or [])):
                return n
        ok = tl.AddTrack(kind) if kind == "video" else tl.AddTrack("audio", "stereo")
        if not ok:
            raise RuntimeError(f"could not add a {kind} track")
        return tl.GetTrackCount(kind)

    is_audio = item.GetClipProperty("Type") == "Audio"
    has_audio = is_audio or item.GetClipProperty("Audio Ch") not in (None, "", "0")
    placed, where = [], []
    # picture and sound are laid separately (a single append drops the sound when the matching audio track is
    # missing), each on the first free unlocked track at the playhead, then linked. endFrame is exclusive.
    for kind, mtype in (([] if is_audio else [("video", 1)]) + ([("audio", 2)] if has_audio else [])):
        n = free_track(kind)
        info = {"mediaPoolItem": item, "trackIndex": n, "recordFrame": ph, "mediaType": mtype}
        if nfr:
            info.update({"startFrame": 0, "endFrame": nfr})
        got = mp.AppendToTimeline([info])
        if not got:
            if placed:
                tl.DeleteClips(placed, False)                    # never leave half a clip behind
            raise RuntimeError(f"AppendToTimeline refused the {kind}")
        placed += got
        where.append(f"{kind[0].upper()}{n}")
    if len(placed) > 1:
        tl.SetClipsLinked(placed, True)
    status(f"on the timeline at the playhead: {' + '.join(where)}")
    return item, placed


def gui(resolve, fu, bmd):
    problems = [p for p in check(inside_resolve=True)["problems"] if "Scripts menu" not in p]   # it is running
    first = f"ready  ({out_dir()})" if not problems else "not ready: " + "  |  ".join(problems)
    ui = fu.UIManager
    disp = bmd.UIDispatcher(ui)
    win = disp.AddWindow({"ID": "Yoink", "WindowTitle": "DaVinci Yoink", "Geometry": [300, 300, 600, 170]},
                         ui.VGroup([
                             ui.HGroup([ui.Label({"Text": "URL", "Weight": 0}),
                                        ui.LineEdit({"ID": "Url", "PlaceholderText": "paste a video link"})]),
                             ui.HGroup([ui.ComboBox({"ID": "Quality"}),
                                        ui.CheckBox({"ID": "Tl", "Text": "Drop on the timeline at the playhead",
                                                     "Checked": True}),
                                        ui.Button({"ID": "Go", "Text": "Yoink", "Weight": 0})]),
                             ui.Label({"ID": "Status", "Text": first, "WordWrap": True}),
                         ]))
    it = win.GetItems()
    for q in ("1080p H.264 (plays everywhere)", "Best quality (often 4K VP9/AV1)", "Audio only (WAV)"):
        it["Quality"].AddItem(q)

    def status(s):
        it["Status"].Text = s

    def go(ev):
        url = it["Url"].Text.strip()
        if not url:
            status("paste a link first")
            return
        q = ("1080", "best", "audio")[it["Quality"].CurrentIndex]
        try:
            path, title = download(url, q, status=status)
            place(resolve, path, bool(it["Tl"].Checked), status=status)
            status(f"yoinked: {title}")
            it["Url"].Text = ""
        except Exception as e:
            status(f"failed: {e}")

    win.On.Go.Clicked = go
    win.On.Url.ReturnPressed = go
    win.On.Yoink.Close = lambda ev: disp.ExitLoop()
    win.Show()
    disp.RunLoop()
    win.Hide()


def _scripting_module():
    """import DaVinciResolveScript for external scripting (RESOLVE_SCRIPT_API, else the standard install location)"""
    paths = {
        "Windows": os.path.join(os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "Blackmagic Design",
                                "DaVinci Resolve", "Support", "Developer", "Scripting"),
        "Darwin": "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting",
        "Linux": "/opt/resolve/Developer/Scripting",
    }
    base = os.environ.get("RESOLVE_SCRIPT_API", paths.get(SYSTEM, ""))
    sys.path.append(os.path.join(base, "Modules"))
    import DaVinciResolveScript
    return DaVinciResolveScript


def send_to_resolve(path, to_timeline=True, timeout=60):
    """place() in a child process with a time limit; returns (ok, message). Resolve can stay half alive after it is
    closed: it still answers scripts, but an import then waits forever, so the wait has to be bounded from outside."""
    cmd = [sys.executable, os.path.abspath(__file__), "_place", path] + ([] if to_timeline else ["--no-timeline"])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, timeout=timeout, creationflags=NO_WINDOW,
                           env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    except subprocess.TimeoutExpired:
        return False, ("Resolve did not answer. Quit Resolve, make sure no Resolve process is left running, "
                       "open it again and retry. The file is saved.")
    lines = [l for l in (r.stdout + "\n" + r.stderr).splitlines() if l.strip()]
    return r.returncode == 0, lines[-1] if lines else "Resolve gave no answer"


def _place_main(argv):
    try:
        r = _scripting_module().scriptapp("Resolve")
    except Exception:
        r = None
    if r is None:
        sys.exit("Resolve is not answering: start Resolve Studio and set Preferences > System > General > "
                 "External scripting using: Local")
    try:
        place(r, argv[0], "--no-timeline" not in argv)
    except Exception as e:
        sys.exit(f"Resolve could not take the clip: {e}")


def info(url):
    """what a link holds, without downloading it"""
    env = ytdlp_env()
    r = subprocess.run(ytdlp_cmd(env) + js_runtime(env) + ["--encoding", "utf-8", "--no-warnings", "--no-playlist",
                       "-I", "1", "-J", "--", url], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", stdin=subprocess.DEVNULL, env=env, creationflags=NO_WINDOW)
    try:
        d = json.loads(r.stdout)
    except ValueError:
        d = None
    if r.returncode != 0 or not d:
        raise RuntimeError("yt-dlp failed: " + " | ".join(r.stderr.strip().splitlines()[-2:]))
    if d.get("entries"):
        d = d["entries"][0]
    sizes = {(f["width"], f["height"]) for f in d.get("formats") or [] if f.get("width") and f.get("height")
             and f.get("vcodec") != "none"}
    return {"url": url, "title": d.get("title"), "channel": d.get("channel") or d.get("uploader"),
            "seconds": d.get("duration"), "upload_date": d.get("upload_date"),
            "sizes": [f"{w}x{h}" for w, h in sorted(sizes, key=lambda x: -x[0] * x[1])]}


def _cli(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="yoink", description="Download a video link. Resolve is not needed.")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("get", help="download one or more links")
    g.add_argument("urls", nargs="+", metavar="URL")
    g.add_argument("--quality", choices=sorted(FORMATS), default="1080")
    g.add_argument("--start", help="keep only the part from here (seconds or 1:20)")
    g.add_argument("--end", help="keep only the part up to here")
    g.add_argument("--folder", help=f"save here (default: {out_dir()})".replace("%", "%%"))
    g.add_argument("--json", action="store_true", help="one JSON object per link on stdout, progress on stderr")
    g.add_argument("--resolve", action="store_true", help="also put it in the open Resolve project, at the playhead")
    g.add_argument("--no-timeline", action="store_true", help="with --resolve: only the Yoinked bin")
    i = sub.add_parser("info", help="title, length and sizes; downloads nothing")
    i.add_argument("urls", nargs="+", metavar="URL")
    i.add_argument("--json", action="store_true")
    sub.add_parser("check", help="is everything it needs installed?")
    sub.add_parser("window", help="open the desktop window")
    a = ap.parse_args(argv)
    if a.cmd == "window":
        return window()
    if a.cmd == "check":
        rep = check()
        for k in ("yt-dlp", "ffmpeg", "js", "folder"):
            print(f"  {k:7} {rep[k] or 'MISSING'}")
        probs = [p for p in rep["problems"] if "menu" not in p]     # the Resolve menu copy is not needed here
        print("OK: ready to yoink (Resolve not needed)" if not probs else "PROBLEMS:\n  " + "\n  ".join(probs))
        sys.exit(1 if probs else 0)
    failed = 0
    for url in a.urls:
        url = url.strip().strip("\"'")
        try:
            if a.cmd == "info":
                res = dict(info(url), ok=True)
                text = "\n".join(f"{k}: {', '.join(v) if isinstance(v, list) else v}" for k, v in res.items())
            else:
                note = (lambda m: None) if a.json else (lambda m: print(m, file=sys.stderr, flush=True))
                path, title = download(url, a.quality, a.folder and os.path.abspath(os.path.expanduser(a.folder)),
                                       note, a.start, a.end)
                res = {"ok": True, "url": url, "title": title, "file": path, "bytes": os.path.getsize(path),
                       "quality": a.quality}
                text = path
                if a.resolve:
                    ok, msg = send_to_resolve(path, not a.no_timeline)
                    res["resolve"] = {"ok": ok, "message": msg}
                    text += "\nResolve: " + msg
                    failed += not ok
        except Exception as e:
            failed += 1
            res, text = {"ok": False, "url": url, "error": str(e)}, f"failed: {url}: {e}"
        print(json.dumps(res, ensure_ascii=False) if a.json else text, flush=True)
    sys.exit(1 if failed else 0)


def window(resolve=None):
    """the window. On the desktop it needs no Resolve; opened from Resolve's Scripts menu it gets the resolve object,
    places clips in the open project, and closes itself when Resolve goes away.
    It is Tk on purpose: with a window made by Resolve's own UIManager open, Resolve 21.2.2 never finishes quitting."""
    import queue, threading, tkinter as tk
    from tkinter import ttk
    root = tk.Tk()
    root.title("DaVinci Yoink" if resolve else "Yoink")
    root.minsize(560, 0)
    root.columnconfigure(0, weight=1)
    f = ttk.Frame(root, padding=14)
    f.grid(sticky="nsew")
    f.columnconfigure(1, weight=1)
    url, msg = tk.StringVar(), tk.StringVar()
    send = tk.BooleanVar(value=bool(resolve))
    ttk.Label(f, text="Link").grid(row=0, column=0, padx=(0, 8))
    box = ttk.Entry(f, textvariable=url)
    box.grid(row=0, column=1, columnspan=3, sticky="ew")
    labels = {"1080p (plays everywhere)": "1080", "Best quality (often 4K)": "best", "Audio only (WAV)": "audio"}
    q = ttk.Combobox(f, values=list(labels), state="readonly", width=26)
    q.current(0)
    q.grid(row=1, column=0, columnspan=2, sticky="w", pady=10)
    ttk.Checkbutton(f, text="Drop on the timeline" if resolve else "Also send to Resolve", variable=send).grid(row=1, column=2, padx=10)
    go = ttk.Button(f, text="Yoink")
    go.grid(row=1, column=3)
    bar = ttk.Progressbar(f, maximum=100)
    bar.grid(row=2, column=0, columnspan=4, sticky="ew")
    ttk.Label(f, textvariable=msg, wraplength=520).grid(row=3, column=0, columnspan=3, sticky="w", pady=(10, 0))
    last, events = [None], queue.Queue()                       # the worker thread never touches the widgets

    def show():
        target = last[0] if last[0] and os.path.exists(last[0]) else None
        os.makedirs(out_dir(), exist_ok=True)
        if SYSTEM == "Windows":
            subprocess.Popen(f'explorer /select,"{target}"' if target else f'explorer "{out_dir()}"')
        elif SYSTEM == "Darwin":
            subprocess.Popen(["open", "-R", target] if target else ["open", out_dir()])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(target) if target else out_dir()])
    ttk.Button(f, text="Show file", command=show).grid(row=3, column=3, pady=(10, 0))

    def work(link, quality, to_resolve):
        try:
            path, title = download(link, quality, status=lambda s: events.put(("status", s)))
            last[0] = path
            text = f"saved: {title}"
            if resolve:                                        # the resolve object stays on the main thread
                events.put(("place", (path, title, to_resolve)))
                return
            if to_resolve:
                events.put(("status", "sending to Resolve ..."))
                text += "\nResolve: " + send_to_resolve(path)[1]
            events.put(("done", text))
        except Exception as e:
            events.put(("failed", f"failed: {e}"))

    def start(_=None):
        link = url.get().strip().strip("\"'")
        if str(go["state"]) == "disabled":
            return
        if not link:
            msg.set("paste a link first")
            return
        go["state"] = "disabled"
        bar["value"] = 0
        threading.Thread(target=work, args=(link, labels[q.get()], send.get()), daemon=True).start()

    def poll():
        while not events.empty():
            kind, text = events.get()
            if kind == "place":
                path, title, on_timeline = text
                said = []
                try:
                    place(resolve, path, on_timeline, status=said.append)
                    kind, text = "done", f"yoinked: {title}\n" + (said[-1] if said else "")
                except Exception as e:
                    kind, text = "failed", f"saved, but Resolve could not take it: {e}"
            msg.set(text)
            pct = re.search(r"([\d.]+)%", text) if kind == "status" else None
            if pct:
                bar["value"] = float(pct.group(1))
            if kind != "status":
                go["state"] = "normal"
                bar["value"] = 100 if kind == "done" else 0
                if kind == "done":
                    url.set("")
        root.after(100, poll)

    def watch():
        """leave when Resolve does"""
        try:
            there = resolve.GetProductName()
        except Exception:
            there = None
        if there:
            root.after(2000, watch)
        else:
            root.destroy()
    if resolve:
        root.attributes("-topmost", True)                      # Resolve would cover it at the first click
        root.after(2000, watch)
    go["command"] = start
    box.bind("<Return>", start)
    probs = [p for p in check()["problems"] if "menu" not in p]
    msg.set("not ready: " + "  |  ".join(probs) if probs else f"ready  ({out_dir()})")
    box.focus()
    poll()
    root.mainloop()


def _headless(argv):
    import argparse
    ap = argparse.ArgumentParser(prog="davinci_yoink.py")
    ap.add_argument("--headless", required=True, metavar="URL")
    ap.add_argument("--quality", choices=sorted(FORMATS), default="1080")
    ap.add_argument("--no-timeline", action="store_true")
    a = ap.parse_args(argv)
    _cli(["get", a.headless, "--quality", a.quality, "--resolve"] + (["--no-timeline"] if a.no_timeline else []))


def _main(argv):
    for stream in (sys.stdout, sys.stderr):                    # None under pythonw
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if "--doctor" in argv:
        _doctor()
    elif "--headless" in argv:
        _headless(argv)
    elif not argv:
        window()
    elif argv[0] == "_place":
        _place_main(argv[1:])
    else:
        _cli(["get"] + argv if re.match(r"https?://", argv[0]) else argv)


if "resolve" in globals() and ("fu" in globals() or "fusion" in globals()):
    try:
        if SYSTEM == "Darwin":                                 # Tk needs a real app process there
            raise ImportError
        import tkinter  # noqa: F401
    except ImportError:
        gui(resolve, globals().get("fu") or globals().get("fusion"), bmd)  # noqa: F821  (Resolve's script globals)
    else:
        window(resolve)  # noqa: F821
elif __name__ == "__main__":
    _main(sys.argv[1:])
