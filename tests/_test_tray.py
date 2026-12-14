"""托盘面板（release/tray）的契约测试。

这些测试**不 import tkinter**：CI 的 ubuntu 腿没有 tk，界面文件只做 AST 检查
（导入白名单、托盘菜单动作齐全、关窗走 withdraw 而不是 destroy）。真正有逻辑
的是 tray_launcher.py —— 定位、探端口、预检、日志增量、自启命令行 —— 全部在
这里用真 socket / 真子进程跑。

Run with: python tests/_test_tray.py
No network, no credentials. Every file this suite creates lives in a temporary
directory and is removed in a finally block.
"""
import ast
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TRAY_DIR = os.path.join(ROOT, "release", "tray")
sys.path.insert(0, TRAY_DIR)

import tray_icon as icon  # noqa: E402
import tray_launcher as launcher  # noqa: E402
import tray_theme as theme  # noqa: E402


# ------------------------------------------------------------------ 小工具

class _Server(object):
    """一个只在测试里活着的 HTTP 桩，回答固定的 body。"""

    def __init__(self, body=b"", status=b"200 OK", headers=None, silent=False):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.body = body
        self.status = status
        self.headers = headers or {}
        self.silent = silent
        self.seen = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                conn.settimeout(2.0)
                head = b""
                while b"\r\n\r\n" not in head:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    head += chunk
                self.seen.append(head.decode("latin-1"))
                if self.silent:
                    # 接了连接却一言不发：模拟端口被卡住。
                    time.sleep(3)
                    continue
                payload = (b"HTTP/1.1 " + self.status + b"\r\n"
                           b"Content-Type: application/json\r\n"
                           b"Content-Length: " + str(len(self.body)).encode() +
                           b"\r\nConnection: close\r\n\r\n" + self.body)
                conn.sendall(payload)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ------------------------------------------------------------------ 定位

class HomeDirTests(unittest.TestCase):
    def setUp(self):
        self._frozen = launcher.frozen
        self._exe = launcher.exe_path
        self._env = os.environ.pop("WB_HOME", None)
        self._dir = tempfile.TemporaryDirectory(prefix="tray-home-")

    def tearDown(self):
        launcher.frozen = self._frozen
        launcher.exe_path = self._exe
        if self._env is not None:
            os.environ["WB_HOME"] = self._env
        else:
            os.environ.pop("WB_HOME", None)
        self._dir.cleanup()

    def _touch_proxy(self, directory):
        script = os.path.join(directory, launcher.PROXY_SCRIPT)
        os.makedirs(os.path.dirname(script), exist_ok=True)
        with open(script, "w") as fh:
            fh.write("# stub\n")

    def test_exe_sitting_inside_the_package_finds_it(self):
        pkg = os.path.join(self._dir.name, "wb-proxy")
        self._touch_proxy(pkg)
        launcher.frozen = lambda: True
        launcher.exe_path = lambda: os.path.join(pkg, "WorkBuddyTray.exe")
        self.assertEqual(launcher.home_dir(), pkg)

    def test_exe_beside_the_package_folder_finds_it(self):
        pkg = os.path.join(self._dir.name, "wb-proxy")
        self._touch_proxy(pkg)
        launcher.frozen = lambda: True
        launcher.exe_path = lambda: os.path.join(self._dir.name, "WorkBuddyTray.exe")
        self.assertEqual(launcher.home_dir(), pkg)

    def test_env_override_wins(self):
        other = os.path.join(self._dir.name, "elsewhere")
        self._touch_proxy(other)
        launcher.frozen = lambda: True
        launcher.exe_path = lambda: os.path.join(self._dir.name, "WorkBuddyTray.exe")
        os.environ["WB_HOME"] = other
        self.assertEqual(launcher.home_dir(), other)

    def test_nothing_found_is_none_not_a_crash(self):
        launcher.frozen = lambda: True
        launcher.exe_path = lambda: os.path.join(self._dir.name, "WorkBuddyTray.exe")
        self.assertIsNone(launcher.home_dir())


class FindPythonwTests(unittest.TestCase):
    def setUp(self):
        self._frozen = launcher.frozen
        self._exe = launcher.exe_path
        self._which = launcher._which
        self._env = os.environ.pop("WB_HOME", None)
        self._dir = tempfile.TemporaryDirectory(prefix="tray-pyw-")

    def tearDown(self):
        launcher.frozen = self._frozen
        launcher.exe_path = self._exe
        launcher._which = self._which
        if self._env is not None:
            os.environ["WB_HOME"] = self._env
        self._dir.cleanup()

    def test_the_bundled_runtime_beats_anything_on_path(self):
        pkg = os.path.join(self._dir.name, "wb-proxy")
        os.makedirs(os.path.join(pkg, "python"))
        bundled = os.path.join(pkg, "python", "pythonw.exe")
        with open(bundled, "wb") as fh:
            fh.write(b"stub")
        # 有 python/ 还不够：home 的判据始终是 wb/wb_proxy.py 在不在。
        script = os.path.join(pkg, launcher.PROXY_SCRIPT)
        os.makedirs(os.path.dirname(script), exist_ok=True)
        with open(script, "w") as fh:
            fh.write("# stub\n")
        launcher.frozen = lambda: True
        launcher.exe_path = lambda: os.path.join(pkg, "WorkBuddyTray.exe")
        launcher._which = lambda name: "C:/elsewhere/" + name
        self.assertEqual(launcher.find_pythonw(), bundled)

    def test_a_frozen_exe_is_never_its_own_interpreter(self):
        # 冻结时 sys.executable 是 exe；把它当解释器会立刻失败。
        launcher.frozen = lambda: True
        launcher.exe_path = lambda: os.path.join(self._dir.name, "WorkBuddyTray.exe")
        launcher._which = lambda name: None
        os.environ["WB_HOME"] = self._dir.name
        got = launcher.find_pythonw()
        self.assertNotEqual(got, launcher.exe_path())
        self.assertTrue(got is None or "python" in os.path.basename(got).lower())

    def test_path_is_the_last_resort(self):
        launcher.frozen = lambda: True
        launcher.exe_path = lambda: os.path.join(self._dir.name, "WorkBuddyTray.exe")
        launcher._which = lambda name: "C:/py/" + name if name == "pythonw" else None
        os.environ["WB_HOME"] = self._dir.name
        self.assertEqual(launcher.find_pythonw(), "C:/py/pythonw")


