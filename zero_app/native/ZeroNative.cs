// Zero Native Windows UIA Helper (compiled once via Framework64 csc.exe — zero PowerShell, zero AV blocks!)
// Provides hard-deadline bounded CacheRequest UIA scanning, Document-first Chromium/Edge/Gmail FindByName,
// browser tab strip inspection, Desktop SysListView32 icon enumeration, FocusedElement/SecureFocus checks,
// Win32 WindowFromPoint hit-testing, and local Gmail draft recipient verification.

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows;
using System.Windows.Automation;

public sealed class FastControl {
  public string role, name;
  public int x1, y1, x2, y2;
  public bool? selected;
}

internal static class MiniJson {
  // Ultra-fast minimal flat-object JSON reader (zero reflection / PowerShell overhead).
  public static string GetString(string json, string key, string defVal) {
    var m = Regex.Match(json, "\"" + Regex.Escape(key) + "\"\\s*:\\s*\"((?:\\\\.|[^\"\\\\])*)\"");
    if (!m.Success) return defVal;
    return Regex.Unescape(m.Groups[1].Value);
  }
  public static long GetLong(string json, string key, long defVal) {
    var m = Regex.Match(json, "\"" + Regex.Escape(key) + "\"\\s*:\\s*(-?\\d+)");
    long v;
    return (m.Success && long.TryParse(m.Groups[1].Value, out v)) ? v : defVal;
  }
  public static string Esc(string s) {
    if (string.IsNullOrEmpty(s)) return "";
    var sb = new StringBuilder(s.Length + 8);
    foreach (char c in s) {
      if (c == '\\') sb.Append("\\\\");
      else if (c == '"') sb.Append("\\\"");
      else if (c == '\r' || c == '\n' || c == '\t') sb.Append(' ');
      else if (c >= ' ') sb.Append(c);
    }
    return sb.ToString();
  }
}

