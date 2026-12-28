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

__version__ = "1.3.0"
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
        print("NOT VERIFIED from Resolve's side: open Workspace > Scripts > DaVinci Yoink; its window names "
              "anything that is missing.")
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


class _Whole:
    """picture and sound come as two downloads that each count to 100%; this counts them as one"""

    def __init__(self):
        self.parts, self.known, self.seen = [1.0], [], []

    def sizes(self, data):
        exact, near = (d if isinstance(d, list) else [] for d in data)
        n = max(len(exact), len(near))
        got = [next((l[i] for l in (exact, near) if len(l) == n and l[i]), None) for i in range(n)]
        if n and all(got):
            self.known, self.parts = got, [g / sum(got) for g in got]
        elif n > 1:                                            # sizes unknown: the picture is nearly all of it
            self.parts = [.9] + [.1 / (n - 1)] * (n - 1)

    def at(self, pct, have="", speed="", eta="", fmt=""):
        """{part done 0..1, bytes so far, bytes in all, seconds left}; None when yt-dlp has no numbers"""
        if fmt not in self.seen:
            self.seen.append(fmt)
        i = min(len(self.seen), len(self.parts)) - 1
        try:
            part = sum(self.parts[:i]) + self.parts[i] * float(pct.strip().rstrip("%")) / 100
        except ValueError:
            return None
        num = lambda v: float(v) if re.fullmatch(r"[\d.]+", v) else None
        have, speed, eta, total = num(have), num(speed), num(eta), sum(self.known) or None
        have = have + sum(self.known[:i]) if total and have is not None else None
        left = max(0, total - have) / speed if have is not None and speed else eta if len(self.parts) == 1 else None
        return {"part": min(part, 1.0), "have": have, "total": total if have is not None else None, "left": left}


def _fetch(url, quality, folder, env, status, start=None, end=None, job=None):
    """one yt-dlp run; returns (path, title). job: the window's view of it (title, progress of the whole, stop)"""
    tag = "" if quality == "1080" else f" {quality}"            # each quality keeps its own file
    if start is not None or end is not None:                   # each part keeps its own file too
        tag += f" {_time_tag(start or 0)}-{_time_tag(end) if end is not None else 'end'}"
    cmd = ytdlp_cmd(env) + js_runtime(env) + [
        "--encoding", "utf-8", "--no-playlist", "-I", "1", "-f", FORMATS[quality],
        "-P", folder, "-o", f"%(title).90B [%(id)s]{tag}.%(ext)s",
        "--print", "after_move:%(filepath)j", "--print", "after_move:%(title)j",
        "--progress", "--newline", "--progress-template", "download:YOINK %(progress._percent_str)s"
        "|%(progress.downloaded_bytes)s|%(progress.speed)s|%(progress.eta)s|%(info.format_id)s",
        "--print", "before_dl:YOINKTITLE %(title)j",
        "--print", "before_dl:YOINKSIZES [%(requested_formats.:.filesize)j,%(requested_formats.:.filesize_approx)j]"]
    if quality == "1080":
        cmd += ["-S", "res:1080"]                              # the SMALLER side capped: vertical videos stay sharp
    cmd += ["-x", "--audio-format", "wav"] if quality == "audio" else ["--merge-output-format", "mp4"]
    if start is not None or end is not None:
        cmd += ["--download-sections", f"*{start or 0}-{end if end is not None else 'inf'}", "--force-keyframes-at-cuts"]
    cmd += ["--", url]
    status("downloading ...")
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8",
                         errors="replace", env=env, creationflags=NO_WINDOW, start_new_session=bool(job))
    if job:
        job.started(p)
    lines, printed, whole = [], [], _Whole()
    for line in p.stdout:
        line = line.rstrip()
        lines.append(line)
        if line.startswith(("YOINKTITLE ", "YOINKSIZES ")):
            try:
                data = json.loads(line[11:])
            except ValueError:
                continue
            if line.startswith("YOINKSIZES"):
                whole.sizes(data)
            elif job and isinstance(data, str):
                job.tell("title", data)
        elif line.startswith("YOINK"):
            pct, *more = line[5:].strip().split("|")
            status("downloading " + pct.strip())
            if job:
                now = whole.at(pct, *more)
                if now:
                    job.tell("progress", now)
        elif line.startswith('"'):
            try:
                printed.append(json.loads(line))
            except ValueError:
                pass
    p.wait()
    if job and job.stopped:
        raise _Stopped()
    path = next((x for x in printed if isinstance(x, str) and os.path.isfile(x)), None)
    if p.returncode != 0 or not path:
        tail = [l for l in lines if l.startswith("ERROR")][-2:] or [l for l in lines if not l.startswith("YOINK")][-4:]
        raise RuntimeError("yt-dlp failed: " + " | ".join(tail))
    title = next((x for x in printed if isinstance(x, str) and x != path), os.path.basename(path))
    return path, title


def download(url, quality="1080", folder=None, status=print, start=None, end=None, job=None):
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
        path, title = _fetch(url, quality, folder, env, status, start, end, job)
    except RuntimeError as e:
        passing = "403" in str(e) or "ffmpeg exited" in str(e)  # YouTube refuses a stream now and then
        if not update_ytdlp(env, status) and not passing:
            raise
        status("trying again ...")
        path, title = _fetch(url, quality, folder, env, status, start, end, job)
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


# ---- the window's pictures: small PNGs made here, because Tk draws jagged corners and the tool stays one file ----

def _png(w, h, rows):
    import struct, zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(b"\0" + r for r in rows), 6)) + chunk(b"IEND", b""))


def _rgb(c):
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))


def _mix(layers):
    """[(coverage, "#rrggbb" or None for clear)] -> one RGBA pixel"""
    a = sum(k for k, c in layers if c)
    if a <= 0:
        return b"\0\0\0\0"
    parts = [(k, _rgb(c)) for k, c in layers if c and k > 0]
    return bytes([int(sum(k * c[i] for k, c in parts) / a + .5) for i in range(3)] + [int(min(a, 1) * 255 + .5)])