# ------------------------------------------------------------------ 探端口

class ProbeTests(unittest.TestCase):
    def test_a_gateway_answers_as_ours(self):
        body = json.dumps({"ok": True, "accounts": 3}).encode()
        srv = _Server(body)
        try:
            state, data = launcher.probe(srv.port, timeout=2.0)
        finally:
            srv.close()
        self.assertEqual(state, "ours")
        self.assertEqual(data["accounts"], 3)

    def test_another_http_service_is_foreign(self):
        body = json.dumps({"service": "something else"}).encode()
        srv = _Server(body)
        try:
            state, _ = launcher.probe(srv.port, timeout=2.0)
        finally:
            srv.close()
        self.assertEqual(state, "foreign")

    def test_a_non_200_is_foreign(self):
        srv = _Server(b"{}", status=b"500 Internal Server Error")
        try:
            state, _ = launcher.probe(srv.port, timeout=2.0)
        finally:
            srv.close()
        self.assertEqual(state, "foreign")

    def test_a_silent_listener_is_reported_as_such(self):
        srv = _Server(b"", silent=True)
        try:
            state, _ = launcher.probe(srv.port, timeout=0.5)
        finally:
            srv.close()
        self.assertEqual(state, "silent")

    def test_nothing_listening_is_free(self):
        state, data = launcher.probe(_free_port(), timeout=1.0)
        self.assertEqual(state, "free")
        self.assertIsNone(data)


# -------------------------------------------------------------- 发现别的实例

class ScanTests(unittest.TestCase):
    """扫描只用来**缩小范围**，判据仍然是 /health 里有没有 accounts。

    测试进程自己就是 python.exe，所以它在 127.0.0.1 上起的桩服务会被进程名
    过滤放进候选，这正是要测的路径。
    """

    @unittest.skipUnless(os.name == "nt", "扫描靠 iphlpapi，只有 Windows 有")
    def test_it_finds_a_gateway_listening_on_another_port(self):
        body = json.dumps({"ok": True, "accounts": 4}).encode()
        srv = _Server(body)
        try:
            found = launcher.list_local_gateways()
        finally:
            srv.close()
        ports = [p for p, _ in found]
        self.assertIn(srv.port, ports)
        data = dict(found)[srv.port]
        self.assertEqual(data["accounts"], 4)

    @unittest.skipUnless(os.name == "nt", "扫描靠 iphlpapi，只有 Windows 有")
    def test_it_ignores_an_http_service_that_is_not_ours(self):
        # 同一个 python 进程在听，但不是网关：进程名放它进来，/health 把它踢掉。
        srv = _Server(json.dumps({"service": "not a gateway"}).encode())
        try:
            ports = [p for p, _ in launcher.list_local_gateways()]
        finally:
            srv.close()
        self.assertNotIn(srv.port, ports)

    @unittest.skipUnless(os.name == "nt", "扫描靠 iphlpapi，只有 Windows 有")
    def test_the_exclude_list_is_honoured(self):
        srv = _Server(json.dumps({"accounts": 1}).encode())
        try:
            ports = [p for p, _ in launcher.list_local_gateways(exclude=(srv.port,))]
        finally:
            srv.close()
        self.assertNotIn(srv.port, ports)

    def test_it_returns_a_list_and_never_raises(self):
        # 面板每秒都会调它，任何异常都会把轮询打断。
        found = launcher.list_local_gateways(exclude=("not-a-port", 0, None))
        self.assertIsInstance(found, list)
        for item in found:
            self.assertEqual(len(item), 2)
            self.assertIsInstance(item[0], int)

    def test_the_result_is_sorted_by_port(self):
        ports = [p for p, _ in launcher.list_local_gateways()]
        self.assertEqual(ports, sorted(ports))

    def test_non_windows_degrades_to_empty(self):
        # Linux 的 CI 腿会 import 这个模块，不能因为 ctypes.windll 不存在就炸。
        real = os.name
        try:
            os.name = "posix"
            self.assertEqual(launcher._tcp_listeners(), [])
            self.assertEqual(launcher.list_local_gateways(), [])
        finally:
            os.name = real


# ------------------------------------------------------------------ 预检