public static class ZeroNative {
  [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] static extern int GetWindowThreadProcessId(IntPtr hwnd, out int pid);
  [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hwnd);
  [DllImport("user32.dll")] static extern bool IsIconic(IntPtr hwnd);
  [DllImport("user32.dll")] static extern IntPtr SetThreadDpiAwarenessContext(IntPtr ctx);
  [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(PIXEL pt);
  [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr FindWindowW(string cls, string title);
  [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern IntPtr FindWindowExW(IntPtr parent, IntPtr after, string cls, string title);
  struct PIXEL { public int x, y; }

  static readonly TreeWalker walker = TreeWalker.ControlViewWalker;
  static readonly Regex AddrRe = new Regex(@"[a-zA-Z0-9._%+'-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", RegexOptions.Compiled);
  static readonly Regex HiddenRcptRe = new Regex(@"(\+\s*\d+\b(?!@)|\d+ (more|others)\b|undisclosed recipients)", RegexOptions.IgnoreCase | RegexOptions.Compiled);

  static void InitDpi() {
    try { SetThreadDpiAwarenessContext(new IntPtr(-4)); } catch {}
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

  static Condition InteractiveCondition() {
    return new OrCondition(
      new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button),
      new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Edit),
      new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.ComboBox),
      new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Hyperlink),
      new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.TabItem),
      new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.MenuItem),
      new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.ListItem),
      new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.TreeItem),
      new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.CheckBox),
      new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.RadioButton)
    );
  }

  static readonly CacheRequest ScanCache = CreateScanCache();
  static CacheRequest CreateScanCache() {
    var c = new CacheRequest();
    c.Add(AutomationElement.ControlTypeProperty);
    c.Add(AutomationElement.ProcessIdProperty);
    c.Add(AutomationElement.IsPasswordProperty);
    c.Add(AutomationElement.IsOffscreenProperty);
    c.Add(AutomationElement.IsEnabledProperty);
    c.Add(AutomationElement.BoundingRectangleProperty);
    c.Add(AutomationElement.NameProperty);
    return c;
  }

  static readonly object BgLock = new object();
  static Thread BgThread;
  static AutoResetEvent BgStart = new AutoResetEvent(false);
  static ManualResetEventSlim BgDone = new ManualResetEventSlim(false);
  static Func<string> BgWork;
  static string BgResult;

  // Persistent MTA worker thread (zero per-call Thread creation overhead!) with hard wall-clock deadline cap!
  static string RunBounded(int maxMs, Func<string> fn, string fallbackJson) {
    lock (BgLock) {
      if (BgThread == null || !BgThread.IsAlive) {
        BgThread = new Thread(() => {
          InitDpi();
          while (true) {
            BgStart.WaitOne();
            try {
              var work = BgWork;
              BgResult = work != null ? work() : null;
            } catch {
              BgResult = null;
            } finally {
              BgDone.Set();
            }
          }
        }) { IsBackground = true };
        BgThread.SetApartmentState(ApartmentState.MTA);
        BgThread.Start();
      }
      BgDone.Reset();
      BgResult = null;
      BgWork = fn;
      BgStart.Set();
      if (BgDone.Wait(Math.Max(80, maxMs)) && BgResult != null) {
        return BgResult;
      }
      // If UIA call hung past deadline, abandon that hung thread cleanly so future requests never stall.
      BgThread = null;
      return fallbackJson;
    }
  }

  static string HitTest(int x, int y, long targetHwnd) {
    IntPtr hit = WindowFromPoint(new PIXEL { x = x, y = y });
    if (hit == IntPtr.Zero) return "{\"ok\":false}";
    IntPtr root = GetAncestor(hit, 2);
    return "{\"ok\":" + (root == new IntPtr(targetHwnd) ? "true" : "false") + "}";
  }

  static string SecureFocus(int selfPid) {
    try {
      var f = AutomationElement.FocusedElement;
      if (f == null || f.Current.ProcessId == selfPid) return "{\"ok\":true,\"secure\":false}";
      return "{\"ok\":true,\"secure\":" + (f.Current.IsPassword ? "true" : "false") + "}";
    } catch { return "{\"ok\":true,\"secure\":false}"; }
  }

  static string FocusedInfo(int selfPid) {
    try {
      var f = AutomationElement.FocusedElement;
      if (f == null || f.Current.ProcessId == selfPid) return "{\"ok\":false}";
      bool isField = IsField(f.Current.ControlType);
      bool isPw = f.Current.IsPassword;
      string nm = isPw ? "" : (f.Current.Name ?? "").Trim();
      if (nm.Length > 64) nm = nm.Substring(0, 64);
      string role = RoleFor(f.Current.ControlType) ?? "";
      return "{\"ok\":true,\"is_field\":" + (isField ? "true" : "false") +
        ",\"is_password\":" + (isPw ? "true" : "false") +
        ",\"role\":\"" + role + "\",\"name\":\"" + MiniJson.Esc(nm) + "\"}";
    } catch { return "{\"ok\":false}"; }
  }

  static int[] BoxCenter(Rect r) {
    if (r.IsEmpty || r.Width < 3 || r.Height < 3) return null;
    return new int[] { (int)Math.Round(r.X + r.Width / 2), (int)Math.Round(r.Y + r.Height / 2) };
  }

  static AutomationElement FindTabStrip(AutomationElement parent, int depth, ref int budget) {
    if (depth >= 20 || budget <= 0) return null;
    AutomationElement c = null;
    try { c = walker.GetFirstChild(parent); } catch { return null; }
    while (c != null && budget-- > 0) {
      try {
        var t = c.Current.ControlType;
        if (t == ControlType.Document || t == ControlType.ToolBar || IsField(t) || t == ControlType.Button) {
          c = walker.GetNextSibling(c);
          continue;
        }
        if (t == ControlType.Tab) return c;
        var found = FindTabStrip(c, depth + 1, ref budget);
        if (found != null) return found;
        c = walker.GetNextSibling(c);
      } catch { break; }
    }
    return null;
  }

  static string BrowserTabs(long targetHwnd, int selfPid) {
    IntPtr hwnd = targetHwnd > 0 ? new IntPtr(targetHwnd) : GetForegroundWindow();
    if (hwnd == IntPtr.Zero) return "{\"ok\":true,\"tabs\":[]}";
    AutomationElement root = null;
    try { root = AutomationElement.FromHandle(hwnd); } catch { return "{\"ok\":true,\"tabs\":[]}"; }
    if (root == null || root.Current.ProcessId == selfPid) return "{\"ok\":true,\"tabs\":[]}";
    int budget = 360;
    var strip = FindTabStrip(root, 0, ref budget);
    if (strip == null) return "{\"ok\":true,\"tabs\":[]}";
    var cache = new CacheRequest();
    cache.Add(AutomationElement.ControlTypeProperty);
    cache.Add(AutomationElement.NameProperty);
    cache.Add(AutomationElement.BoundingRectangleProperty);
    cache.Add(SelectionItemPattern.IsSelectedProperty);
    cache.TreeScope = TreeScope.Subtree;
    var arr = new List<string>();
    try {
      var kids = strip.GetUpdatedCache(cache).CachedChildren;
      foreach (AutomationElement tab in kids) {
        if (tab.Cached.ControlType != ControlType.TabItem) continue;
        string nm = (tab.Cached.Name ?? "").Trim();
        bool sel = true.Equals(tab.GetCachedPropertyValue(SelectionItemPattern.IsSelectedProperty));
        int[] hdr = BoxCenter(tab.Cached.BoundingRectangle);
        int[] cls = null;
        foreach (AutomationElement b in tab.CachedChildren) {
          if (b.Cached.ControlType != ControlType.Button) continue;
          string bn = (b.Cached.Name ?? "").Trim().ToLowerInvariant();
          if (bn == "close" || bn == "close tab") { cls = BoxCenter(b.Cached.BoundingRectangle); break; }
        }
        string hdrStr = hdr != null ? ("[" + hdr[0] + "," + hdr[1] + "]") : "null";
        string clsStr = cls != null ? ("[" + cls[0] + "," + cls[1] + "]") : "null";
        arr.Add("{\"name\":\"" + MiniJson.Esc(nm) + "\",\"selected\":" + (sel ? "true" : "false") + ",\"header\":" + hdrStr + ",\"close\":" + clsStr + "}");
      }
    } catch {}
    return "{\"ok\":true,\"tabs\":[" + string.Join(",", arr) + "]}";
  }

  static string DesktopIcons() {
    IntPtr lv = IntPtr.Zero;
    IntPtr progman = FindWindowW("Progman", null);
    if (progman != IntPtr.Zero) {
      IntPtr sv = FindWindowExW(progman, IntPtr.Zero, "SHELLDLL_DefView", null);
      if (sv != IntPtr.Zero) lv = FindWindowExW(sv, IntPtr.Zero, "SysListView32", null);
    }
    if (lv == IntPtr.Zero) {
      IntPtr w = IntPtr.Zero;
      while ((w = FindWindowExW(IntPtr.Zero, w, "WorkerW", null)) != IntPtr.Zero) {
        IntPtr sv = FindWindowExW(w, IntPtr.Zero, "SHELLDLL_DefView", null);
        if (sv != IntPtr.Zero) { lv = FindWindowExW(sv, IntPtr.Zero, "SysListView32", null); if (lv != IntPtr.Zero) break; }
      }
    }
    if (lv == IntPtr.Zero) return "{\"ok\":true,\"icons\":[]}";
    var arr = new List<string>();
    try {
      var root = AutomationElement.FromHandle(lv);
      if (root == null) return "{\"ok\":true,\"icons\":[]}";
      var cache = new CacheRequest();
      cache.Add(AutomationElement.NameProperty);
      cache.Add(AutomationElement.BoundingRectangleProperty);
      cache.TreeScope = TreeScope.Children;
      var kids = root.GetUpdatedCache(cache).CachedChildren;
      foreach (AutomationElement ch in kids) {
        string nm = (ch.Cached.Name ?? "").Trim();
        var r = ch.Cached.BoundingRectangle;
        if (nm.Length == 0 || r.IsEmpty || r.Width < 12 || r.Height < 12) continue;
        if (nm.Length > 80) nm = nm.Substring(0, 80);
        int x1 = (int)Math.Round(r.X), y1 = (int)Math.Round(r.Y);
        int x2 = (int)Math.Round(r.X + r.Width), y2 = (int)Math.Round(r.Y + r.Height);
        arr.Add("{\"name\":\"" + MiniJson.Esc(nm) + "\",\"rect\":[" + x1 + "," + y1 + "," + x2 + "," + y2 + "],\"cx\":" + ((x1 + x2) / 2) + ",\"cy\":" + ((y1 + y2) / 2) + "}");
      }
    } catch { return "{\"ok\":true,\"icons\":[]}"; }
    return "{\"ok\":true,\"icons\":[" + string.Join(",", arr) + "]}";
  }

  static int ScoreName(string nm, string q) {
    if (nm == q) return 100;
    if (nm.StartsWith(q)) return 82;
    if (nm.Contains(q)) return 62;
    var toks = q.Split(new char[] { ' ' }, StringSplitOptions.RemoveEmptyEntries);
    if (toks.Length >= 2) {
      foreach (var t in toks) {
        if (t.Length >= 2 && !nm.Contains(t)) return 0;
      }
      return 48;
    }
    return 0;
  }

  static string FindByName(long targetHwnd, int selfPid, string rawQuery, int budgetMs) {
    string q = (rawQuery ?? "").Trim().ToLowerInvariant();
    if (q.Length == 0) return "{\"found\":false}";
    IntPtr hwnd = targetHwnd > 0 ? new IntPtr(targetHwnd) : GetForegroundWindow();
    if (hwnd == IntPtr.Zero || !IsWindowVisible(hwnd) || IsIconic(hwnd)) return "{\"found\":false}";
    int pid = 0;
    GetWindowThreadProcessId(hwnd, out pid);
    if (pid <= 0 || pid == selfPid) return "{\"found\":false}";
    AutomationElement root = null;
    try { root = AutomationElement.FromHandle(hwnd); } catch { return "{\"found\":false}"; }
    if (root == null) return "{\"found\":false}";

    var sw = Stopwatch.StartNew();
    int capMs = budgetMs > 0 ? budgetMs : 380;
    var cache = new CacheRequest();
    cache.Add(AutomationElement.ControlTypeProperty);
    cache.Add(AutomationElement.NameProperty);
    cache.Add(AutomationElement.BoundingRectangleProperty);
    cache.Add(AutomationElement.IsOffscreenProperty);
    cache.Add(AutomationElement.IsEnabledProperty);
    cache.Add(AutomationElement.IsPasswordProperty);
    cache.Add(AutomationElement.ProcessIdProperty);
    cache.TreeScope = TreeScope.Element;

    int bestScore = 0;
    string bestRole = "", bestName = "", bestSrc = "uia-fast";
    int bx1 = 0, by1 = 0, bx2 = 0, by2 = 0;

    // Pass 1: fast shallow BFS (depth <= 6) finds window/toolbar buttons (Close, Back, New Tab, etc.) in ~15-40 ms!
    try {
      var queue = new Queue<KeyValuePair<AutomationElement, int>>();
      queue.Enqueue(new KeyValuePair<AutomationElement, int>(root.GetUpdatedCache(cache), 0));
      int seenShallow = 0;
      while (queue.Count > 0 && seenShallow < 180 && sw.ElapsedMilliseconds < Math.Min(160, capMs / 2)) {
        var cur = queue.Dequeue();
        if (cur.Value > 6) continue;
        AutomationElement ch = null;
        try { ch = walker.GetFirstChild(cur.Key, cache); } catch { continue; }
        while (ch != null && seenShallow++ < 180 && sw.ElapsedMilliseconds < Math.Min(160, capMs / 2)) {
          try {
            var info = ch.Cached;
            if (info.ProcessId > 0 && info.ProcessId != selfPid && info.IsEnabled && !info.IsOffscreen && !info.IsPassword) {
              string role = RoleFor(info.ControlType);
              if (role != null) {
                var box = info.BoundingRectangle;
                string nmOrig = (info.Name ?? "").Trim();
                if (!box.IsEmpty && box.Width >= 6 && box.Height >= 6 && nmOrig.Length > 0 && nmOrig.Length <= 120) {
                  int sc = ScoreName(nmOrig.ToLowerInvariant(), q);
                  if (sc > bestScore) {
                    bestScore = sc;
                    bestRole = role;
                    bestName = nmOrig.Length > 80 ? nmOrig.Substring(0, 80) : nmOrig;
                    bestSrc = "uia-fast";
                    bx1 = (int)Math.Round(box.X); by1 = (int)Math.Round(box.Y);
                    bx2 = (int)Math.Round(box.X + box.Width); by2 = (int)Math.Round(box.Y + box.Height);
                    if (bestScore >= 100) break;
                  }
                }
              }
              if (!IsField(info.ControlType)) queue.Enqueue(new KeyValuePair<AutomationElement, int>(ch, cur.Value + 1));
            }
            ch = walker.GetNextSibling(ch, cache);
          } catch { break; }
        }
        if (bestScore >= 100) break;
      }
    } catch {}

    // Pass 2: if not exact match yet, jump straight into web Document (finds Gmail Compose/To/Subject/Body without CDP!)
    if (bestScore < 100 && sw.ElapsedMilliseconds < capMs - 20) {
      try {
        var doc = root.FindFirst(TreeScope.Descendants, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Document));
        if (doc != null && sw.ElapsedMilliseconds < capMs - 10) {
          var interCond = InteractiveCondition();
          using (cache.Activate()) {
            var matches = doc.FindAll(TreeScope.Descendants, interCond);
            int seen = 0;
            foreach (AutomationElement el in matches) {
              if (++seen > 450 || sw.ElapsedMilliseconds >= capMs) break;
              var info = el.Cached;
              if (info.ProcessId <= 0 || info.ProcessId == selfPid || !info.IsEnabled || info.IsOffscreen || info.IsPassword) continue;
              var box = info.BoundingRectangle;
              if (box.IsEmpty || box.Width < 6 || box.Height < 6) continue;
              string nmOrig = (info.Name ?? "").Trim();
              if (nmOrig.Length == 0 || nmOrig.Length > 120) continue;
              int sc = ScoreName(nmOrig.ToLowerInvariant(), q);
              if (sc > bestScore) {
                bestScore = sc;
                bestRole = RoleFor(info.ControlType) ?? "control";
                bestName = nmOrig.Length > 80 ? nmOrig.Substring(0, 80) : nmOrig;
                bestSrc = "uia-doc";
                bx1 = (int)Math.Round(box.X); by1 = (int)Math.Round(box.Y);
                bx2 = (int)Math.Round(box.X + box.Width); by2 = (int)Math.Round(box.Y + box.Height);
                if (bestScore >= 100) break;
              }
            }
          }
        }
      } catch {}
    }

    if (bestScore == 0) return "{\"found\":false}";
    int cx = (bx1 + bx2) / 2, cy = (by1 + by2) / 2;
    return "{\"found\":true,\"role\":\"" + bestRole + "\",\"name\":\"" + MiniJson.Esc(bestName) +
      "\",\"source\":\"" + bestSrc + "\",\"score\":" + bestScore +
      ",\"rect\":[" + bx1 + "," + by1 + "," + bx2 + "," + by2 + "],\"cx\":" + cx + ",\"cy\":" + cy + "}";
  }

  static string ScanWindow(long targetHwnd, int selfPid, int maxNodes, int maxItems, int budgetMs, List<FastControl> partial) {
    var sw = Stopwatch.StartNew();
    var outList = partial ?? new List<FastControl>(64);
    IntPtr hwnd = targetHwnd > 0 ? new IntPtr(targetHwnd) : GetForegroundWindow();
    if (hwnd == IntPtr.Zero || !IsWindowVisible(hwnd) || IsIconic(hwnd))
      return "{\"ok\":true,\"ms\":0,\"controls\":[]}";
    int pid = 0;
    GetWindowThreadProcessId(hwnd, out pid);
    if (pid <= 0 || pid == selfPid)
      return "{\"ok\":true,\"ms\":0,\"controls\":[]}";

    AutomationElement root = null;
    try { root = AutomationElement.FromHandle(hwnd); } catch { return "{\"ok\":true,\"ms\":0,\"controls\":[]}"; }
    if (root == null) return "{\"ok\":true,\"ms\":0,\"controls\":[]}";

    var cache = ScanCache;
    int remaining = maxNodes > 0 ? maxNodes : 512;
    int capItems = maxItems > 0 ? maxItems : 96;
    int capMs = budgetMs > 0 ? budgetMs : 360;

    var queue = new Queue<KeyValuePair<AutomationElement, int>>();
    try { queue.Enqueue(new KeyValuePair<AutomationElement, int>(root.GetUpdatedCache(cache), 0)); }
    catch { return "{\"ok\":true,\"ms\":0,\"controls\":[]}"; }

    while (queue.Count > 0 && remaining > 0 && outList.Count < capItems && sw.ElapsedMilliseconds < capMs) {
      var cur = queue.Dequeue();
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
                string nm = (info.Name ?? "").Trim();
                if (nm.Length > 0 && nm.Length <= 96) {
                  bool? sel = null;
                  if (role == "tab" || role == "radio") {
                    try {
                      object sp = child.GetCurrentPropertyValue(SelectionItemPattern.IsSelectedProperty, true);
                      if (sp is bool) sel = (bool)sp;
                    } catch {}
                  }
                  lock (outList) {
                    outList.Add(new FastControl {
                      role = role, name = nm,
                      x1 = (int)Math.Round(box.X), y1 = (int)Math.Round(box.Y),
                      x2 = (int)Math.Round(box.X + box.Width), y2 = (int)Math.Round(box.Y + box.Height),
                      selected = sel
                    });
                  }
                }
              }
            }
            if (!IsField(info.ControlType)) {
              queue.Enqueue(new KeyValuePair<AutomationElement, int>(child, cur.Value + 1));
            }
          }
          child = walker.GetNextSibling(child, cache);
        } catch { break; }
      }
    }

    sw.Stop();
    return FormatScanJson(outList, sw.ElapsedMilliseconds);
  }

  static string FormatScanJson(List<FastControl> outList, long ms) {
    var arr = new List<string>(outList.Count);
    lock (outList) {
      foreach (var it in outList) {
        string selJson = it.selected.HasValue ? (it.selected.Value ? "true" : "false") : "null";
        arr.Add("{\"role\":\"" + it.role + "\",\"name\":\"" + MiniJson.Esc(it.name) +
          "\",\"selected\":" + selJson + ",\"rect\":[" + it.x1 + "," + it.y1 + "," + it.x2 + "," + it.y2 + "]}");
      }
    }
    return "{\"ok\":true,\"ms\":" + ms + ",\"controls\":[" + string.Join(",", arr) + "]}";
  }

  static string GmailDraft(long targetHwnd, int selfPid) {
    IntPtr hwnd = targetHwnd > 0 ? new IntPtr(targetHwnd) : GetForegroundWindow();
    if (hwnd == IntPtr.Zero) return "{\"found\":false}";
    AutomationElement root = null;
    try { root = AutomationElement.FromHandle(hwnd); } catch { return "{\"found\":false}"; }
    if (root == null || root.Current.ProcessId == selfPid) return "{\"found\":false}";
    try {
      var docs = root.FindAll(TreeScope.Descendants, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Document));
      AutomationElement gmailDoc = null;
      foreach (AutomationElement d in docs) {
        var val = d.GetCurrentPropertyValue(ValuePattern.ValueProperty, true) as string;
        if (val != null && val.StartsWith("https://mail.google.com/mail/")) { gmailDoc = d; break; }
      }
      if (gmailDoc == null) return "{\"found\":false}";
      var btns = gmailDoc.FindAll(TreeScope.Descendants, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Button));
      AutomationElement sendBtn = null;
      foreach (AutomationElement b in btns) {
        string bn = (b.Current.Name ?? "").Replace("\u202a", "").Replace("\u202c", "").Trim();
        if (bn == "Send" || bn == "Send (Ctrl-Enter)" || bn == "Send (Ctrl+Enter)") { sendBtn = b; break; }
      }
      if (sendBtn == null) return "{\"found\":false}";
      var dlg = walker.GetParent(sendBtn);
      while (dlg != null && !Automation.Compare(dlg, gmailDoc)) {
        if (dlg.Current.LocalizedControlType == "dialog" || dlg.Current.ControlType == ControlType.Window) break;
        dlg = walker.GetParent(dlg);
      }
      if (dlg == null || Automation.Compare(dlg, gmailDoc)) return "{\"found\":true,\"safe\":false,\"reason\":\"dialog_unscoped\"}";
      var rcpts = new List<string>();
      string subject = "";
      bool safe = true;
      string reason = "";
      var kids = dlg.FindAll(TreeScope.Descendants, Condition.TrueCondition);
      if (kids.Count > 500) return "{\"found\":true,\"safe\":false,\"reason\":\"too_many_nodes\"}";
      foreach (AutomationElement e in kids) {
        string nm = e.Current.Name ?? "";
        string rl = e.Current.LocalizedControlType ?? "";
        if (nm.IndexOf("Uploading", StringComparison.OrdinalIgnoreCase) >= 0) { safe = false; reason = "uploading"; }
        if (HiddenRcptRe.IsMatch(nm)) { safe = false; reason = "hidden_recipients"; }
        if (nm == "Subject" || nm == "Subject line") {
          object vp;
          if (e.TryGetCurrentPattern(ValuePattern.Pattern, out vp))
            subject = ((ValuePattern)vp).Current.Value ?? "";
        }
        if (rl == "option" || rl == "listitem" || e.Current.ControlType == ControlType.ListItem) {
          foreach (Match m in AddrRe.Matches(nm)) {
            string quoted = "\"" + MiniJson.Esc(m.Value) + "\"";
            if (!rcpts.Contains(quoted)) rcpts.Add(quoted);
          }
        }
      }
      return "{\"found\":true,\"safe\":" + (safe ? "true" : "false") +
        ",\"reason\":\"" + reason + "\",\"subject\":\"" + MiniJson.Esc(subject) +
        "\",\"recipients\":[" + string.Join(",", rcpts) + "]}";
    } catch { return "{\"found\":false}"; }
  }

  public static void Main(string[] args) {
    Console.InputEncoding = new UTF8Encoding(false);
    Console.OutputEncoding = new UTF8Encoding(false);
    InitDpi();
    // Pre-warm UIA COM client once so the very first scan returns full results immediately!
    try { var _ = AutomationElement.RootElement; } catch {}
    var writer = new StreamWriter(Console.OpenStandardOutput(), new UTF8Encoding(false)) { AutoFlush = true };
    writer.WriteLine("{\"ready\":true,\"native\":true}");
    string line;
    while ((line = Console.In.ReadLine()) != null) {
      if (line == "__QUIT__") break;
      if (string.IsNullOrWhiteSpace(line)) continue;
      try {
        string cmd = MiniJson.GetString(line, "cmd", "");
        long hwnd = MiniJson.GetLong(line, "hwnd", 0);
        int selfPid = (int)MiniJson.GetLong(line, "selfPid", 0);
        int budgetMs = (int)MiniJson.GetLong(line, "budgetMs", 360);
        if (cmd == "ping") {
          writer.WriteLine("{\"ok\":true,\"native\":true}");
        } else if (cmd == "hittest") {
          int x = (int)MiniJson.GetLong(line, "x", 0);
          int y = (int)MiniJson.GetLong(line, "y", 0);
          writer.WriteLine(HitTest(x, y, hwnd));
        } else if (cmd == "secure") {
          writer.WriteLine(RunBounded(250, () => SecureFocus(selfPid), "{\"ok\":true,\"secure\":false}"));
        } else if (cmd == "focus") {
          writer.WriteLine(RunBounded(250, () => FocusedInfo(selfPid), "{\"ok\":false}"));
        } else if (cmd == "tabs") {
          writer.WriteLine(RunBounded(450, () => BrowserTabs(hwnd, selfPid), "{\"ok\":true,\"tabs\":[]}"));
        } else if (cmd == "desktop_icons") {
          writer.WriteLine(RunBounded(300, DesktopIcons, "{\"ok\":true,\"icons\":[]}"));
        } else if (cmd == "find") {
          string q = MiniJson.GetString(line, "query", "");
          writer.WriteLine(RunBounded(Math.Max(200, budgetMs + 40), () => FindByName(hwnd, selfPid, q, budgetMs), "{\"found\":false}"));
        } else if (cmd == "gmail_draft") {
          writer.WriteLine(RunBounded(600, () => GmailDraft(hwnd, selfPid), "{\"found\":false}"));
        } else if (cmd == "scan") {
          int maxNodes = (int)MiniJson.GetLong(line, "maxNodes", 512);
          int maxItems = (int)MiniJson.GetLong(line, "maxItems", 96);
          var partial = new List<FastControl>(64);
          var swScan = Stopwatch.StartNew();
          string res = RunBounded(
            Math.Max(220, budgetMs + 40),
            () => ScanWindow(hwnd, selfPid, maxNodes, maxItems, budgetMs, partial),
            null
          );
          swScan.Stop();
          writer.WriteLine(res ?? FormatScanJson(partial, swScan.ElapsedMilliseconds));
        } else {
          writer.WriteLine("{\"ok\":false,\"error\":\"unknown_cmd\"}");
        }
      } catch {
        writer.WriteLine("{\"ok\":false,\"error\":\"exception\"}");
      }
    }
  }
}
