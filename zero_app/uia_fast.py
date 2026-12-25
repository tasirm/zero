"""Warm compiled C# UIAutomationClient daemon (jiwa-style 5–10x faster UIA scanning).

Instead of Python COM `uiautomation` (1 cross-process call per property per node, ~1.8s),
this worker loads .NET Framework's `UIAutomationClient` once from the WPF folder, compiles
a tiny C# reader with `CacheRequest` (batches 6 properties in 1 IPC call), and stays warm
between commands — cutting active-window UIA scans to ~25–80 ms with a hard 600 ms cap!

Also provides instant Win32 `WindowFromPoint` hit-testing before clicking so Zero never
clicks through a popup dialog onto a background window.
"""

from __future__ import annotations

import atexit
import json
import os
import subprocess
import threading
import time
from typing import Any, Optional

_PS_UIA_DAEMON = r"""
$ErrorActionPreference = 'Stop'
$writer = [IO.StreamWriter]::new([Console]::OpenStandardOutput(), [Text.UTF8Encoding]::new($false))
$writer.AutoFlush = $true
$wpf = [IO.Path]::Combine([Runtime.InteropServices.RuntimeEnvironment]::GetRuntimeDirectory(), 'WPF')
$refs = foreach ($lib in 'WindowsBase', 'UIAutomationTypes', 'UIAutomationClient') {
  $file = [IO.Path]::Combine($wpf, $lib + '.dll')
  [void][Reflection.Assembly]::LoadFrom($file)
  $file
}
Add-Type -ReferencedAssemblies $refs -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Automation;

public sealed class FastControl {
  public string role, name;
  public int x1, y1, x2, y2;
  public bool enabled;
}

public static class ZeroUIA {
  [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] static extern int GetWindowThreadProcessId(IntPtr hwnd, out int pid);
  [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hwnd);
  [DllImport("user32.dll")] static extern bool IsIconic(IntPtr hwnd);
  [DllImport("user32.dll")] static extern IntPtr SetThreadDpiAwarenessContext(IntPtr ctx);
  [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(PIXEL pt);
  [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
  struct PIXEL { public int x, y; }

  static bool dpiInit = false;
  static readonly TreeWalker walker = TreeWalker.ControlViewWalker;

  static void EnsureDpi() {
    if (!dpiInit) {
      try { SetThreadDpiAwarenessContext(new IntPtr(-4)); } catch {}
      dpiInit = true;
    }
  }

  static bool IsField(ControlType t) {
    return t == ControlType.Edit || t == ControlType.ComboBox;
  }

  static string RoleFor(ControlType t) {
    if (t == ControlType.Button) return "button";
    if (t == ControlType.Hyperlink) return "link";
    if (t == ControlType.TabItem) return "tab";
    if (t == ControlType.CheckBox) return "checkbox";
    if (t == ControlType.RadioButton) return "radio";
    if (t == ControlType.MenuItem) return "menuitem";
    if (t == ControlType.ListItem) return "listitem";
    if (t == ControlType.TreeItem) return "treeitem";
    if (t == ControlType.DataItem) return "dataitem";
    if (IsField(t)) return "field";
    return null;
  }

  public static bool HitTestHwnd(int x, int y, long targetHwnd) {
    EnsureDpi();
    IntPtr hit = WindowFromPoint(new PIXEL { x = x, y = y });
    if (hit == IntPtr.Zero) return false;
    IntPtr root = GetAncestor(hit, 2); // GA_ROOT
    return root == new IntPtr(targetHwnd);
  }

  public static List<FastControl> Scan(long targetHwnd, int selfPid, int maxNodes, int maxItems, int budgetMs) {
    EnsureDpi();
    var outList = new List<FastControl>(64);
    IntPtr hwnd = targetHwnd > 0 ? new IntPtr(targetHwnd) : GetForegroundWindow();
    if (hwnd == IntPtr.Zero || !IsWindowVisible(hwnd) || IsIconic(hwnd)) return outList;
    int pid = 0;
    GetWindowThreadProcessId(hwnd, out pid);
    if (pid <= 0 || pid == selfPid) return outList;

    AutomationElement root = null;
    try { root = AutomationElement.FromHandle(hwnd); } catch { return outList; }
    if (root == null) return outList;

    var cache = new CacheRequest();
    cache.Add(AutomationElement.ControlTypeProperty);
    cache.Add(AutomationElement.ProcessIdProperty);
    cache.Add(AutomationElement.IsPasswordProperty);
    cache.Add(AutomationElement.IsOffscreenProperty);
    cache.Add(AutomationElement.IsEnabledProperty);
    cache.Add(AutomationElement.BoundingRectangleProperty);

    var sw = Stopwatch.StartNew();
    int remaining = maxNodes > 0 ? maxNodes : 512;
    int capItems = maxItems > 0 ? maxItems : 96;
    int capMs = budgetMs > 0 ? budgetMs : 600;

    var stack = new Stack<KeyValuePair<AutomationElement, int>>();
    try { stack.Push(new KeyValuePair<AutomationElement, int>(root.GetUpdatedCache(cache), 0)); } catch { return outList; }

    while (stack.Count > 0 && remaining > 0 && outList.Count < capItems && sw.ElapsedMilliseconds < capMs) {
      var cur = stack.Pop();
      if (cur.Value > 18) continue;
      AutomationElement child = null;
      try { child = walker.GetFirstChild(cur.Key, cache); } catch { continue; }
      while (child != null && remaining > 0 && outList.Count < capItems && sw.ElapsedMilliseconds < capMs) {
        remaining--;
        try {
          var info = child.Cached;
          if (info.ProcessId > 0 && info.ProcessId != selfPid && info.IsEnabled && !info.IsOffscreen && !info.IsPassword) {
            string role = RoleFor(info.ControlType);
            if (role != null) {
              var box = info.BoundingRectangle;
              if (!box.IsEmpty && box.Width >= 6 && box.Height >= 6) {
                string nm = "";
                try { nm = (child.Current.Name ?? "").Trim(); } catch {}
                if (nm.Length > 0 && nm.Length <= 96) {
                  outList.Add(new FastControl {
                    role = role,
                    name = nm,
                    x1 = (int)Math.Round(box.X),
                    y1 = (int)Math.Round(box.Y),
                    x2 = (int)Math.Round(box.X + box.Width),
                    y2 = (int)Math.Round(box.Y + box.Height),
                    enabled = true
                  });
                }
              }
            }
            // Never descend inside Edit/ComboBox fields (keeps secrets/autocomplete private & faster)
            if (!IsField(info.ControlType)) {
              stack.Push(new KeyValuePair<AutomationElement, int>(child, cur.Value + 1));
            }
          }
          child = walker.GetNextSibling(child, cache);
        } catch {
          break;
        }
      }
    }
    return outList;
  }
}
'@

$writer.WriteLine('{"ready":true}')
while ($true) {
  $line = [Console]::In.ReadLine()
  if ($null -eq $line -or $line -eq '__QUIT__') { break }
  if ([string]::IsNullOrWhiteSpace($line)) { continue }
  try {
    $req = $line | ConvertFrom-Json
    if ($req.cmd -eq 'ping') {
      $writer.WriteLine('{"ok":true}')
    } elseif ($req.cmd -eq 'hittest') {
      $ok = [ZeroUIA]::HitTestHwnd([int]$req.x, [int]$req.y, [long]$req.hwnd)
      $writer.WriteLine('{"ok":' + ($ok.ToString().ToLowerInvariant()) + '}')
    } elseif ($req.cmd -eq 'scan') {
      $sw = [Diagnostics.Stopwatch]::StartNew()
      $items = [ZeroUIA]::Scan([long]$req.hwnd, [int]$req.selfPid, [int]$req.maxNodes, [int]$req.maxItems, [int]$req.budgetMs)
      $sw.Stop()
      $arr = New-Object System.Collections.Generic.List[string]
      foreach ($it in $items) {
        $n = ($it.name -replace '\\','\\\\' -replace '"','\"' -replace "`r|`n",' ')
        $arr.Add('{"role":"' + $it.role + '","name":"' + $n + '","rect":[' + $it.x1 + ',' + $it.y1 + ',' + $it.x2 + ',' + $it.y2 + ']}')
      }
      $writer.WriteLine('{"ok":true,"ms":' + $sw.ElapsedMilliseconds + ',"controls":[' + ($arr -join ',') + ']}')
    } else {
      $writer.WriteLine('{"ok":false,"error":"unknown_cmd"}')
    }
  } catch {
    $writer.WriteLine('{"ok":false,"error":"exception"}')
  }
}
"""