class PreflightTests(unittest.TestCase):
    """退出码是 cmd.exe 的判断条件，面板只负责把它和输出一起带回来。"""

    def _home_with(self, directory, code, text):
        script = os.path.join(directory, launcher.PROXY_SCRIPT)
        os.makedirs(os.path.dirname(script), exist_ok=True)
        with open(script, "w", encoding="utf-8") as fh:
            fh.write("import sys\n")
            fh.write("print(%r)\n" % text)
            fh.write("sys.exit(%d)\n" % code)
        return directory

    def test_the_exit_code_and_output_come_back_verbatim(self):
        with tempfile.TemporaryDirectory(prefix="tray-pre-") as directory:
            self._home_with(directory, 3, "port is free")
            code, out = launcher.preflight(sys.executable, directory, 8799)
        self.assertEqual(code, 3)
        self.assertIn("port is free", out)

    def test_a_refused_start_keeps_its_reason(self):
        with tempfile.TemporaryDirectory(prefix="tray-pre-") as directory:
            self._home_with(directory, 1, "port 8788 is taken by another program")
            code, out = launcher.preflight(sys.executable, directory, 8788)
        self.assertEqual(code, 1)
        self.assertIn("taken by another program", out)

    def test_a_missing_script_is_an_error_not_an_exception(self):
        with tempfile.TemporaryDirectory(prefix="tray-pre-") as directory:
            code, out = launcher.preflight(sys.executable, directory, 8799)
        self.assertNotEqual(code, 3)
        self.assertTrue(out)


# ------------------------------------------------------------------ 日志

class LogsTests(unittest.TestCase):
    def _gateway(self, srv, token="t" * 24):
        gw = launcher.Gateway(home=None, pythonw=None, port=srv.port)
        gw.token = token
        return gw

    def test_since_id_walks_forward(self):
        body = json.dumps({"logs": [{"id": 7, "msg": "a"},
                                    {"id": 9, "msg": "b"}]}).encode()
        srv = _Server(body)
        try:
            gw = self._gateway(srv)
            page = gw.logs(0)
            self.assertEqual([e["id"] for e in page["logs"]], [7, 9])
            gw.logs(9)
        finally:
            srv.close()
        self.assertTrue(any("since_id=9" in req for req in srv.seen))

    def test_the_token_rides_in_the_panel_header(self):
        srv = _Server(json.dumps({"logs": []}).encode())
        try:
            self._gateway(srv).logs(0)
        finally:
            srv.close()
        self.assertTrue(any("X-Panel-Token: " + "t" * 24 in req
                            for req in srv.seen))

    def test_a_dead_session_says_restart_instead_of_relogging(self):
        srv = _Server(b'{"error": "panel password required"}',
                      status=b"401 Unauthorized")
        try:
            gw = self._gateway(srv)
            with self.assertRaises(launcher.PanelSessionLost):
                gw.logs(0)
        finally:
            srv.close()
        # 没有口令可以重登：只发了一次请求，不做无谓的重试。
        self.assertEqual(len(srv.seen), 1)


# ------------------------------------------------------------------ 自启

class AutostartTests(unittest.TestCase):
    def setUp(self):
        self._frozen = launcher.frozen
        self._exe = launcher.exe_path

    def tearDown(self):
        launcher.frozen = self._frozen
        launcher.exe_path = self._exe

    def test_the_frozen_command_points_at_the_exe_with_tray(self):
        launcher.frozen = lambda: True
        launcher.exe_path = lambda: r"C:\Program Files\WB\WorkBuddyTray.exe"
        cmd = launcher.autostart_command()
        self.assertTrue(cmd.startswith('"C:\\Program Files\\WB\\WorkBuddyTray.exe"'))
        self.assertTrue(cmd.endswith("--tray"))

    def test_a_spaced_path_stays_quoted(self):
        launcher.frozen = lambda: True
        launcher.exe_path = lambda: r"C:\my apps\WorkBuddyTray.exe"
        self.assertIn('"C:\\my apps\\WorkBuddyTray.exe"',
                      launcher.autostart_command())

    def test_the_dev_command_runs_the_app_script(self):
        launcher.frozen = lambda: False
        cmd = launcher.autostart_command(script=r"C:\repo\release\tray\tray_app.py")
        self.assertIn("tray_app.py", cmd)
        self.assertTrue(cmd.endswith("--tray"))

    def test_the_dev_command_prefers_pythonw_so_no_console_pops_up(self):
        # 登录时弹一个黑窗口就不叫「静默进托盘」了。同目录有 pythonw 就用它。
        launcher.frozen = lambda: False
        real_isfile = launcher.os.path.isfile
        launcher.os.path.isfile = lambda p: p.lower().endswith("pythonw.exe")
        try:
            cmd = launcher.autostart_command(script=r"C:\repo\tray_app.py")
        finally:
            launcher.os.path.isfile = real_isfile
        self.assertIn("pythonw.exe", cmd.lower())
        self.assertNotIn('"python.exe"', cmd.lower())


# ------------------------------------------------------------------ 配置

class ConfigTests(unittest.TestCase):
    def test_round_trip_and_clamping(self):
        with tempfile.TemporaryDirectory(prefix="tray-cfg-") as home:
            self.assertTrue(launcher.save_config(8799, True, home=home))
            got = launcher.load_config(home=home)
            self.assertEqual(got, {"port": 8799, "lan": True, "theme": "light"})

    def test_a_corrupt_file_falls_back_to_defaults(self):
        with tempfile.TemporaryDirectory(prefix="tray-cfg-") as home:
            path = launcher.config_path(home)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            self.assertEqual(launcher.load_config(home=home),
                             {"port": 8788, "lan": False, "theme": "light"})

    def test_an_out_of_range_port_is_ignored(self):
        with tempfile.TemporaryDirectory(prefix="tray-cfg-") as home:
            path = launcher.config_path(home)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"port": 99999, "lan": False}, fh)
            self.assertEqual(launcher.load_config(home=home)["port"], 8788)


# ------------------------------------------------------------------ 界面文件

