#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""桌面托盘面板的控制逻辑（不 import tkinter，任何平台都能测）。

界面在 tray_app.py。这里只做四件事，全部围绕仓库里既有的能力，不重造：

  * 找东西——网关在哪（`home_dir`）、用哪个解释器拉起它（`find_pythonw`）；
  * 探端口——裸 socket 读 `/health`，判「空着 / 是我们 / 是别人 / 沉默」；
  * 起停——`wb_proxy.py --probe-only` 预检、子进程启动、`POST /shutdown` 优雅
    停止，没有 token 时退回 stop-wb-proxy.bat 那条 PowerShell；
  * 读日志——`GET /logs?since_id=`，与 console_tail.py 同一条路。

控制通道：面板不保存、不询问口令。每次启动生成一次性随机 token，经子进程
环境变量 `WB_TRAY_TOKEN` 交给网关，网关启动时把它注册成面板会话
（wb_settings.PanelSessions.adopt）。所以只有「本面板拉起的」那一个网关可被
优雅停止和读日志；别处启动的实例显示为「外部启动」，只能杀进程。

只依赖标准库。
"""

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

APP_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(APP_DIR))

#: 网关脚本相对包根的路径。定位 home 的唯一判据，改这个名字要同步 `find_pythonw`。
#: 网关模块住在包根的 `wb/` 子目录里，所以这里带一层目录。
PROXY_SCRIPT = os.path.join("wb", "wb_proxy.py")

#: 网关就绪的等待上限：账号多、首启要扫目录，30 秒足够；超时就报错而不是干等。
START_TIMEOUT = 30.0
#: 停止后的端口释放等待上限。
STOP_TIMEOUT = 10.0
#: 日志每页拉多少条。
LOG_PAGE = 300

#: 注册表自启项（HKCU 下，不需要管理员）。
AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "WorkBuddyTray"

# 回环请求绝不走环境代理：机器上配了 HTTP_PROXY 时，urllib 会把 127.0.0.1
# 也交给代理，于是「服务没起来」被读成 502。console_tail.py 踩过同一个坑。
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# --------------------------------------------------------------------- 定位

def frozen():
    """True 当运行在 PyInstaller 打出的 exe 里。"""
    return bool(getattr(sys, "frozen", False))


def exe_path():
    """托盘自己的可执行文件路径（冻结时是 exe，否则是 python 解释器）。"""
    return os.path.abspath(sys.executable)


def home_dir():
    """网关所在目录：含 wb_proxy.py 的那个。

    候选顺序：WB_HOME → exe/脚本同级 → 同级 wb-proxy/ → 上一级。单文件 exe
    被拷进便携包的 wb-proxy/ 目录时命中第二条；被放在包外面时命中第三条。
    """
    override = os.environ.get("WB_HOME")
    base = os.path.dirname(exe_path()) if frozen() else REPO_ROOT
    candidates = []
    if override:
        candidates.append(os.path.abspath(override))
    candidates.append(base)
    candidates.append(os.path.join(base, "wb-proxy"))
    candidates.append(os.path.dirname(base))
    for cand in candidates:
        if cand and os.path.isfile(os.path.join(cand, PROXY_SCRIPT)):
            return cand
    return None


def _which(name):
    return shutil.which(name)


def find_pythonw():
    """拉起网关用的解释器。

    冻结时 `sys.executable` 是 exe 本身，不能当解释器——先判 `frozen()`。
    其余顺序照抄 start-wb-proxy.bat：包内 python/ → .venv → PATH → Codex 运行时。
    """
    if not frozen():
        me = os.path.basename(sys.executable).lower()
        if me in ("pythonw.exe", "pyw.exe"):
            return sys.executable

    home = home_dir()
    if home:
        for rel in (os.path.join("python", "pythonw.exe"),
                    os.path.join(".venv", "Scripts", "pythonw.exe")):
            cand = os.path.join(home, rel)
            if os.path.isfile(cand):
                return cand

    for name in ("pythonw", "pythonw.exe", "pyw", "python", "python3"):
        found = _which(name)
        if found:
            return found

    # Codex 自带的运行时：.cache/codex-runtimes/<版本>/python/python.exe
    cache = os.path.join(os.path.expanduser("~"), ".cache", "codex-runtimes")
    if os.path.isdir(cache):
        for entry in sorted(os.listdir(cache)):
            for rel in (os.path.join("python", "pythonw.exe"),
                        os.path.join("python", "python.exe")):
                cand = os.path.join(cache, entry, rel)
                if os.path.isfile(cand):
                    return cand
    return None


# --------------------------------------------------------------------- 探端口

def probe(port, host="127.0.0.1", timeout=2.0):
    """读一次 /health，返回 (state, data)。

    state 是 "free"（没人监听）/ "ours"（本网关）/ "foreign"（别的 HTTP 服务）
    / "silent"（接了连接却一言不发，端口被卡住）。判据与 wb_proxy._probe_health
    一致：200 且 body 里有 "accounts" 才算我们的。
    """
    try:
        conn = socket.create_connection((host, port), timeout=timeout)
    except OSError:
        return "free", None
    raw = b""
    try:
        conn.settimeout(timeout)
        conn.sendall(("GET /health HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n"
                      "Connection: close\r\n\r\n" % port).encode("ascii"))
        while True:
            try:
                chunk = conn.recv(65536)
            except (socket.timeout, TimeoutError):
                if not raw:
                    return "silent", None
                break
            if not chunk:
                break
            raw += chunk
            if len(raw) > 1 << 20:
                break
    except OSError:
        return "silent", None
    finally:
        try:
            conn.close()
        except OSError:
            pass

    if not raw:
        return "silent", None
    if b" 200 " not in raw.split(b"\r\n", 1)[0]:
        return "foreign", {"service": "an unknown HTTP service"}
    body = raw.partition(b"\r\n\r\n")[2]
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return "foreign", {"service": "an unknown HTTP service"}
    if not isinstance(data, dict) or "accounts" not in data:
        return "foreign", data if isinstance(data, dict) else None
    return "ours", data


# ----------------------------------------------------------------- 发现别的实例

#: 扫描时认的进程名。网关就是个 python 脚本，便携包里的运行时也叫 pythonw.exe。
PYTHON_PROCS = ("python.exe", "pythonw.exe", "pythonw", "python")

#: 扫描时单个端口的探测上限。空端口要等满这个时间，所以必须比轮询的 1.0s 短。
SCAN_TIMEOUT = 0.25

#: GetExtendedTcpTable 的常量（iphlpapi.h）。
_AF_INET = 2
_TCP_TABLE_OWNER_PID_LISTENER = 3
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _tcp_listeners():
    """[(port, pid)]：本机 IPv4 上处于 LISTEN 的端口。非 Windows 返回 []。

    用 iphlpapi 而不是 netstat 子进程：一次调用 1 毫秒，不用解析文本，也不会
    因为控制台代码页把输出搞乱。结构体就地声明，模块级不碰 ctypes——Linux 上
    import 本模块必须照常工作。
    """
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return []

    class MIB_TCPROW_OWNER_PID(ctypes.Structure):
        _fields_ = [
            ("dwState", wintypes.DWORD),
            ("dwLocalAddr", wintypes.DWORD),
            ("dwLocalPort", wintypes.DWORD),
            ("dwRemoteAddr", wintypes.DWORD),
            ("dwRemotePort", wintypes.DWORD),
            ("dwOwningPid", wintypes.DWORD),
        ]

    try:
        iphlpapi = ctypes.windll.iphlpapi
        size = wintypes.DWORD(0)
        # 先问大小（必然返回 ERROR_INSUFFICIENT_BUFFER），再按它分配。
        iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, _AF_INET,
                                     _TCP_TABLE_OWNER_PID_LISTENER, 0)
        if not size.value:
            return []
        buf = ctypes.create_string_buffer(size.value)
        rc = iphlpapi.GetExtendedTcpTable(buf, ctypes.byref(size), False,
                                          _AF_INET,
                                          _TCP_TABLE_OWNER_PID_LISTENER, 0)
        if rc != 0:
            return []
        count = ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0]
        rows = ctypes.cast(ctypes.byref(buf, ctypes.sizeof(wintypes.DWORD)),
                           ctypes.POINTER(MIB_TCPROW_OWNER_PID))
        out = []
        for i in range(count):
            row = rows[i]
            # dwLocalPort 是网络字节序，放在一个 DWORD 里。
            port = ((row.dwLocalPort & 0xFF) << 8) | ((row.dwLocalPort >> 8) & 0xFF)
            if port:
                out.append((port, int(row.dwOwningPid)))
        return out
    except (AttributeError, OSError, ValueError):
        return []


def _pid_name(pid):
    """pid -> 小写 exe 名；打不开（已退出/无权限）返回 ""。"""
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return ""
    kernel32 = ctypes.windll.kernel32
    # 句柄默认被当成 c_int，64 位上会截断成负数，OpenProcess 等于白调。
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD)]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf,
                                                   ctypes.byref(size)):
            return ""
        return os.path.basename(buf.value).lower()
    except (AttributeError, OSError, ValueError):
        return ""
    finally:
        try:
            kernel32.CloseHandle(handle)
        except (AttributeError, OSError):
            pass


def list_local_gateways(host="127.0.0.1", exclude=()):
    """扫出本机所有真网关，返回 [(port, health_data)]，端口升序。

    先按进程名把候选缩到「python 在听的端口」，再逐个读 /health。判据仍然是
    probe() 那条——200 且 body 里有 accounts——进程名只用来省掉上百次 socket
    超时，绝不单独作为判据：别的 python 服务在听端口也不会被误认成网关。

    为什么不能直接遍历全部监听端口：实测空端口每次 probe 要等满超时，本机 145
    个监听端口就是 72 秒。按进程名过滤后只要 33 毫秒。
    """
    skip = {int(p) for p in exclude if str(p).isdigit()}
    candidates = set()
    for port, pid in _tcp_listeners():
        if port in skip:
            continue
        if _pid_name(pid) in PYTHON_PROCS:
            candidates.add(port)

    found = []
    for port in sorted(candidates):
        state, data = probe(port, host=host, timeout=SCAN_TIMEOUT)
        if state == "ours":
            found.append((port, data))
    return found


def preflight(pythonw, home, port):
    """跑一次 `wb_proxy.py --probe-only`，返回 (exit_code, 输出文本)。

    退出码是给 cmd.exe 的判断条件，这里原样复用：0 = 已有实例在跑（或端口被
    别的程序占着，理由在输出里），3 = 端口空着可以起，1 = 端口被卡住。
    输出必须抓下来——pythonw 下没有控制台，这是唯一能看到理由的地方。
    """
    cmd = [pythonw, os.path.join(home, PROXY_SCRIPT),
           "--port", str(port), "--probe-only"]
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(cmd, cwd=home, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=30,
                              creationflags=flags)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "预检失败：%s" % exc
    text = (proc.stdout or b"").decode("utf-8", "replace")
    return proc.returncode, text


# ------------------------------------------------------------------- 网关句柄

class Gateway(object):
    """一个网关实例的起停与观测。界面只跟这个对象打交道。"""

    def __init__(self, home=None, pythonw=None, port=8788):
        self.home = home or home_dir()
        self.pythonw = pythonw or find_pythonw()
        self.port = int(port)
        self.token = ""
        self.proc = None
        self.owned = False        # True = 本进程拉起的那个
        self.log_path = ""
        self.last_error = ""

    # ---- 小工具 ----
    def url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def _request(self, path, data=None, timeout=5):
        headers = {}
        if self.token:
            headers["X-Panel-Token"] = self.token
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url(path), data=body,
                                     headers=headers,
                                     method="POST" if body is not None else "GET")
        with _OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def health(self):
        return self._request("/health")

    def logs(self, since_id=0):
        """拉一页增量日志。401 抛 PanelSessionLost——没有口令可以重登。"""
        try:
            return self._request("/logs?since_id=%d&limit=%d" % (since_id, LOG_PAGE))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise PanelSessionLost(
                    "面板会话已失效（网关重启过？）——请用本面板重启一次网关")
            raise

    # ---- 状态 ----
    def status(self):
        """(state, data)：free / ours / foreign / silent，外加是否本进程拉起。"""
        state, data = probe(self.port)
        if state == "ours" and not self.token:
            # 端口上是我们的网关，但没拿着 token：它由别处启动。
            self.owned = False
        return state, data

    # ---- 起 ----
    def start(self, lan=False):
        """启动网关，返回 (ok, message)。message 是给人看的中文一句话。"""
        self.last_error = ""
        if not self.home:
            return False, "没找到 %s：请把 WorkBuddyTray.exe 放进 wb-proxy 目录" % PROXY_SCRIPT
        if not self.pythonw:
            return False, ("没找到 pythonw.exe：请使用便携包，"
                           "或在系统里安装 Python 3.9+")

        state, _ = probe(self.port)
        if state == "ours":
            return False, "端口 %d 上已经有一个网关在跑" % self.port
        if state in ("foreign", "silent"):
            return False, ("端口 %d 被别的程序占着（%s）——换一个端口再试"
                           % (self.port, "无响应" if state == "silent" else "非本网关"))

        code, out = preflight(self.pythonw, self.home, self.port)
        if code != 3:
            return False, (out.strip() or
                           "预检未通过（退出码 %s）：端口不可用" % code)

        self.token = secrets.token_urlsafe(24)
        env = dict(os.environ)
        env["WB_TRAY_TOKEN"] = self.token
        env.setdefault("PYTHONUTF8", "1")

        log_dir = os.path.join(self.home, "logs")
        try:
            os.makedirs(log_dir, exist_ok=True)
        except OSError:
            pass
        self.log_path = os.path.join(log_dir, "gui-launch.log")

        cmd = [self.pythonw, os.path.join(self.home, PROXY_SCRIPT),
               "--port", str(self.port)]
        if lan:
            cmd.append("--lan")
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            handle = open(self.log_path, "ab")
        except OSError:
            handle = subprocess.DEVNULL
        try:
            self.proc = subprocess.Popen(
                cmd, cwd=self.home, env=env, stdin=subprocess.DEVNULL,
                stdout=handle, stderr=subprocess.STDOUT, creationflags=flags)
        except OSError as exc:
            if handle is not subprocess.DEVNULL:
                handle.close()
            return False, "启动失败：%s" % exc
        finally:
            if handle is not subprocess.DEVNULL:
                try:
                    handle.close()
                except OSError:
                    pass
        self.owned = True

        deadline = time.time() + START_TIMEOUT
        while time.time() < deadline:
            if self.proc.poll() is not None:
                self.owned = False
                self.last_error = self.log_tail()
                return False, ("网关启动后立即退出（退出码 %s）：\n%s"
                               % (self.proc.returncode, self.last_error))
            state, _ = probe(self.port, timeout=1.0)
            if state == "ours":
                return True, "网关已在 127.0.0.1:%d 就绪" % self.port
            time.sleep(0.4)

        self.last_error = self.log_tail()
        return False, ("等待 %d 秒仍未就绪：\n%s"
                       % (int(START_TIMEOUT), self.last_error))

    # ---- 停 ----
    def stop(self):
        """停止网关，返回 (ok, message)。只停本面板拉起的那一个走优雅路径。"""
        state, _ = probe(self.port)
        if state == "free":
            self._forget()
            return True, "网关本来就没在运行"

        if self.token and state == "ours":
            try:
                self._request("/shutdown", data={}, timeout=5)
            except Exception:
                # 回包丢了也算发到了：下面统一等端口释放。
                pass
            if self._wait_free(STOP_TIMEOUT):
                self._forget()
                return True, "网关已停止"

        if self.owned and self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:
                pass
            if self._wait_free(3.0):
                self._forget()
                return True, "网关已停止（进程被终止）"

        if os.name == "nt":
            self._kill_external()
            if self._wait_free(STOP_TIMEOUT):
                self._forget()
                return True, "已停止外部启动的网关"
            return False, "端口 %d 仍被占用，可能还有残留进程" % self.port

        return False, "无法停止：端口 %d 仍被占用" % self.port

    def restart(self, lan=False):
        ok, msg = self.stop()
        if not ok:
            return False, msg
        time.sleep(0.6)
        return self.start(lan=lan)

    def _wait_free(self, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if probe(self.port, timeout=0.6)[0] == "free":
                return True
            time.sleep(0.3)
        return False

    def _forget(self):
        self.token = ""
        self.proc = None
        self.owned = False

    def _kill_external(self):
        """停掉**本端口**上的网关进程，不碰别的端口。

        stop-wb-proxy.bat 是按命令行匹配后全杀——它是个「关掉全部」的脚本。
        面板不能这么干：8788 上可能正跑着别人在用的网关，面板在 8799 上操作
        却把它一起杀了就是事故。所以这里按 `--port` 逐个比对；没写 `--port`
        的进程按默认端口 8788 算（与 wb_proxy 的 CLI 默认值一致）。
        """
        script = (
            "$want = %d; "
            "$p = Get-CimInstance Win32_Process | Where-Object { "
            "$_.Name -in @('python.exe','pythonw.exe') -and "
            "$_.CommandLine -like '*wb_proxy.py*' }; "
            "foreach ($proc in $p) { "
            "  $port = 8788; "
            "  if ($proc.CommandLine -match '--port\\s+(\\d+)') { "
            "    $port = [int]$Matches[1] }; "
            "  if ($port -eq $want) { "
            "    Stop-Process -Id $proc.ProcessId -Force "
            "-ErrorAction SilentlyContinue } }" % int(self.port))
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run(["powershell", "-NoProfile", "-Command", script],
                           timeout=30, creationflags=flags)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def log_tail(self, lines=40):
        if not self.log_path or not os.path.isfile(self.log_path):
            return ""
        try:
            with open(self.log_path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 32768))
                text = fh.read().decode("utf-8", "replace")
        except OSError:
            return ""
        return "\n".join(text.splitlines()[-lines:])


class PanelSessionLost(RuntimeError):
    """token 失效（网关重启过），界面上要提示重启而不是重登。"""


# ----------------------------------------------------------------- 自启与配置

def autostart_command(exe=None, script=None):
    """注册表里那一整行。单文件 exe 直接指向自己，否则指向 tray_app.py。

    开发态要挑 pythonw 而不是 python：登录时弹一个控制台窗口不是「静默进托盘」。
    """
    if frozen():
        target = '"%s"' % exe_path()
    else:
        interp = sys.executable
        sibling = os.path.join(os.path.dirname(interp), "pythonw.exe")
        if os.name == "nt" and os.path.isfile(sibling):
            interp = sibling
        target = '"%s" "%s"' % (
            interp,
            script or os.path.join(APP_DIR, "tray_app.py"))
    return "%s --tray" % target


def autostart_enabled():
    try:
        import winreg
    except ImportError:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as key:
            value, _ = winreg.QueryValueEx(key, AUTOSTART_NAME)
            return bool(value)
    except OSError:
        return False


def set_autostart(enabled, command=None):
    """开/关开机自启。返回 (ok, message)。只写 HKCU，不需要管理员。"""
    try:
        import winreg
    except ImportError:
        return False, "当前平台没有注册表，自启只在 Windows 上有效"
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as key:
            if enabled:
                winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ,
                                  command or autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, AUTOSTART_NAME)
                except FileNotFoundError:
                    pass
    except OSError as exc:
        return False, "写注册表失败：%s" % exc
    return True, "已开启开机自启" if enabled else "已关闭开机自启"


def config_path(home=None):
    home = home or home_dir()
    if not home:
        return None
    return os.path.join(home, "accounts", "tray.json")


def load_config(home=None):
    """{port, lan, theme}。文件坏了就当默认值，不让界面起不来。"""
    path = config_path(home)
    out = {"port": 8788, "lan": False, "theme": "light"}
    if not path or not os.path.isfile(path):
        return out
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return out
    if isinstance(data, dict):
        try:
            port = int(data.get("port") or out["port"])
        except (TypeError, ValueError):
            port = out["port"]
        if 1 <= port <= 65535:
            out["port"] = port
        out["lan"] = bool(data.get("lan"))
        # 只认 light/dark：配置文件里一个怪字符串不该把界面搞崩。
        theme = str(data.get("theme") or "").strip().lower()
        if theme in ("light", "dark"):
            out["theme"] = theme
    return out


def save_config(port, lan, theme=None, home=None):
    """写入 port/lan（以及可选的 theme），返回是否成功。

    读-合并-写：这个文件还存着别的键（theme），整份重写会把它们冲掉。
    `theme=None` 表示「这次不改主题」，老的 `save_config(port, lan)` 调用
    因此行为不变。
    """
    path = config_path(home)
    if not path:
        return False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        data = {}
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    existing = json.load(fh)
                if isinstance(existing, dict):
                    data = existing
            except (OSError, ValueError):
                data = {}
        data["port"] = int(port)
        data["lan"] = bool(lan)
        if theme is not None:
            data["theme"] = "dark" if str(theme).strip().lower() == "dark" else "light"
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def lan_key(home=None):
    """局域网模式用的 API Key（首次生成并落盘，与启动脚本同一个来源）。"""
    home = home or home_dir()
    if not home:
        return None
    try:
        if home not in sys.path:
            sys.path.insert(0, home)
        import wb_settings
        key, _created = wb_settings.ensure_launcher_key(
            os.path.join(home, "accounts"))
        return key
    except Exception:
        return None