def _round_rect(w, h, r, fill=None, line=None, lw=0, outside=None):
    """a rounded rectangle with smooth corners; a colour left out is clear, so it can also be a frame over a picture"""
    r = min(r, w // 2, h // 2)

    def px(x, y):
        dx, dy = r - x - .5, r - y - .5
        d = (dx * dx + dy * dy) ** .5 if dx > 0 and dy > 0 else max(dx, dy)
        out, inn = (min(1, max(0, e - d + .5)) for e in (r, r - lw))
        return _mix([(inn, fill), (out - inn, line), (1 - out, outside)])

    def row(y):
        left = [px(x, y) for x in range(r)]
        return b"".join(left) + px(r, y) * (w - 2 * r) + b"".join(reversed(left))
    top, mid = [row(y) for y in range(r)], row(r)
    return _png(w, h, top + [mid] * (h - 2 * r) + top[::-1])


def _strokes(n, lines, color, width):
    """a small line icon; lines are (x0, y0, x1, y1) in parts of the size"""
    def dist(x, y, l):
        x0, y0, x1, y1 = (v * n for v in l)
        ux, uy = x1 - x0, y1 - y0
        t = min(1, max(0, ((x - x0) * ux + (y - y0) * uy) / (ux * ux + uy * uy)))
        return ((x - x0 - t * ux) ** 2 + (y - y0 - t * uy) ** 2) ** .5
    return _png(n, n, [b"".join(_mix([(min(1, max(0, width / 2 + .5 - min(dist(x + .5, y + .5, l) for l in lines))), color)])
                                for x in range(n)) for y in range(n)])


INK = {"bg": "#000000", "field": "#121212", "raised": "#1c1c1c", "hover": "#292929", "fill": "#303030",
       "line": "#2c2c2c", "edge": "#6b6b6b", "text": "#f2f2f0", "second": "#b0b0ad", "muted": "#8c8c89",
       "mark": "#ffe04a"}                                       # one accent: the playhead, grease-pencil yellow


def _icon(n):
    """the app icon: a clip with the playhead on it"""
    u = n / 16
    boxes = [((2, 5, 14, 11), INK["text"]), ((8, 1, 12, 15), INK["bg"]), ((9, 2, 11, 14), INK["mark"])]
    tile = 3 * u

    def px(x, y):
        c = _rgb(INK["bg"])
        for (x0, y0, x1, y1), color in boxes:
            k = (max(0, min(x + 1, x1 * u) - max(x, x0 * u)) * max(0, min(y + 1, y1 * u) - max(y, y0 * u)))
            c = tuple(a + (b - a) * k for a, b in zip(c, _rgb(color)))
        dx, dy = tile - min(x + .5, n - x - .5), tile - min(y + .5, n - y - .5)
        d = (dx * dx + dy * dy) ** .5 if dx > 0 and dy > 0 else max(dx, dy)
        return bytes([int(v + .5) for v in c] + [int(min(1, max(0, tile - d + .5)) * 255 + .5)])
    return _png(n, n, [b"".join(px(x, y) for x in range(n)) for y in range(n)])


def icon_file():
    """the same icon as .ico data, for the desktop shortcut that install.py makes"""
    import struct
    sizes = (16, 24, 32, 48, 256)
    pics, at, head = [_icon(n) for n in sizes], 6 + 16 * len(sizes), struct.pack("<HHH", 0, 1, len(sizes))
    for n, p in zip(sizes, pics):
        head += struct.pack("<BBBBHHII", n % 256, n % 256, 0, 0, 1, 32, len(p), at)
        at += len(p)
    return head + b"".join(pics)


# ---- what the window says and shows ----

def find_link(text):
    """the first link in a text (share buttons often copy a sentence around it), else None"""
    text = (text or "").strip().strip("\"'<>")
    m = re.search(r"https?://[^\s\"'<>]+", text)
    if m:
        return m.group(0)
    return "https://" + text if re.fullmatch(r"(?:[\w-]+\.)+[a-zA-Z]{2,}(?:/\S*)?", text) else None


def plain_error(text):
    """yt-dlp's words -> (what happened, what to do), in plain words"""
    t = str(text)
    if "yt-dlp not found" in t:
        return "yt-dlp is missing", "It does the downloading. Install it with:  " + PIP_FIX
    if "ffmpeg not found" in t:
        fix = {"Windows": "winget install Gyan.FFmpeg", "Darwin": "brew install ffmpeg"}.get(SYSTEM)
        return "ffmpeg is missing", ("It joins picture and sound. Install it" +
                                     (" with:  " + fix if fix else " with your package manager."))
    for pattern, head, fix in (
            (r"getaddrinfo|resolve host|name resolution|Network is unreachable|Connection (refused|reset|aborted)|timed out|"
             r"WinError 100\d\d", "No connection", "Check your internet, then try again."),
            (r"not a bot|HTTP Error 429|Too Many Requests", "The site wants a break",
             "It is limiting downloads from your connection. Try again in a while."),
            (r"available in your country|geo.?restrict|in your location", "Blocked in your country",
             "The site does not show this video where you are."),
            (r"begin in|Premieres in|not started|is upcoming", "It has not started yet", "Try again after it has aired."),
            (r"\bDRM\b", "This video is locked", "The site protects it against downloads."),
            (r"[Pp]rivate|log.?in|[Ss]ign in|members.only|authenticat|cookies|age.restrict|confirm your age",
             "This video needs a sign-in", "Yoink can get public videos only."),
            (r"Unsupported URL|[Nn]o video|no media|There is no video|Unable to extract", "No video found there",
             "Open the video's own page, copy that link and try again."),
            (r"[Uu]navailable|removed|deleted|HTTP Error 4(04|10)|does not exist|not exist|Incomplete YouTube ID|terminated",
             "This video is gone", "It was removed, or the link has a piece missing."),
            (r"No space left|not enough space|Errno 28", "The disk is full", "Make some room, then try again."),
            (r"Permission denied|Errno 13|Access is denied", "Could not save the file",
             "The file may be open in another program, or the folder is read only."),
            (r"HTTP Error (403|5\d\d)", "The site said no", "This often passes. Try again in a minute."),
            (r"is not a valid URL", "That is not a link", "Copy the address of the video's page and paste it here.")):
        if re.search(pattern, t):
            return head, fix
    said = re.sub(r"^(yt-dlp failed: )?(ERROR: )?(\[[^\]]+\] )?", "", t.split(" | ")[0]).strip()
    return "The download did not work", (said[:180] + ("..." if len(said) > 180 else "")) or "No reason was given."


def _clock(sec):
    m, s = divmod(int(round(sec)), 60)
    return f"{m // 60}:{m % 60:02}:{s:02}" if m >= 60 else f"{m}:{s:02}"


def _megabytes(n):
    return f"{n / 1e9:.1f} GB" if n >= 1e9 else f"{n / 1e6:.0f} MB" if n >= 1e7 else f"{max(n, 1e5) / 1e6:.1f} MB"


def probe(path, env):
    """(seconds, width, height) as ffmpeg reads the file; zeros where it has none"""
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-i", path], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, env=env, creationflags=NO_WINDOW,
                       executable=shutil.which("ffmpeg", path=env["PATH"]))
    d = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    v = re.search(r"Video: .*?\b(\d{2,5})x(\d{2,5})\b(.*)", r.stderr)
    sec = int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3)) if d else 0
    w, h = (int(v.group(1)), int(v.group(2))) if v and "attached pic" not in v.group(3) else (0, 0)
    turned = re.search(r"rotation of -?90", r.stderr)
    return (sec, h, w) if turned else (sec, w, h)