class TrayAppSourceTests(unittest.TestCase):
    """界面文件只做静态检查：CI 的 ubuntu 腿没有 tkinter。"""

    @classmethod
    def setUpClass(cls):
        cls.path = os.path.join(TRAY_DIR, "tray_app.py")
        with open(cls.path, encoding="utf-8") as fh:
            cls.text = fh.read()
        cls.tree = ast.parse(cls.text)

    def test_it_imports_only_the_stdlib_and_its_own_module(self):
        allowed = {"os", "queue", "sys", "threading", "time", "tkinter",
                   "ctypes", "winreg", "json", "subprocess", "secrets",
                   "urllib", "socket", "shutil", "math",
                   "tray_icon", "tray_launcher", "tray_theme"}
        got = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                got.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                got.add(node.module.split(".")[0])
        self.assertEqual(sorted(got - allowed), [])

    def test_no_third_party_tray_or_image_library(self):
        for name in ("pystray", "PyQt", "PySide", "PIL", "wx"):
            self.assertNotIn("import " + name, self.text)
            self.assertNotIn("from " + name, self.text)

    def test_the_tray_menu_offers_the_five_actions(self):
        for label in ("显示面板", "打开网页看板", "启动网关", "停止网关",
                      "重启网关", "退出"):
            self.assertIn(label, self.text)

    def test_closing_the_window_hides_it_instead_of_quitting(self):
        # 关窗进托盘是这个功能的全部意义：绑定到 on_close，而 on_close 里
        # 有托盘就走 withdraw，绝不退出。只看 on_close 这一段——quit_app 里
        # 当然会 destroy，那是「退出」菜单的路径。
        self.assertIn('protocol("WM_DELETE_WINDOW", self.on_close)', self.text)
        start = self.text.index("    def on_close(self):")
        end = self.text.index("    def quit_app(self):")
        body = self.text[start:end]
        self.assertIn("withdraw()", body)
        self.assertNotIn("destroy", body)
        self.assertIn("quit_app()", body)      # 没有托盘时的退路

    def test_dpi_awareness_runs_before_the_root_window_exists(self):
        # 迟了 Windows 已经把进程当 DPI-unaware，整窗是位图拉伸出来的。
        body = self.text.split("def main(", 1)[1]
        # main() 里第一处 tk.Tk() 在「已有实例」的提示分支，不参与窗口构建；
        # 真正要紧的是：DPI 声明必须早于主窗口那一行。
        main_root = body.rindex("root = tk.Tk()")
        self.assertLess(body.index("enable_dpi_awareness()"), main_root)

    def test_the_ui_uses_flat_rectangles(self):
        # 矩形按钮：Tk 的 Canvas 没有抗锯齿，圆角必然露阶梯状锯齿，所以按钮
        # 与复选框都走直角。这条钉住「别再把圆角 Canvas 自绘加回来」。
        self.assertIn("class FlatButton(tk.Button)", self.text)
        self.assertIn("class CheckRow(tk.Frame)", self.text)
        self.assertNotIn("class PillButton", self.text)
        self.assertNotIn("ttk.Checkbutton(", self.text)
        # 没有逐像素合成，就没有「布局未完成时画出 1x1」那类坑。
        # 注释里可以提到 PhotoImage，代码里不能真去构造它。
        self.assertNotIn("PhotoImage(", self.text)

    def test_the_dark_mode_is_persisted_and_wired_to_a_button(self):
        self.assertIn("def toggle_mode(self):", self.text)
        self.assertIn("theme=self.mode", self.text)
        self.assertIn('self.mode == "dark"', self.text)

    def test_the_selftest_flag_never_opens_a_window(self):
        # 打包脚本靠 --selftest 判断 exe 真能起；它必须先于任何 Tk 创建返回。
        head = self.text.split("def main(", 1)[1]
        selftest_at = head.index('"--selftest"')
        tk_at = head.index("tk.Tk()")
        self.assertLess(selftest_at, tk_at)

    def test_the_poll_interval_is_converted_to_seconds(self):
        # Event.wait 吃秒、POLL_MS 是毫秒：直接把 POLL_MS 传进去 = 16 分钟才
        # 轮询一次，界面永远停在「正在检查…」。这条钉住那个除法。
        start = self.text.index("def _poll_loop(self):")
        body = self.text[start:start + 700]
        self.assertIn("stop_poll.wait(POLL_MS / 1000.0)", body)

    def test_tk_variables_are_read_on_the_main_thread_only(self):
        # 后台线程里调 lan.get() 会抛 "main thread is not in main loop"，
        # 表现为点「启动」直接报错。所有 .get() 必须留在主线程的回调里。
        for name in ("def start_gateway(self):", "def restart_gateway(self):"):
            start = self.text.index(name)
            end = self.text.index("self._run(", start)
            body = self.text[start:end]
            self.assertIn("self.lan.get()", body)
            self.assertIn("lan = ", body)

    def test_the_tray_pushes_tagged_tuples_like_every_other_producer(self):
        # 队列统一是「(标签, 参数…)」，消费端按 item[0] 分派。托盘这一路曾把
        # queue.put 直接当回调，进去的是裸字符串，item[0] 只取到首字母
        # （"menu" -> "m"），于是右键不出菜单、点托盘唤不回窗口——两条症状
        # 同一个根因。这条钉住「托盘也得包成元组」。
        self.assertNotIn("TrayIcon(self.events.put)", self.text)
        self.assertIn("TrayIcon(lambda", self.text)
        self.assertIn("self.events.put((kind,))", self.text)

    def test_every_queue_producer_pushes_a_tagged_tuple(self):
        # 别只修托盘这一处：任何新生产者漏了元组，都会被静默丢弃。
        puts = [n for n in ast.walk(self.tree)
                if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr == "put"]
        self.assertTrue(puts, "没找到任何 events.put 调用")
        for node in puts:
            if not node.args:
                continue        # put 的是 lambda 参数，不是字面量，跳过
            arg = node.args[0]
            self.assertIsInstance(
                arg, ast.Tuple,
                "events.put 的参数必须是元组（第 %d 行）" % node.lineno)

    def test_the_port_entry_takes_effect_without_pressing_a_button(self):
        # 轮询读的是 gateway.port，而它原先只在点启动/停止/重启时才从输入框
        # 同步——手填端口后界面纹丝不动。trace 就是那条即时通路。
        self.assertIn('self.port.trace_add("write"', self.text)
        start = self.text.index("def _apply_typed_port(self):")
        body = self.text[start:self.text.index("def _show_found(", start)]
        self.assertIn("self.gateway.port = port", body)

    def test_the_port_entry_is_debounced(self):
        # 不防抖的话，输入 8788 会依次切到 8、87、878、8788 四个端口：
        # 每次重置日志位置、重扫、再提示一遍「这是外部启动的」。
        self.assertIn("PORT_DEBOUNCE_MS", self.text)
        self.assertIn("after_cancel(self._port_timer)", self.text)
        start = self.text.index("def _on_port_typed(")
        body = self.text[start:self.text.index("def _apply_typed_port(", start)]
        self.assertNotIn("self.gateway.port = port", body)   # 推迟到防抖之后

    def test_the_scan_only_runs_when_this_port_is_not_ours(self):
        # 本端口正常时没必要扫；不设这道闸就是每秒白跑一次扫描。
        start = self.text.index("def _poll_once(self):")
        body = self.text[start:self.text.index("def _drain(", start)]
        self.assertIn("list_local_gateways", body)
        self.assertIn("if state == \"ours\":", body)
        self.assertIn("SCAN_SECS", body)

    def test_the_found_row_is_consumed_and_can_switch_ports(self):
        # 扫到的东西必须真能点到：事件要有人收，按钮要真去改端口。
        self.assertIn('self.events.put(("found", found))', self.text)
        self.assertIn('elif kind == "found":', self.text)
        start = self.text.index("def _switch_to(self, port):")
        body = self.text[start:start + 400]
        self.assertIn('self.port.set(str(port))', body)

    def test_the_found_row_hides_itself_once_you_switch_to_that_port(self):
        # 切过去之后队列里可能还压着切换前扫到的旧事件；不剔掉当前端口的话，
        # 「检测到 8788」会一直挂在「自己就是 8788」的界面上。
        start = self.text.index("def _show_found(self, ports):")
        body = self.text[start:self.text.index("def _hide_found(", start)]
        self.assertIn("p != self.gateway.port", body)

    def test_an_external_gateway_says_why_the_logs_are_missing(self):
        # 外部启动的实例没有面板会话，/logs 是 401。不能默默空着日志区。
        start = self.text.index("def _note_external(self):")
        body = self.text[start:self.text.index("def _apply_result(", start)]
        self.assertIn("外部启动", body)
        self.assertIn("拿不到日志", body)
        self.assertIn("_external_noted", body)      # 只说一次，不每秒刷

    def test_font_names_are_resolved_before_any_widget_is_built(self):
        # Tk 没有 font stack，族名不存在时静默换字体。所以得自己挑，而且必须
        # 早于 TrayApp：__init__ 第一件事就是 _build()，那时 font= 已经取过值。
        self.assertIn("def resolve_fonts(root):", self.text)
        self.assertNotIn("theme.FONT_UI", self.text)
        self.assertNotIn("theme.FONT_MONO", self.text)
        main = self.text.split("def main(", 1)[1]
        self.assertLess(main.index("resolve_fonts(root)"),
                        main.index("TrayApp(root"))

    def test_the_log_pane_uses_the_ui_font_not_a_monospace_one(self):
        # 等宽族（Consolas / Cascadia / Courier New）都没有中文字形，中文靠
        # 回退画出来，一行里两套字形对不齐——那正是这次要摆脱的东西。
        self.assertNotIn("FONT_MONO", self.text)
        start = self.text.index("self.log = tk.Text(")
        body = self.text[start:start + 400]
        self.assertIn("font=(FONT_UI", body)

    def test_the_tray_menu_uses_the_same_font_as_the_panel(self):
        # tk.Menu 不继承面板字体，不给就是系统默认，跟界面两套字形。
        start = self.text.index("def show_menu(self):")
        body = self.text[start:self.text.index("menu.add_command", start)]
        self.assertIn("font=(FONT_UI", body)