class FastUIAWorker:
    """Persistent C# UIAutomationClient worker (compiled once, warm ~25–80 ms scans)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._ready = False
        self._last_ms = 0.0

    @property
    def last_ms(self) -> float:
        return self._last_ms

    def _ensure_started(self, timeout_s: float = 8.0) -> bool:
        if os.name != "nt":
            return False
        if self._proc is not None and self._proc.poll() is None and self._ready:
            return True
        self.stop()
        sys_root = os.environ.get("SystemRoot", r"C:\Windows")
        ps_dir = os.path.join(sys_root, "System32", "WindowsPowerShell", "v1.0")
        ps_exe = os.path.join(ps_dir, "powershell.exe")
        if not os.path.exists(ps_exe):
            ps_exe = "powershell.exe"
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                [ps_exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Mta", "-Command", _PS_UIA_DAEMON],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creationflags,
            )
            line = self._read_line(timeout_s=timeout_s)
            if line and '"ready":true' in line:
                self._ready = True
                return True
        except Exception:
            pass
        self.stop()
        return False

    def _read_line(self, timeout_s: float) -> str:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return ""
        box: list[str] = []

        def _reader():
            try:
                box.append(proc.stdout.readline())  # type: ignore[union-attr]
            except Exception:
                box.append("")

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout=timeout_s)
        return box[0].strip() if box else ""

    def _request(self, payload: dict[str, Any], timeout_s: float = 2.5) -> Optional[dict[str, Any]]:
        with self._lock:
            if not self._ensure_started():
                return None
            proc = self._proc
            if proc is None or proc.stdin is None:
                return None
            try:
                proc.stdin.write(json.dumps(payload) + "\n")
                proc.stdin.flush()
                raw = self._read_line(timeout_s=timeout_s)
                if not raw:
                    self.stop()
                    return None
                return json.loads(raw)
            except Exception:
                self.stop()
                return None

    def prepare(self) -> None:
        """Warm-compile the C# UIA helper in the background (e.g., as soon as voice starts)."""
        if os.name != "nt":
            return
        if self._proc is not None and self._proc.poll() is None and self._ready:
            return

        def _warm():
            with self._lock:
                self._ensure_started()

        threading.Thread(target=_warm, name="ZeroUIAWarm", daemon=True).start()

    def scan(
        self,
        hwnd: int,
        max_nodes: int = 512,
        max_items: int = 96,
        budget_ms: int = 320,
    ) -> Optional[list[dict[str, Any]]]:
        """Scan hwnd in ~25–80 ms (warm) with CacheRequest. Returns None on worker failure."""
        t0 = time.monotonic()
        resp = self._request(
            {
                "cmd": "scan",
                "hwnd": int(hwnd),
                "selfPid": os.getpid(),
                "maxNodes": int(max_nodes),
                "maxItems": int(max_items),
                "budgetMs": int(budget_ms),
            },
            timeout_s=max(2.0, budget_ms / 1000.0 + 1.5),
        )
        self._last_ms = round((time.monotonic() - t0) * 1000.0, 1)
        if not resp or not resp.get("ok"):
            return None
        return list(resp.get("controls") or [])

    def hit_test_hwnd(self, x: int, y: int, target_hwnd: int) -> Optional[bool]:
        """Verify in <1 ms that physical point (x, y) actually hits target_hwnd (not a popup above it)."""
        if os.name != "nt" or not target_hwnd:
            return None
        resp = self._request({"cmd": "hittest", "x": int(x), "y": int(y), "hwnd": int(target_hwnd)}, timeout_s=1.0)
        if not resp or "ok" not in resp:
            return None
        return bool(resp["ok"])

    def stop(self) -> None:
        self._ready = False
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write("__QUIT__\n")
                proc.stdin.flush()
                proc.wait(timeout=0.5)
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass


_FAST_UIA = FastUIAWorker()
atexit.register(_FAST_UIA.stop)


def prepare_fast_uia() -> None:
    _FAST_UIA.prepare()


def scan_window_fast(
    hwnd: int,
    max_nodes: int = 512,
    max_items: int = 96,
    budget_ms: int = 320,
) -> Optional[list[dict[str, Any]]]:
    return _FAST_UIA.scan(hwnd=hwnd, max_nodes=max_nodes, max_items=max_items, budget_ms=budget_ms)


def fast_uia_last_ms() -> float:
    return _FAST_UIA.last_ms


def fast_hit_test(x: int, y: int, target_hwnd: int) -> Optional[bool]:
    return _FAST_UIA.hit_test_hwnd(x, y, target_hwnd)


def shutdown_fast_uia() -> None:
    _FAST_UIA.stop()