def filmstrip(path, w, h, seen, env, wanted):
    """yield (x, PNG) pieces that fill w x h with the file's own frames, or with its waveform when it is only sound"""
    sec, vw, vh = seen
    ff = shutil.which("ffmpeg", path=env["PATH"])

    def run(args):
        return subprocess.run([ff, "-nostdin", "-loglevel", "error"] + args + ["-f", "image2pipe", "-c:v", "png", "-"],
                              capture_output=True, stdin=subprocess.DEVNULL, env=env, creationflags=NO_WINDOW,
                              timeout=60).stdout
    if not vw:
        yield 0, run(["-i", path, "-filter_complex", f"aformat=channel_layouts=mono,showwavespic=s={w}x{h}:"
                      f"colors={INK['second']}:scale=sqrt", "-frames:v", "1"])
        return
    n = max(1, min(16, round(w / max(h * vw / vh, h * .6))))
    for i in range(n):
        if not wanted():
            return
        x0, x1 = round(i * w / n), round((i + 1) * w / n)
        yield x0, run(["-ss", f"{sec * (i + .5) / n:.2f}", "-i", path, "-frames:v", "1", "-vf",
                       f"scale={x1 - x0}:{h}:force_original_aspect_ratio=increase,crop={x1 - x0}:{h}"])


class _Stopped(Exception):
    """the person pressed Stop"""


class _Job:
    """one download as the window follows it: what it reports, and a way to stop it"""

    def __init__(self, tell):
        self.tell, self.proc, self.stopped = tell, None, False

    def started(self, proc):
        self.proc = proc
        if self.stopped:                                       # Stop was pressed just before it began
            self.stop()

    def stop(self):
        self.stopped = True
        p = self.proc
        if not p or p.poll() is not None:
            return
        try:                                                   # yt-dlp starts ffmpeg, so end the whole family
            if SYSTEM == "Windows":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True,
                               stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
            else:
                import signal
                os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            p.kill()