@unittest.skipUnless(os.name == "nt", "GDI 字体查询只有 Windows 有")
class FontCoverageTests(unittest.TestCase):
    """真去问 GDI：栈里挑出来的那个族，到底有没有中文字形。

    前面几条只钉住配置写法，这条才真能抓住「字体没中文字形」——而这正是
    之前 Segoe UI 出问题的原因：字装是装了，一个汉字也没有。
    """

    @classmethod
    def setUpClass(cls):
        import ctypes
        from ctypes import wintypes

        cls.ctypes = ctypes
        cls.wintypes = wintypes
        gdi32 = ctypes.windll.gdi32
        u32 = ctypes.windll.user32

        class LOGFONTW(ctypes.Structure):
            _fields_ = [
                ("lfHeight", wintypes.LONG), ("lfWidth", wintypes.LONG),
                ("lfEscapement", wintypes.LONG), ("lfOrientation", wintypes.LONG),
                ("lfWeight", wintypes.LONG), ("lfItalic", ctypes.c_byte),
                ("lfUnderline", ctypes.c_byte), ("lfStrikeOut", ctypes.c_byte),
                ("lfCharSet", ctypes.c_byte), ("lfOutPrecision", ctypes.c_byte),
                ("lfClipPrecision", ctypes.c_byte), ("lfQuality", ctypes.c_byte),
                ("lfPitchAndFamily", ctypes.c_byte),
                ("lfFaceName", wintypes.WCHAR * 32),
            ]

        cls.LOGFONTW = LOGFONTW
        cls.gdi32 = gdi32
        cls.u32 = u32
        gdi32.CreateFontIndirectW.restype = wintypes.HANDLE
        gdi32.CreateFontIndirectW.argtypes = [ctypes.POINTER(LOGFONTW)]
        gdi32.SelectObject.restype = wintypes.HANDLE
        gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
        gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
        gdi32.GetTextFaceW.argtypes = [wintypes.HDC, ctypes.c_int, wintypes.LPWSTR]
        # 不声明 argtypes 时 HDC 按 c_int 转换，64 位句柄直接 OverflowError。
        gdi32.GetGlyphIndicesW.argtypes = [
            wintypes.HDC, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.POINTER(wintypes.WORD), wintypes.DWORD]
        gdi32.GetGlyphIndicesW.restype = wintypes.DWORD
        u32.GetDC.restype = wintypes.HDC
        u32.GetDC.argtypes = [wintypes.HWND]
        u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]

    def _with_font(self, family, fn):
        """在选定 family 的 DC 上跑 fn(hdc)，收尾一律释放。"""
        lf = self.LOGFONTW()
        lf.lfHeight = -16
        lf.lfCharSet = 1        # DEFAULT_CHARSET
        lf.lfFaceName = family
        hdc = self.u32.GetDC(None)
        hfont = self.gdi32.CreateFontIndirectW(self.ctypes.byref(lf))
        if not hfont:
            self.u32.ReleaseDC(None, hdc)
            return None
        old = self.gdi32.SelectObject(hdc, hfont)
        try:
            return fn(hdc)
        finally:
            self.gdi32.SelectObject(hdc, old)
            self.gdi32.DeleteObject(hfont)
            self.u32.ReleaseDC(None, hdc)

    def _installed(self, family):
        """族不存在时 GDI 会换成别的，取回的 face name 就不等于请求的名字。"""
        def ask(hdc):
            buf = self.ctypes.create_unicode_buffer(64)
            self.gdi32.GetTextFaceW(hdc, 64, buf)
            return buf.value.strip() == family
        return bool(self._with_font(family, ask))

    def _has_cjk(self, family, text="网关控制台日志"):
        def ask(hdc):
            for ch in text:
                buf = (self.wintypes.WORD * 1)()
                self.gdi32.GetGlyphIndicesW(hdc, ch, 1, buf, 0x0001)
                if buf[0] == 0xFFFF:
                    return False
            return True
        return bool(self._with_font(family, ask))

    def test_the_first_installed_ui_family_really_draws_chinese(self):
        chosen = next((f for f in theme.UI_STACK if self._installed(f)), None)
        self.assertIsNotNone(chosen, "UI_STACK 里没有一个族真的装了")
        self.assertTrue(self._has_cjk(chosen),
                        "%s 装了但没有中文字形，中文会由系统回退字体画" % chosen)

    def test_the_first_installed_bold_family_really_draws_chinese(self):
        chosen = next((f for f in theme.UI_BOLD_STACK if self._installed(f)), None)
        self.assertIsNotNone(chosen, "UI_BOLD_STACK 里没有一个族真的装了")
        self.assertTrue(self._has_cjk(chosen),
                        "%s 装了但没有中文字形" % chosen)

    def test_the_probe_reports_sego_ui_as_cjk_less(self):
        # 反向对照：证明上面两条断言不是恒真。Segoe UI 是这次换掉的字体，
        # 它装是装了，但一个汉字都没有。
        self.assertTrue(self._installed("Segoe UI"))
        self.assertFalse(self._has_cjk("Segoe UI"))


class StopScopeTests(unittest.TestCase):
    """面板只能停本端口那一个网关。

    stop-wb-proxy.bat 是「全杀」，面板在 8799 上点停止却把 8788 上别人在用的
    网关一起杀掉就是事故。这条钉住 PowerShell 脚本里那个端口比对。
    """

    def test_the_kill_script_matches_the_port_and_defaults_to_8788(self):
        calls = []
        real_run = launcher.subprocess.run

        class _Done(object):
            returncode = 0

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return _Done()

        launcher.subprocess.run = fake_run
        try:
            gw = launcher.Gateway(port=8799)
            gw._kill_external()
        finally:
            launcher.subprocess.run = real_run

        self.assertEqual(len(calls), 1)
        script = calls[0][-1]
        self.assertIn("$want = 8799", script)
        self.assertIn("--port", script)
        self.assertIn("$port -eq $want", script)
        self.assertIn("8788", script)      # 没写 --port 的按默认端口算
        # 不许退化成「匹配到就全杀」的老写法。
        self.assertNotIn("if ($p) { $p | ForEach-Object { Stop-Process", script)


class ThemeTests(unittest.TestCase):
    """tray_theme 是纯数据模块：CI 的 ubuntu 腿没有 tkinter，靠它来验配色。

    这些不是快照断言——对比度是按 WCAG 公式真算出来的，谁把某个色值改坏都会红。
    """

    def test_the_module_imports_nothing_at_all(self):
        # 没有 import 才保证它能在没有 tkinter 的机器上被真正 import。
        path = os.path.join(TRAY_DIR, "tray_theme.py")
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        imports = [n for n in ast.walk(tree)
                   if isinstance(n, (ast.Import, ast.ImportFrom))]
        self.assertEqual(imports, [])

    def test_both_modes_carry_exactly_the_same_keys(self):
        # 少一个键 = 深色下某个控件掉回默认灰，这种问题很难在浅色截图里发现。
        self.assertEqual(sorted(theme.LIGHT), sorted(theme.DARK))
        self.assertTrue(theme.LIGHT)

    def test_contrast_meets_wcag_aa_for_every_pair_the_ui_uses(self):
        for name, toks in (("light", theme.LIGHT), ("dark", theme.DARK)):
            pairs = [
                ("--fg", "--bg", 7.0),
                ("--dim", "--bg", 4.5),
                ("--accent", "--bg", 4.5),
                ("--on-accent", "--accent", 4.5),
                ("--bad", "--bg", 4.5),
                ("--warn", "--bg", 4.5),
                ("--fg", "--panel", 7.0),
                ("--dim", "--panel2", 4.5),
            ]
            for fg, bg, floor in pairs:
                ratio = theme.contrast(toks[fg], toks[bg])
                self.assertGreaterEqual(
                    ratio, floor,
                    "%s: %s on %s 只有 %.2f:1（要求 %.1f）" % (name, fg, bg, ratio, floor))

    def test_tokens_never_raise_on_junk(self):
        self.assertIs(theme.tokens("dark"), theme.DARK)
        self.assertIs(theme.tokens("DARK"), theme.DARK)
        self.assertIs(theme.tokens(" dark "), theme.DARK)
        for junk in ("", None, "purple", 0, [], {}):
            self.assertIs(theme.tokens(junk), theme.LIGHT)

    def test_font_scale_is_clamped(self):
        self.assertAlmostEqual(theme.font_scale(96), 1.0)
        self.assertAlmostEqual(theme.font_scale(120), 1.25)
        self.assertAlmostEqual(theme.font_scale(144), 1.5)
        self.assertAlmostEqual(theme.font_scale(0), 1.0)
        self.assertAlmostEqual(theme.font_scale(-96), 1.0)
        self.assertAlmostEqual(theme.font_scale(None), 1.0)
        self.assertAlmostEqual(theme.font_scale(10000), 3.0)

    def test_contrast_rejects_what_it_cannot_parse(self):
        self.assertEqual(theme.contrast("rgba(0,0,0,.5)", "#ffffff"), 0.0)
        self.assertEqual(theme.contrast("#fff", "#ffffff"), 0.0)

    def test_every_font_stack_leads_with_a_cjk_capable_family(self):
        # Segoe UI 和 Consolas 一个汉字都没有：之前界面上的中文全是系统回退
        # 字体画的，跟英文的字重/基线/x-height 都对不齐。栈头必须是真带中文字形
        # 的族，否则等于没换。
        cjk_capable = {"Noto Sans SC", "Noto Sans SC Medium", "Microsoft YaHei UI",
                       "等线", "SimSun", "新宋体", "黑体"}
        for name in ("UI_STACK", "UI_BOLD_STACK"):
            stack = getattr(theme, name)
            self.assertTrue(stack, "%s 是空的" % name)
            self.assertIn(stack[0], cjk_capable,
                          "%s 的头一项 %r 没有中文字形" % (name, stack[0]))

    def test_every_font_stack_ends_with_a_windows_fallback(self):
        # 栈里每一层都可能没装；最后一项要是 Windows 必然存在的族。
        guaranteed = {"Segoe UI", "Courier New"}
        for name in ("UI_STACK", "UI_BOLD_STACK"):
            self.assertIn(getattr(theme, name)[-1], guaranteed,
                          "%s 的兜底 %r 不是必然存在的族"
                          % (name, getattr(theme, name)[-1]))

    def test_the_font_stacks_have_no_duplicates(self):
        # 重复项说明写错了，挑的时候会白跳一次，也让人以为有两个候选。
        for name in ("UI_STACK", "UI_BOLD_STACK"):
            stack = getattr(theme, name)
            self.assertEqual(len(stack), len(set(stack)), "%s 里有重复" % name)

    def test_there_is_no_separate_monospace_stack(self):
        # 日志区改用界面字体了。留着 MONO_STACK 会让人以为还有个等宽通路，
        # 实际上没人引用——等宽族全都没有中文字形，那正是要摆脱的东西。
        self.assertFalse(hasattr(theme, "MONO_STACK"))