class _Window:
    """The window. One idea carries it: the link turns into a clip. The caret in the link field is the playhead, it
    crosses the field as the download runs, and the field then shows the video's own frames.
    States: idle, work, done, failed. The worker threads never touch a widget; they put events in a queue."""
    QUALITY = (("1080", "1080p", "H.264 at 1080p, plays everywhere"),
               ("best", "Best", "The largest the site has, often 4K"),
               ("audio", "Sound only", "A WAV file, no picture"))

    def __init__(self, resolve=None):
        import queue, tkinter as tk
        self.tk, self.resolve, self.events = tk, resolve, queue.Queue()
        self._sharp()
        self.root = root = tk.Tk(className="Yoink")
        root.withdraw()                                        # shown once it is drawn: no white flash
        self.name = "DaVinci Yoink" if resolve else "Yoink"
        root.title(self.name)
        root.configure(bg=INK["bg"])
        self.url, self.quality, self.send = tk.StringVar(), 0, bool(resolve)
        self.dir = out_dir()
        self.state, self.job, self.path, self.title, self.raw = "idle", None, None, "", ""
        self.head = self.note = ""
        self.offered, self.goal, self.shown, self.blink = None, 0.0, 0.0, 0
        self.frames, self.seen, self.strip_run, self.strip_width, self.page = [], None, 0, 0, None
        self._icons = [self._pic(_icon(n)) for n in (48, 32, 16)]
        try:
            root.iconphoto(True, *self._icons)
        except tk.TclError:
            pass
        self.dpi = self._dpi()
        self._build()
        self._place_on_screen()
        self.url.trace_add("write", lambda *a: self._typed())
        root.bind("<<Paste>>", self._paste)
        root.bind("<Escape>", self._escape)
        root.bind("<FocusIn>", lambda e: self._offer())
        root.bind("<Configure>", self._resized)
        root.protocol("WM_DELETE_WINDOW", self._close)
        self._go_idle()
        self._offer()
        root.update_idletasks()
        self._dark_title_bar()
        root.deiconify()
        root.lift()
        root.focus_force()
        self.entry.focus_set()
        if resolve:
            root.attributes("-topmost", True)                  # Resolve would cover it at the first click
            root.after(2000, self._watch)
        self._thread(self._check)
        self._poll()
        self._tick()

    # -- the system around it --

    def _sharp(self):
        """draw at the screen's real pixels on Windows, and give the taskbar our own icon"""
        if SYSTEM != "Windows":
            return
        import ctypes
        per_monitor = ctypes.c_void_p(-4)
        for act in (lambda: ctypes.windll.user32.SetProcessDpiAwarenessContext(per_monitor),
                    lambda: ctypes.windll.user32.SetThreadDpiAwarenessContext(per_monitor),
                    lambda: self.resolve or ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("DaVinciYoink")):
            try:
                act()
            except (AttributeError, OSError):                  # older Windows
                pass

    def _hwnd(self):
        import ctypes
        user = ctypes.windll.user32
        user.GetParent.restype, user.GetParent.argtypes = ctypes.c_void_p, [ctypes.c_void_p]
        return ctypes.c_void_p(user.GetParent(self.root.winfo_id()) or self.root.winfo_id())

    def _dpi(self):
        if SYSTEM == "Windows":
            try:
                import ctypes
                return ctypes.windll.user32.GetDpiForWindow(self._hwnd()) or 96
            except (AttributeError, OSError):
                pass
        return 72 if SYSTEM == "Darwin" else self.root.winfo_fpixels("1i")

    def _dark_title_bar(self):
        if SYSTEM != "Windows":
            return
        import ctypes
        for what, value in ((20, 1), (35, 0x000000), (34, 0x2c2c2c), (36, 0xb0b0ad)):   # dark, bar, border, title
            v = ctypes.c_int(value)
            try:
                ctypes.windll.dwmapi.DwmSetWindowAttribute(self._hwnd(), what, ctypes.byref(v), 4)
            except (AttributeError, OSError):
                pass

    def _place_on_screen(self):
        root, s = self.root, self.s
        root.update_idletasks()
        w, h = s(700), max(s(372), root.winfo_reqheight())
        x, y = (root.winfo_screenwidth() - w) // 2, int((root.winfo_screenheight() - h) * .4)
        root.geometry(f"{w}x{h}+{max(0, x)}+{max(0, y)}")

    def _pic(self, png):
        try:
            return self.tk.PhotoImage(master=self.root, data=png)
        except self.tk.TclError:                               # Tk 8.5 reads no PNG: plain shapes there
            return None

    def _thread(self, act, *args):
        import threading
        threading.Thread(target=act, args=args, daemon=True).start()

    # -- building --

    def _build(self):
        tk, root = self.tk, self.root
        import tkinter.font
        k = max(1.0, self.dpi / (72 if SYSTEM == "Darwin" else 96))
        s = self.s = lambda v: int(round(v * k))
        have = set(tkinter.font.families(root))
        base = tkinter.font.nametofont("TkDefaultFont", root=root).actual("family")

        def pick(*names):
            return next((n for n in names if n in have), base)
        text = pick("Segoe UI Variable Text", "Segoe UI", "SF Pro Text", "Helvetica Neue", "Inter", "Cantarell", "Noto Sans",
                    "DejaVu Sans")
        big = pick("Segoe UI Variable Display", "Segoe UI", "SF Pro Display", "Helvetica Neue", "Inter", "Cantarell",
                   "Noto Sans", "DejaVu Sans")
        strong = pick("Segoe UI Semibold") if text.startswith("Segoe") else text
        F = lambda fam, px, **kw: tkinter.font.Font(root=root, family=fam, size=-s(px), **kw)
        self.f_head, self.f_link, self.f_text = F(big, 28), F(text, 18), F(text, 14)
        self.f_small = F(text, 13)
        self.f_strong = F(strong, 14) if strong != text else F(text, 14, weight="bold")
        if self.page:
            self.page.destroy()
            self.foot.destroy()
        root.minsize(s(560), s(344))
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        self.page = page = tk.Frame(root, bg=INK["bg"])
        page.columnconfigure(0, weight=1)
        self.l_head = tk.Label(page, font=self.f_head, bg=INK["bg"], fg=INK["text"], anchor="w", bd=0, padx=0, pady=0)
        out = s(4)                                             # room for the focus ring; everything else steps in by it
        self.l_head.grid(row=0, sticky="ew", padx=out)
        self.over = s(8)                                       # the playhead stands a little proud of the clip
        self.bar_h = s(64)
        self.bar = tk.Canvas(page, bg=INK["bg"], highlightthickness=0, bd=0, height=self.bar_h + 2 * self.over, width=s(300))
        self.bar.grid(row=1, sticky="ew", padx=out, pady=(s(8), s(4)))
        self.bar.bind("<Configure>", lambda e: self._paint())
        self.entry = tk.Entry(self.bar, textvariable=self.url, font=self.f_link, bg=INK["field"], fg=INK["text"], bd=0,
                              relief="flat", highlightthickness=0, insertbackground=INK["mark"], insertwidth=max(2, s(2)),
                              selectbackground="#4a4a48", selectforeground=INK["text"], insertborderwidth=0)
        self.entry.bind("<Return>", self._start)
        self.entry.bind("<KP_Enter>", self._start)
        self.entry.bind("<<Paste>>", self._paste)
        self.entry.bind("<FocusIn>", lambda e: self._paint())
        self.entry.bind("<FocusOut>", lambda e: self._paint())
        self.entry.bind("<Button-2>" if SYSTEM == "Darwin" else "<Button-3>", self._menu)
        self.b_go = self._button(self.bar, "Yoink", self._start, "main", INK["field"], height=48, wide=112)
        self.b_clear = self._button(self.bar, "", self._clear, "text", INK["field"], height=32, wide=32, icon=True, tab=False)
        self.w_entry = self.bar.create_window(0, 0, window=self.entry, anchor="w")
        self.w_go = self.bar.create_window(0, 0, window=self.b_go.c, anchor="e")
        self.w_clear = self.bar.create_window(0, 0, window=self.b_clear.c, anchor="e")
        self.l_note = tk.Label(page, font=self.f_text, bg=INK["bg"], fg=INK["second"], anchor="nw", justify="left",
                               bd=0, padx=0, pady=0)
        self.l_note.grid(row=2, sticky="ew", padx=out)
        # the row below holds the choices before a download and the actions during and after it
        self.row = tk.Frame(page, bg=INK["bg"], height=s(68))
        self.row.grid(row=3, sticky="ew", pady=(s(20), 0))
        self.row.grid_propagate(False)
        self.row.columnconfigure(0, weight=1)
        self.choices = tk.Frame(self.row, bg=INK["bg"])
        self.choices.columnconfigure(0, weight=1)
        self._segments(self.choices).grid(row=0, column=0, sticky="w")
        self._tickbox(self.choices).grid(row=0, column=1, sticky="e")
        self.l_kind = tk.Label(self.choices, font=self.f_small, bg=INK["bg"], fg=INK["muted"], anchor="w", bd=0, padx=0, pady=0)
        self.l_kind.grid(row=1, column=0, columnspan=2, sticky="w", padx=out, pady=(s(4), 0))
        self.acts = tk.Frame(self.row, bg=INK["bg"])
        B = lambda label, act, kind: self._button(self.acts, label, act, kind, INK["bg"], height=36)
        self.b_stop = B("Stop", self._stop, "quiet")
        self.b_show = B("Show in folder", self._show, "main")
        self.b_play = B("Play", self._play, "quiet")
        self.b_new = B("New link", self._new, "quiet")
        self.foot = tk.Frame(root, bg=INK["bg"])
        self.foot.grid(row=1, sticky="ew")
        self.foot.columnconfigure(0, weight=1)
        tk.Frame(self.foot, bg="#1f1f1f", height=1).grid(row=0, columnspan=2, sticky="ew")
        self.l_dir = tk.Label(self.foot, font=self.f_small, bg=INK["bg"], fg=INK["muted"], anchor="w", bd=0, padx=0, pady=0)
        self.l_dir.grid(row=1, column=0, sticky="ew", pady=s(8))
        self.b_dir = self._button(self.foot, "Open folder", self._open_dir, "text", INK["bg"], height=32, font=self.f_small)
        self.b_copy = self._button(self.foot, "Copy the full error", self._copy_error, "text", INK["bg"], height=32,
                                   font=self.f_small)
        self.b_dir.c.grid(row=1, column=1)
        self._fit(root.winfo_width() if root.winfo_width() > 10 else s(700))

    def _button(self, parent, label, act, kind, bg, height=36, wide=0, font=None, icon=False, tab=True):
        """a button drawn on a small canvas: hover, press and a ring for the keyboard"""
        s, tk, me = self.s, self.tk, self
        font = font or self.f_strong
        out, h = s(4), s(height)
        looks = {"main": (INK["text"], "#ffffff", "#0a0a0a"), "quiet": (INK["raised"], INK["hover"], INK["text"]),
                 "text": (bg, INK["raised"], INK["second"])}[kind]

        class Button:
            on, over, down = True, False, False

            def __init__(b):
                b.c = tk.Canvas(parent, bg=bg, highlightthickness=0, bd=0, takefocus=1 if tab else 0, cursor="hand2")
                b.cache = {}
                b.label(label)
                for ev, over, down in (("<Enter>", True, False), ("<Leave>", False, False), ("<ButtonPress-1>", True, True)):
                    b.c.bind(ev, lambda e, o=over, d=down: b.touch(o, d))
                b.c.bind("<ButtonRelease-1>", b.release)
                for ev in ("<Return>", "<KP_Enter>", "<space>"):
                    b.c.bind(ev, lambda e: (act(), "break")[1])
                b.c.bind("<FocusIn>", lambda e: b.draw())
                b.c.bind("<FocusOut>", lambda e: b.draw())

            def label(b, text):
                b.text = text
                b.w = s(wide) or font.measure(text) + s(32 if kind != "text" else 16)
                b.c.configure(width=b.w + 2 * out, height=h + 2 * out)
                b.draw()

            def touch(b, over, down):
                b.over, b.down = over, down
                b.draw()

            def release(b, e):
                hit = b.down and 0 <= e.x < b.w + 2 * out and 0 <= e.y < h + 2 * out
                b.touch(hit, False)
                if hit:
                    act()

            def enable(b, on):
                if on != b.on:
                    b.on = on
                    b.draw()

            def pic(b, key, *args, **kw):
                if key not in b.cache:
                    b.cache[key] = me._pic(_round_rect(*args, **kw))
                return b.cache[key]

            def draw(b):
                c = b.c
                fill, hover, ink = looks
                if not b.on:                                   # nothing to do yet: still readable, clearly at rest
                    fill, hover, ink = INK["hover"], INK["hover"], INK["muted"]
                fill = hover if b.over and not b.down else fill
                c.delete("all")
                if c.focus_get() is c:
                    ring = b.pic("ring" + str(b.w), b.w + 2 * out, h + 2 * out, s(10), None, INK["text"], max(2, s(2)))
                    if ring:
                        c.create_image(0, 0, image=ring, anchor="nw")
                    else:
                        c.create_rectangle(1, 1, b.w + 2 * out - 1, h + 2 * out - 1, outline=INK["text"])
                face = b.pic((fill, b.w), b.w, h, s(6), fill)
                if face:
                    c.create_image(out, out, image=face, anchor="nw")
                else:
                    c.create_rectangle(out, out, out + b.w, out + h, fill=fill, outline="")
                mid = (out + b.w // 2, out + h // 2)
                if icon:
                    if "x" not in b.cache:
                        b.cache["x"] = me._pic(_strokes(s(12), [(.1, .1, .9, .9), (.9, .1, .1, .9)], ink, 1.5 * s(100) / 100))
                    if b.cache["x"]:
                        c.create_image(*mid, image=b.cache["x"])
                    else:
                        c.create_text(*mid, text="x", font=font, fill=ink)
                else:
                    c.create_text(*mid, text=b.text, font=font, fill="#ffffff" if kind == "text" and b.over else ink)
        return Button()

    def _segments(self, parent):
        """1080p, Best, Sound only: one stop for Tab, arrows change it"""
        s, tk = self.s, self.tk
        out, h, pad = s(4), s(36), s(16)
        widths = [self.f_text.measure(name) + 2 * pad for _, name, _ in self.QUALITY]
        w = sum(widths)
        c = tk.Canvas(parent, bg=INK["bg"], highlightthickness=0, bd=0, takefocus=1, width=w + 2 * out, height=h + 2 * out,
                      cursor="hand2")
        pics = {"base": self._pic(_round_rect(w, h, s(8), INK["field"], INK["line"], max(1, s(1)))),
                "ring": self._pic(_round_rect(w + 2 * out, h + 2 * out, s(12), None, INK["text"], max(2, s(2))))}
        for i, sw in enumerate(widths):
            pics[i] = self._pic(_round_rect(sw - s(6), h - s(6), s(5), INK["fill"]))

        def draw(_=None):
            c.delete("all")
            if c.focus_get() is c:
                c.create_image(0, 0, image=pics["ring"] or "", anchor="nw")
            if pics["base"]:
                c.create_image(out, out, image=pics["base"], anchor="nw")
            x = out
            for i, (_, name, _) in enumerate(self.QUALITY):
                on = i == self.quality
                if on and pics[i]:
                    c.create_image(x + s(3), out + s(3), image=pics[i], anchor="nw")
                c.create_text(x + widths[i] // 2, out + h // 2, text=name, font=self.f_text,
                              fill=INK["text"] if on else INK["muted"])
                x += widths[i]

        def choose(i):
            self.quality = max(0, min(len(widths) - 1, i))
            draw()
            self.l_kind["text"] = self.QUALITY[self.quality][2]

        def click(e):
            x = e.x - out
            for i, sw in enumerate(widths):
                if x < sw or i == len(widths) - 1:
                    return choose(i)
                x -= sw
        c.bind("<Button-1>", click)
        for key, step in (("<Left>", -1), ("<Up>", -1), ("<Right>", 1), ("<Down>", 1)):
            c.bind(key, lambda e, d=step: choose(self.quality + d))
        c.bind("<Return>", self._start)
        c.bind("<FocusIn>", draw)
        c.bind("<FocusOut>", draw)
        draw()
        return c

    def _tickbox(self, parent):
        s, tk = self.s, self.tk
        label = "Put it on the timeline" if self.resolve else "Also send to Resolve"
        out, h, n = s(4), s(36), s(18)
        w = n + s(10) + self.f_text.measure(label) + s(8)
        c = tk.Canvas(parent, bg=INK["bg"], highlightthickness=0, bd=0, takefocus=1, width=w + 2 * out, height=h + 2 * out,
                      cursor="hand2")
        lw = max(1, s(1))
        pics = [self._pic(_round_rect(n, n, s(4), INK["field"], INK["edge"], lw)), self._pic(_round_rect(n, n, s(4), INK["text"])),
                self._pic(_strokes(n, [(.26, .52, .43, .69), (.43, .69, .75, .33)], "#0a0a0a", 2 * s(100) / 100)),
                self._pic(_round_rect(w + 2 * out, h + 2 * out, s(10), None, INK["text"], max(2, s(2))))]

        def draw(_=None):
            c.delete("all")
            if c.focus_get() is c:
                c.create_image(0, 0, image=pics[3] or "", anchor="nw")
            x, y = out + s(4), out + (h - n) // 2
            if pics[0]:
                c.create_image(x, y, image=pics[1 if self.send else 0], anchor="nw")
            else:
                c.create_rectangle(x, y, x + n, y + n, outline=INK["edge"], fill=INK["text"] if self.send else INK["field"])
            if self.send:
                c.create_image(x, y, image=pics[2] or "", anchor="nw")
            c.create_text(x + n + s(10), out + h // 2, text=label, font=self.f_text, anchor="w",
                          fill=INK["text"] if self.send else INK["second"])

        def flip(_=None):
            self.send = not self.send
            draw()
            return "break"
        c.bind("<Button-1>", flip)
        c.bind("<space>", flip)
        c.bind("<Return>", self._start)
        c.bind("<FocusIn>", draw)
        c.bind("<FocusOut>", draw)
        draw()
        return c

    # -- drawing --

    def _fit(self, width):
        """margins that grow with the window, so the line never gets too long to read"""
        s = self.s
        side = max(s(32), (width - s(960)) // 2)
        self.side, self.inner = side, width - 2 * side
        self.page.grid(row=0, column=0, sticky="ew", padx=side - s(4), pady=(s(24), s(12)))
        self.l_dir.grid_configure(padx=(side, s(12)))
        for b in (self.b_dir, self.b_copy):                    # one of the two shows; a forgotten one stays forgotten
            if b.c.winfo_manager():
                b.c.grid_configure(padx=self._foot_pad())
        self.l_note["wraplength"] = self.inner
        self._words()

    def _cut(self, text, font, width):
        if font.measure(text) <= width:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            lo, hi = (mid, hi) if font.measure(text[:mid].rstrip() + "\u2026") <= width else (lo, mid - 1)
        return text[:lo].rstrip() + "\u2026"

    def _words(self):
        self.l_head["text"] = self._cut(self.head, self.f_head, self.inner)
        self.l_note["text"] = self.note
        self.l_kind["text"] = self.QUALITY[self.quality][2]
        parts = os.path.normpath(self.dir).split(os.sep)
        short = os.sep.join(parts if len(parts) < 4 else ["\u2026"] + parts[-2:])
        self.l_dir["text"] = self._cut("Saves to " + short, self.f_small, self.inner - self.s(260))

    def say(self, head, note=""):
        self.head, self.note = head, note
        self._words()

    def _paint(self):
        """the bar: the link field, the download, or the clip"""
        c, s, st = self.bar, self.s, self.state
        w, h, top = c.winfo_width(), self.bar_h, self.over
        if w < s(100):
            return
        c.delete("ink")
        field = st in ("idle", "failed")
        mid = top + h // 2
        for item in (self.w_entry, self.w_go, self.w_clear):
            c.itemconfigure(item, state="normal" if field else "hidden")
        c.create_rectangle(0, top, w, top + h, fill=INK["field"], outline="", tags="ink")
        if field:
            some = bool(self.url.get())
            right = w - s(4)
            c.coords(self.w_go, right, mid)
            right -= s(112) + s(8)
            c.itemconfigure(self.w_clear, state="normal" if some else "hidden")
            c.coords(self.w_clear, right, mid)
            c.coords(self.w_entry, s(20), mid)
            c.itemconfigure(self.w_entry, width=right - s(40) - s(24))
        elif st == "work":
            x = int(w * self.shown)
            c.create_rectangle(0, top, x, top + h, fill=INK["fill"], outline="", tags="ink")
            c.create_text(s(20), mid, text=self._cut(self.title or self.link, self.f_link, w - s(40)), font=self.f_link,
                          fill=INK["text"] if self.title else INK["second"], anchor="w", tags="ink")
        for x, pic in self.frames if st == "done" else ():
            c.create_image(x, top, image=pic, anchor="nw", tags="ink")
            if x:
                c.create_rectangle(x, top, x + max(1, s(1)), top + h, fill=INK["bg"], outline="", tags="ink")
        lit = field and c.focus_get() is self.entry
        if getattr(self, "_ring_key", None) != (w, h, lit):
            self._ring_key = (w, h, lit)
            self._ring = self._pic(_round_rect(w, h, s(10), None, INK["edge"] if lit else INK["line"], max(1, s(1)), INK["bg"]))
        if self._ring:
            c.create_image(0, top, image=self._ring, anchor="nw", tags="ink")
        if st == "work" and (self.goal > 0 or self.blink % 64 < 34):   # it blinks like a caret until data arrives
            x = min(max(int(w * self.shown), s(1)), w - s(2))
            c.create_rectangle(x - s(1), 0, x + max(1, s(1)), top + h + self.over, fill=INK["mark"], outline="", tags="ink")

    def _tick(self):
        """moves the playhead smoothly to where the download really is"""
        if self.state == "work":
            self.blink += 1
            before = self.shown
            self.shown += (self.goal - self.shown) * .18
            if abs(before - self.shown) * self.bar.winfo_width() > .2 or self.goal == 0:
                self._paint()
        self.root.after(16 if self.state == "work" else 60, self._tick)

    def _resized(self, e):
        if e.widget is not self.root:
            return
        dpi = self._dpi()
        if dpi != self.dpi:                                    # moved to a screen with another scale
            self.dpi = dpi
            self._build()
            self._show_state()
            (self.entry if self.state in ("idle", "failed") else self.root).focus_set()
        if e.width != getattr(self, "_wide", None):
            self._wide = e.width
            self._fit(e.width)
            if self.state == "done":
                if getattr(self, "_later", None):
                    self.root.after_cancel(self._later)
                self._later = self.root.after(250, self._strip)

    # -- states --

    def _show_state(self):
        st = self.state
        for b in (self.b_stop, self.b_show, self.b_play, self.b_new):
            b.c.grid_forget()
        if st in ("idle", "failed"):
            self.acts.grid_forget()
            self.choices.grid(row=0, sticky="ew")
        else:
            self.choices.grid_forget()
            self.acts.grid(row=0, sticky="w")
            for i, b in enumerate([self.b_stop] if st == "work" else [self.b_show, self.b_play, self.b_new]):
                b.c.grid(row=0, column=i, padx=(0, self.s(4)))
        self.b_copy.c.grid_forget()
        self.fix = self.note.partition("with:  ")[2]           # a missing tool: the command that installs it
        if st == "failed" and (self.fix or self.raw):
            self.b_copy.label("Copy the command" if self.fix else "Copy the full error")
            self.b_dir.c.grid_forget()
            self.b_copy.c.grid(row=1, column=1, padx=self._foot_pad())
        else:
            self.b_dir.c.grid(row=1, column=1, padx=self._foot_pad())
        self.b_go.enable(bool(self.url.get().strip()))
        self._words()
        self._paint()

    def _foot_pad(self):
        return (0, self.side - self.s(12))

    def _set(self, state, head, note=""):
        self.state, self.head, self.note = state, head, note
        if state != "work":
            self.root.title(self.name)
        self._show_state()

    def _go_idle(self):
        if self.url.get().strip():
            self._set("idle", "Ready to yoink", "Press Enter to start.")
        else:
            self._set("idle", "Paste a video link", "YouTube, TikTok, Instagram, X and most other sites.")

    def _typed(self):
        if self.state in ("idle", "failed"):
            self._go_idle()

    def _clear(self):
        self.url.set("")
        self.entry.focus_set()

    def _new(self):
        self.strip_run += 1
        self.frames, self.path = [], None
        self.state = "idle"
        self.url.set("")
        self._go_idle()
        self.entry.focus_set()
        self._offer()

    def _escape(self, _=None):
        if self.state == "done":
            self._new()
        elif self.state != "work":
            self._clear()

    def _clipboard(self):
        try:
            return self.root.clipboard_get()
        except self.tk.TclError:                               # empty, a picture, or held by another program
            return ""

    def _offer(self):
        """a link on the clipboard is put in the empty field, selected; it downloads only when the person says so"""
        if self.state != "idle" or self.url.get():
            return
        link = self._clipboard().strip()
        if link == self.offered or not re.fullmatch(r"https?://\S+", link):
            return
        self.offered = link
        self.url.set(link)
        self.entry.select_range(0, "end")
        self.entry.icursor("end")
        self.say("Link from your clipboard", "Press Enter to yoink it, or paste another.")

    def _paste(self, _=None):
        """one paste fills the whole field, with the link picked out of any text around it"""
        if self.state == "work":
            return "break"
        text = self._clipboard()
        link = find_link(text)
        if self.state == "done":
            if not link:
                return "break"
            self.offered = link                                # this paste is the answer; no second offer
            self._new()
        if link or not self.url.get():
            self.url.set(link or " ".join(text.split()))
        else:
            try:
                self.entry.delete("sel.first", "sel.last")
            except self.tk.TclError:
                pass
            self.entry.insert("insert", " ".join(text.split()))
        self.offered = link or self.offered
        self.entry.focus_set()
        self.entry.icursor("end")
        self.entry.xview("end")
        return "break"

    def _menu(self, e):
        m = self.tk.Menu(self.root, tearoff=0, bg=INK["raised"], fg=INK["text"], activebackground=INK["fill"],
                         activeforeground=INK["text"], bd=0, activeborderwidth=0, font=self.f_small)
        m.add_command(label="Paste", command=self._paste)
        m.add_command(label="Copy", command=lambda: self._copy(self.url.get()))
        m.add_command(label="Clear", command=self._clear)
        m.tk_popup(e.x_root, e.y_root)

    def _copy(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.offered = text.strip()

    def _copy_error(self):
        self._copy(self.fix or self.raw)
        name = self.b_copy.text
        if name != "Copied":
            self.b_copy.label("Copied")
            self.root.after(1500, lambda: self.b_copy.text == "Copied" and self.b_copy.label(name))

    # -- the work --

    def _start(self, _=None):
        if self.state not in ("idle", "failed"):
            return "break"
        typed = self.url.get().strip()
        if not typed:
            self.say("Paste a video link", "Copy the address of a video, then press " +
                     ("Cmd+V" if SYSTEM == "Darwin" else "Ctrl+V") + " here.")
            self.entry.focus_set()
            return "break"
        link = find_link(typed) or (typed if re.fullmatch(r"[a-z]+\d*:\S.*", typed) else None)   # ytsearch: and the like
        if not link:
            self.raw = ""
            self._set("failed", *plain_error("is not a valid URL"))
            self.entry.focus_set()
            return "break"
        self.link, self.title, self.raw, self.path = link, "", "", None
        self.offered = link
        self.goal = self.shown = 0.0
        self.blink, self.frames, self.ends, self.told = 0, [], None, 0
        self.strip_run += 1
        job = self.job = _Job(lambda kind, data: self.events.put((job, kind, data)))
        self.root.focus_set()
        self._set("work", "Finding the video")
        self._thread(self._work, job, link, self.QUALITY[self.quality][0], self.send)
        return "break"

    def _work(self, job, link, quality, to_resolve):
        try:
            path, title = download(link, quality, status=lambda t: job.tell("status", t), job=job)
            seen = (0, 0, 0)
            try:
                seen = probe(path, tool_env())
            except (OSError, subprocess.SubprocessError):
                pass
            if self.resolve:                                   # the resolve object stays on the main thread
                job.tell("place", (path, title, seen, to_resolve))
                return
            said = ""
            if to_resolve and not job.stopped:
                job.tell("status", "sending to Resolve ...")
                ok, said = send_to_resolve(path)
                said = said if ok else "Resolve did not take it: " + said
            job.tell("done", (path, title, seen, said))
        except _Stopped:
            pass
        except Exception as e:
            job.tell("failed", str(e))

    def _stop(self):
        job, self.job = self.job, None
        if job:
            job.stopped = True
            self._thread(job.stop)
        self.state = "idle"
        self._go_idle()
        self.say("Stopped", "Press Enter to carry on from where it was.")
        self.entry.focus_set()

    def _poll(self):
        while not self.events.empty():
            job, kind, data = self.events.get()
            if kind == "setup":
                if self.state == "idle":
                    self._set("failed", *plain_error(data))
            elif kind == "strip":
                run, x, png = data
                pic = self._pic(png) if run == self.strip_run and png else None
                if pic:
                    if x == 0:
                        self.frames = []
                    self.frames.append((x, pic))
                    self._paint()
            elif job is self.job:
                getattr(self, "_on_" + kind)(data)
        self.root.after(40, self._poll)

    def _on_title(self, title):
        self.title = title
        self._paint()

    def _on_status(self, text):
        for start, head, note in (("updating", "Updating the downloader", "This site changed. It takes a moment."),
                                  ("trying", "Trying again", ""), ("sending", "Sending it to Resolve", ""),
                                  ("converting", "Preparing the sound", "")):
            if text.startswith(start):
                self.say(head, note)

    def _on_progress(self, p):
        self.goal = max(self.goal, p["part"])                  # it never runs backwards
        if self.goal >= .999:
            self.say("Finishing", "Writing the file.")
            self.root.title("Finishing  " + self.name)
            return
        import time
        now, left, bits = time.time(), p["left"], []
        if left is not None:                                   # speeds jump about; show a steady estimate
            end = now + left
            self.ends = end if self.ends is None else self.ends + (end - self.ends) * .08
            left = self.ends - now
        if now - self.told < .25:                              # numbers that change slowly enough to read
            return
        self.told = now
        if p["total"]:
            bits.append(f"{_megabytes(p['have'])} of {_megabytes(p['total'])}")
        if left is not None and left >= 1.5 and self.goal > .02:
            bits.append(f"{_clock(left)} left")
        pct = f"{int(self.goal * 100)}%"
        self.say(pct, ", ".join(bits))
        self.root.title(f"{pct}  {self.name}")

    def _on_place(self, data):
        path, title, seen, on_timeline = data
        said = []
        self.goal = self.shown = 1.0
        self.say("Putting it on the timeline" if on_timeline else "Adding it to the bin")
        self._paint()
        self.root.update_idletasks()
        try:
            place(self.resolve, path, on_timeline, status=said.append)
            said = said[-1] if said else ""
        except Exception as e:
            said = f"Resolve did not take it: {e}"
        self._on_done((path, title, seen, said))

    def _on_done(self, data):
        self.path, self.title, self.seen, said = data
        self.job = None
        sec, w, h = self.seen
        facts = ([f"{w} x {h}"] if w else []) + ([_clock(sec)] if sec else [])
        try:
            facts.append(_megabytes(os.path.getsize(self.path)))
        except OSError:
            pass
        said = (said[:1].upper() + said[1:]).rstrip(".")
        self._set("done", self.title, "Saved" + (": " + ", ".join(facts) if facts else "") + ("\n" + said if said else ""))
        self.root.focus_set()
        self._strip()

    def _on_failed(self, text):
        self.job, self.raw = None, text
        self._set("failed", *plain_error(text))
        self.entry.focus_set()
        self.entry.select_range(0, "end")
        self.entry.icursor("end")

    def _strip(self):
        """fill the bar with the file's own frames, at the width the window has now"""
        if self.state != "done" or self.bar.winfo_width() == self.strip_width and self.frames:
            return
        self.strip_run += 1
        run, self.strip_width = self.strip_run, self.bar.winfo_width()

        def make(path, w, h, seen):
            try:
                for x, png in filmstrip(path, w, h, seen, tool_env(), lambda: run == self.strip_run):
                    self.events.put((None, "strip", (run, x, png)))
            except (OSError, subprocess.SubprocessError):
                pass                                           # the file is saved; the picture is a bonus
        self._thread(make, self.path, self.strip_width, self.bar_h, self.seen)

    def _check(self):
        probs = [p for p in check(inside_resolve=bool(self.resolve))["problems"] if "menu" not in p]
        if probs:
            self.events.put((None, "setup", probs[0]))

    # -- the file --

    def _open(self, *args):
        try:
            if SYSTEM == "Windows":
                os.startfile(args[-1])
            else:
                subprocess.Popen(["open" if SYSTEM == "Darwin" else "xdg-open", args[-1]])
        except OSError as e:
            self.note = f"Could not open it: {e.strerror or e}"
            self._words()

    def _gone(self):
        if self.path and os.path.exists(self.path):
            return False
        self.note = "The file is no longer in the folder."
        self._words()
        return True

    def _play(self):
        if not self._gone():
            self._open(self.path)

    def _show(self):
        if self._gone():
            return
        if SYSTEM == "Windows":
            subprocess.Popen(f'explorer /select,"{self.path}"')
        elif SYSTEM == "Darwin":
            subprocess.Popen(["open", "-R", self.path])
        else:
            self._open(os.path.dirname(self.path))

    def _open_dir(self):
        os.makedirs(self.dir, exist_ok=True)
        self._open(self.dir)

    def _close(self):
        if self.job:
            self.job.stop()
        self.strip_run += 1
        for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(timer)
        self.root.destroy()

    def _watch(self):
        """leave when Resolve does"""
        try:
            there = self.resolve.GetProductName()
        except Exception:
            there = None
        if there:
            self.root.after(2000, self._watch)
        else:
            self._close()


def window(resolve=None):
    """open the window. On the desktop it needs no Resolve; opened from Resolve's Scripts menu it gets the resolve
    object, places clips in the open project, and closes itself when Resolve goes away.
    It is Tk on purpose: with a window made by Resolve's own UIManager open, Resolve 21.2.2 never finishes quitting."""
    _Window(resolve).root.mainloop()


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