class ThemePersistenceTests(unittest.TestCase):
    def test_theme_survives_a_save_that_does_not_mention_it(self):
        # 启动/停止网关时调的是 save_config(port, lan)，不带 theme；
        # 如果它整份重写，用户选的深色会在点一次启动后悄悄变回浅色。
        with tempfile.TemporaryDirectory(prefix="tray-theme-") as home:
            launcher.save_config(8799, True, theme="dark", home=home)
            self.assertEqual(launcher.load_config(home=home)["theme"], "dark")
            launcher.save_config(8788, False, home=home)
            got = launcher.load_config(home=home)
            self.assertEqual(got["theme"], "dark")
            self.assertEqual(got["port"], 8788)
            self.assertFalse(got["lan"])

    def test_an_unknown_theme_falls_back_to_light(self):
        with tempfile.TemporaryDirectory(prefix="tray-theme-") as home:
            launcher.save_config(8788, False, theme="purple", home=home)
            self.assertEqual(launcher.load_config(home=home)["theme"], "light")

    def test_a_missing_theme_key_defaults_to_light(self):
        with tempfile.TemporaryDirectory(prefix="tray-theme-") as home:
            path = launcher.config_path(home)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"port": 8788, "lan": False}, fh)
            self.assertEqual(launcher.load_config(home=home)["theme"], "light")


class IconTests(unittest.TestCase):
    """图标像素只有一份来源：托盘那颗 HICON 与嵌进 exe 的 ICO 必须同源。

    之前是两份独立实现（tray_app._make_icon 与 build._pixels），数值碰巧一致，
    但改一边就不一致——「托盘一个图标、任务栏另一个」正是这么来的。
    """

    def test_the_module_imports_nothing_platform_specific(self):
        # 它要被冻结进 exe、被构建脚本引用、被 Linux 的 CI 腿 import。
        path = os.path.join(TRAY_DIR, "tray_icon.py")
        with open(path, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertEqual(sorted(imported - {"math"}), [])

    def test_pixels_have_the_requested_size_and_alpha(self):
        for size in (16, 32, 64):
            rows = icon.pixels(size)
            self.assertEqual(len(rows), size)
            for row in rows:
                self.assertEqual(len(row), size)
                for r, g, b, a in row:
                    for channel in (r, g, b, a):
                        self.assertGreaterEqual(channel, 0)
                        self.assertLessEqual(channel, 255)
            # 四角透明（圆角方底），中心不透明。
            self.assertEqual(rows[0][0][3], 0)
            self.assertEqual(rows[0][-1][3], 0)
            self.assertEqual(rows[size // 2][size // 2][3], 255)

    def test_pixels_are_antialiased_at_the_edge(self):
        # 边上必须有半透明像素；全 0 或全 255 就是硬边，会露阶梯。
        rows = icon.pixels(64)
        partial = [a for row in rows for (_, _, _, a) in row if 0 < a < 255]
        self.assertTrue(partial, "边缘没有任何半透明像素，说明没做抗锯齿")

    def test_pixels_never_raise_on_junk_sizes(self):
        self.assertEqual(icon.pixels(0), [])
        self.assertEqual(icon.pixels(-4), [])

    def test_the_foreground_is_drawn_in_the_middle(self):
        # 白色门柱 + 箭头必须出现在中心区域，否则就是一片空底色。
        rows = icon.pixels(32)
        whites = 0
        for y in range(8, 24):
            for x in range(8, 24):
                r, g, b, a = rows[y][x]
                if a > 200 and r > 200 and g > 200 and b > 200:
                    whites += 1
        self.assertGreater(whites, 20, "中间没有白色笔画")

    def test_the_tray_and_the_exe_share_one_pixel_source(self):
        with open(os.path.join(TRAY_DIR, "tray_app.py"), encoding="utf-8") as fh:
            text = fh.read()
        start = text.index("def _make_icon(self")
        body = text[start:text.index("def apply_to_window", start)]
        self.assertIn("icon.pixels(size)", body)
        self.assertNotIn("in_triangle", body)

        with open(os.path.join(TRAY_DIR, "build.py"), encoding="utf-8") as fh:
            builder = fh.read()
        self.assertIn("import tray_icon as icon", builder)
        self.assertNotIn("def _pixels", builder)

    def test_the_window_icon_is_set_from_the_tray_handle(self):
        # 不设 WM_SETICON 的话 WM_GETICON 返回 0，任务栏回退到 exe 资源。
        with open(os.path.join(TRAY_DIR, "tray_app.py"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("def apply_to_window(self, root):", text)
        start = text.index("def apply_to_window(self, root):")
        body = text[start:text.index("def balloon(", start)]
        self.assertIn("0x0080", body)          # WM_SETICON
        self.assertIn("GetAncestor", body)     # winfo_id 是内部子窗口
        self.assertIn("apply_to_window(self.root)", text)


class BuildScriptTests(unittest.TestCase):
    def test_the_icon_writer_produces_a_valid_ico(self):
        sys.path.insert(0, TRAY_DIR)
        import build as builder
        with tempfile.TemporaryDirectory(prefix="tray-ico-") as directory:
            path = builder.write_icon(os.path.join(directory, "tray.ico"))
            with open(path, "rb") as fh:
                blob = fh.read()
        self.assertEqual(blob[:4], b"\x00\x00\x01\x00")   # ICONDIR + type=icon
        self.assertGreater(len(blob), 32 * 32 * 4)

    def test_the_ico_carries_every_size_windows_asks_for(self):
        # 只给 32px 的话，100% 缩放的任务栏会把它缩小、糊一层。
        import struct as _struct
        sys.path.insert(0, TRAY_DIR)
        import build as builder
        with tempfile.TemporaryDirectory(prefix="tray-ico-") as directory:
            path = builder.write_icon(os.path.join(directory, "tray.ico"))
            with open(path, "rb") as fh:
                blob = fh.read()
        count = _struct.unpack("<H", blob[4:6])[0]
        self.assertEqual(count, len(icon.SIZES))
        got = []
        for i in range(count):
            entry = blob[6 + 16 * i:6 + 16 * (i + 1)]
            got.append(_struct.unpack("<B", entry[:1])[0])
        self.assertEqual(got, list(icon.SIZES))

    def test_the_pyinstaller_version_is_pinned(self):
        sys.path.insert(0, TRAY_DIR)
        import build as builder
        self.assertRegex(builder.PYINSTALLER, r"^\d+\.\d+\.\d+$")


if __name__ == "__main__":
    unittest.main()
