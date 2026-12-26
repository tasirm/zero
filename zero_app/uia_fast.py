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
  public bool? selected;
}

public static class ZeroUIA {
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

  public static bool SecureFocus(int selfPid) {
    EnsureDpi();
    try {
      var f = AutomationElement.FocusedElement;
      if (f == null || f.Current.ProcessId == selfPid) return false;
      return f.Current.IsPassword;
    } catch { return false; }
  }

  public static string FocusedInfoJson(int selfPid) {
    EnsureDpi();
    try {
      var f = AutomationElement.FocusedElement;
      if (f == null || f.Current.ProcessId == selfPid) return "{\"ok\":false}";
      bool isField = IsField(f.Current.ControlType);
      bool isPw = f.Current.IsPassword;
      string nm = isPw ? "" : ((f.Current.Name ?? "").Trim().Replace("\\","\\\\").Replace("\"","\\\"").Replace("\r"," ").Replace("\n"," "));
      if (nm.Length > 64) nm = nm.Substring(0, 64);
      string role = RoleFor(f.Current.ControlType) ?? "";
      return "{\"ok\":true,\"is_field\":" + isField.ToString().ToLowerInvariant() + ",\"is_password\":" + isPw.ToString().ToLowerInvariant() + ",\"role\":\"" + role + "\",\"name\":\"" + nm + "\"}";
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

  public static string BrowserTabsJson(long targetHwnd, int selfPid) {
    EnsureDpi();
    IntPtr hwnd = targetHwnd > 0 ? new IntPtr(targetHwnd) : GetForegroundWindow();
    if (hwnd == IntPtr.Zero) return "[]";
    AutomationElement root = null;
    try { root = AutomationElement.FromHandle(hwnd); } catch { return "[]"; }
    if (root == null || root.Current.ProcessId == selfPid) return "[]";
    int budget = 400;
    var strip = FindTabStrip(root, 0, ref budget);
    if (strip == null) return "[]";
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
        string nm = (tab.Cached.Name ?? "").Trim().Replace("\\","\\\\").Replace("\"","\\\"").Replace("\r"," ").Replace("\n"," ");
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
        arr.Add("{\"name\":\"" + nm + "\",\"selected\":" + sel.ToString().ToLowerInvariant() + ",\"header\":" + hdrStr + ",\"close\":" + clsStr + "}");
      }
    } catch {}
    return "[" + String.Join(",", arr) + "]";
  }

  public static string DesktopIconsJson() {
    EnsureDpi();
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
    if (lv == IntPtr.Zero) return "[]";
    var arr = new List<string>();
    try {
      var root = AutomationElement.FromHandle(lv);
      if (root == null) return "[]";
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
        nm = nm.Replace("\\", "\\\\").Replace("\"", "\\\"").Replace("\r", " ").Replace("\n", " ");
        int x1 = (int)Math.Round(r.X), y1 = (int)Math.Round(r.Y);
        int x2 = (int)Math.Round(r.X + r.Width), y2 = (int)Math.Round(r.Y + r.Height);
        arr.Add("{\"name\":\"" + nm + "\",\"rect\":[" + x1 + "," + y1 + "," + x2 + "," + y2 + "],\"cx\":" + ((x1 + x2) / 2) + ",\"cy\":" + ((y1 + y2) / 2) + "}");
      }
    } catch { return "[]"; }
    return "[" + String.Join(",", arr) + "]";
  }

  public static string GmailDraftJson(long targetHwnd, int selfPid) {
    EnsureDpi();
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
        string bn = (b.Current.Name ?? "").Replace("\u202a","").Replace("\u202c","").Trim();
        if (bn == "Send" || bn == "Send (Ctrl-Enter)" || bn == "Send (Ctrl+Enter)") { sendBtn = b; break; }
      }
      if (sendBtn == null) return "{\"found\":false}";
      var dlg = walker.GetParent(sendBtn);
      while (dlg != null && !Automation.Compare(dlg, gmailDoc)) {
        if (dlg.Current.LocalizedControlType == "dialog" || dlg.Current.ControlType == ControlType.Window) break;
        dlg = walker.GetParent(dlg);
      }
      if (dlg == null || Automation.Compare(dlg, gmailDoc)) return "{\"found\":true,\"safe\":false,\"reason\":\"dialog_unscoped\"}";
      var addrRe = new System.Text.RegularExpressions.Regex(@"[a-zA-Z0-9._%+'-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}");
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
        if (System.Text.RegularExpressions.Regex.IsMatch(nm, @"(\+\s*\d+\b(?!@)|\d+ (more|others)\b|undisclosed recipients)", System.Text.RegularExpressions.RegexOptions.IgnoreCase)) { safe = false; reason = "hidden_recipients"; }
        if (nm == "Subject" || nm == "Subject line") {
          object vp; if (e.TryGetCurrentPattern(ValuePattern.Pattern, out vp)) subject = (((ValuePattern)vp).Current.Value ?? "").Replace("\"","\\\"");
        }
        if (rl == "option" || rl == "listitem" || e.Current.ControlType == ControlType.ListItem) {
          foreach (System.Text.RegularExpressions.Match m in addrRe.Matches(nm)) {
            if (!rcpts.Contains(m.Value)) rcpts.Add("\"" + m.Value.Replace("\"","") + "\"");
          }
        }
      }
      return "{\"found\":true,\"safe\":" + safe.ToString().ToLowerInvariant() + ",\"reason\":\"" + reason + "\",\"subject\":\"" + subject + "\",\"recipients\":[" + String.Join(",", rcpts) + "]}";
    } catch { return "{\"found\":false}"; }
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

  static string EscapeJson(string s) {
    return (s ?? "").Replace("\\", "\\\\").Replace("\"", "\\\"").Replace("\r", " ").Replace("\n", " ");
  }

  static int ScoreName(string nm, string q) {
    if (nm == q) return 100;
    if (nm.StartsWith(q)) return 82;
    if (nm.Contains(q)) return 62;
    var toks = q.Split(new char[] { ' ' }, StringSplitOptions.RemoveEmptyEntries);
    if (toks.Length >= 2) {
      bool all = true;
      foreach (var t in toks) {
        if (t.Length >= 2 && !nm.Contains(t)) { all = false; break; }
      }
      if (all) return 48;
    }
    return 0;
  }

  // Targeted Document-first FindByName (borrowed from jiwa/gmail-probe.js + Windows-Use):
  // Jumps directly into Chromium/Edge ControlType.Document so Gmail Compose/To/Subject/Body
  // resolve in ~50-150 ms even WITHOUT --remote-debugging-port=9222!
  public static string FindByNameJson(long targetHwnd, int selfPid, string rawQuery, int budgetMs) {
    EnsureDpi();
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
    int capMs = budgetMs > 0 ? budgetMs : 450;
    var cache = new CacheRequest();
    cache.Add(AutomationElement.ControlTypeProperty);
    cache.Add(AutomationElement.NameProperty);
    cache.Add(AutomationElement.BoundingRectangleProperty);
    cache.Add(AutomationElement.IsOffscreenProperty);
    cache.Add(AutomationElement.IsEnabledProperty);
    cache.Add(AutomationElement.IsPasswordProperty);
    cache.Add(AutomationElement.ProcessIdProperty);
    cache.TreeScope = TreeScope.Element;

    var scopes = new List<KeyValuePair<AutomationElement, string>>();
    try {
      var docCond = new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Document);
      var doc = root.FindFirst(TreeScope.Descendants, docCond);
      if (doc != null) scopes.Add(new KeyValuePair<AutomationElement, string>(doc, "uia-doc"));
    } catch {}
    scopes.Add(new KeyValuePair<AutomationElement, string>(root, "uia-fast"));

    var interCond = InteractiveCondition();
    int bestScore = 0;
    string bestRole = "", bestName = "", bestSrc = "uia-fast";
    int bx1 = 0, by1 = 0, bx2 = 0, by2 = 0;

    foreach (var scPair in scopes) {
      if (sw.ElapsedMilliseconds >= capMs) break;
      try {
        using (cache.Activate()) {
          var matches = scPair.Key.FindAll(TreeScope.Descendants, interCond);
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
              bestSrc = scPair.Value;
              bx1 = (int)Math.Round(box.X); by1 = (int)Math.Round(box.Y);
              bx2 = (int)Math.Round(box.X + box.Width); by2 = (int)Math.Round(box.Y + box.Height);
              if (bestScore >= 100) break;
            }
          }
        }
      } catch {}
      if (bestScore >= 100) break;
    }

    if (bestScore == 0) return "{\"found\":false}";
    int cx = (bx1 + bx2) / 2, cy = (by1 + by2) / 2;
    return "{\"found\":true,\"role\":\"" + bestRole + "\",\"name\":\"" + EscapeJson(bestName) + "\",\"source\":\"" + bestSrc + "\",\"score\":" + bestScore + ",\"rect\":[" + bx1 + "," + by1 + "," + bx2 + "," + by2 + "],\"cx\":" + cx + ",\"cy\":" + cy + "}";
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

    var queue = new Queue<KeyValuePair<AutomationElement, int>>();
    try { queue.Enqueue(new KeyValuePair<AutomationElement, int>(root.GetUpdatedCache(cache), 0)); } catch { return outList; }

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
                string nm = "";
                try { nm = (child.Current.Name ?? "").Trim(); } catch {}
                if (nm.Length > 0 && nm.Length <= 96) {
                  bool? sel = null;
                  try {
                    if (role == "switch" || role == "checkbox") {
                      object tg = child.GetCurrentPropertyValue(TogglePattern.ToggleStateProperty, true);
                      if (tg is ToggleState && (ToggleState)tg != ToggleState.Indeterminate)
                        sel = (ToggleState)tg == ToggleState.On;
                    } else if (role == "tab" || role == "radio") {
                      object sp = child.GetCurrentPropertyValue(SelectionItemPattern.IsSelectedProperty, true);
                      if (sp is bool) sel = (bool)sp;
                    }
                  } catch {}
                  outList.Add(new FastControl {
                    role = role,
                    name = nm,
                    x1 = (int)Math.Round(box.X),
                    y1 = (int)Math.Round(box.Y),
                    x2 = (int)Math.Round(box.X + box.Width),
                    y2 = (int)Math.Round(box.Y + box.Height),
                    enabled = true,
                    selected = sel
                  });
                }
              }
            }
            // Never descend inside Edit/ComboBox fields (keeps secrets/autocomplete private & faster)
            if (!IsField(info.ControlType)) {
              queue.Enqueue(new KeyValuePair<AutomationElement, int>(child, cur.Value + 1));
            }
          }
          child = walker.GetNextSibling(child, cache);
        } catch {
          break;
        }
      }
    }
    // Fast-jump into web Document (Chrome/Edge/Electron) when BFS stopped inside outer window chrome
    if (outList.Count < capItems && sw.ElapsedMilliseconds < (int)(capMs * 0.72)) {
      int pageCount = 0;
      double rootTop = 0;
      try { rootTop = root.Current.BoundingRectangle.Top; } catch {}
      foreach (var fc in outList) { if (fc.y1 > rootTop + 130) pageCount++; }
      if (pageCount < 6) {
        try {
          var doc = root.FindFirst(TreeScope.Descendants, new PropertyCondition(AutomationElement.ControlTypeProperty, ControlType.Document));
          if (doc != null) {
            var docCache = new CacheRequest();
            docCache.Add(AutomationElement.ControlTypeProperty);
            docCache.Add(AutomationElement.NameProperty);
            docCache.Add(AutomationElement.BoundingRectangleProperty);
            docCache.Add(AutomationElement.IsOffscreenProperty);
            docCache.Add(AutomationElement.IsEnabledProperty);
            docCache.Add(AutomationElement.IsPasswordProperty);
            docCache.Add(AutomationElement.ProcessIdProperty);
            docCache.TreeScope = TreeScope.Element;
            using (docCache.Activate()) {
              var found = doc.FindAll(TreeScope.Descendants, InteractiveCondition());
              int seen = 0;
              foreach (AutomationElement el in found) {
                if (++seen > 240 || outList.Count >= capItems || sw.ElapsedMilliseconds >= capMs) break;
                var info = el.Cached;
                if (info.ProcessId <= 0 || info.ProcessId == selfPid || !info.IsEnabled || info.IsOffscreen || info.IsPassword) continue;
                string role = RoleFor(info.ControlType);
                if (role == null) continue;
                var box = info.BoundingRectangle;
                if (box.IsEmpty || box.Width < 6 || box.Height < 6) continue;
                string nm = (info.Name ?? "").Trim();
                if (nm.Length == 0 || nm.Length > 96) continue;
                outList.Add(new FastControl {
                  role = role,
                  name = nm,
                  x1 = (int)Math.Round(box.X),
                  y1 = (int)Math.Round(box.Y),
                  x2 = (int)Math.Round(box.X + box.Width),
                  y2 = (int)Math.Round(box.Y + box.Height),
                  enabled = true,
                  selected = null
                });
              }
            }
          }
        } catch {}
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
    } elseif ($req.cmd -eq 'secure') {
      $sec = [ZeroUIA]::SecureFocus([int]$req.selfPid)
      $writer.WriteLine('{"ok":true,"secure":' + ($sec.ToString().ToLowerInvariant()) + '}')
    } elseif ($req.cmd -eq 'focus') {
      $writer.WriteLine([ZeroUIA]::FocusedInfoJson([int]$req.selfPid))
    } elseif ($req.cmd -eq 'tabs') {
      $writer.WriteLine('{"ok":true,"tabs":' + [ZeroUIA]::BrowserTabsJson([long]$req.hwnd, [int]$req.selfPid) + '}')
    } elseif ($req.cmd -eq 'desktop_icons') {
      $writer.WriteLine('{"ok":true,"icons":' + [ZeroUIA]::DesktopIconsJson() + '}')
    } elseif ($req.cmd -eq 'find') {
      $writer.WriteLine([ZeroUIA]::FindByNameJson([long]$req.hwnd, [int]$req.selfPid, [string]$req.query, [int]$req.budgetMs))
    } elseif ($req.cmd -eq 'gmail_draft') {
      $writer.WriteLine([ZeroUIA]::GmailDraftJson([long]$req.hwnd, [int]$req.selfPid))
    } elseif ($req.cmd -eq 'scan') {
      $sw = [Diagnostics.Stopwatch]::StartNew()
      $items = [ZeroUIA]::Scan([long]$req.hwnd, [int]$req.selfPid, [int]$req.maxNodes, [int]$req.maxItems, [int]$req.budgetMs)
      $sw.Stop()
      $arr = New-Object System.Collections.Generic.List[string]
      foreach ($it in $items) {
        $n = ($it.name -replace '\\','\\\\' -replace '"','\"' -replace "`r|`n",' ')
        $selJson = if ($null -eq $it.selected) { 'null' } else { $it.selected.ToString().ToLowerInvariant() }
        $arr.Add('{"role":"' + $it.role + '","name":"' + $n + '","selected":' + $selJson + ',"rect":[' + $it.x1 + ',' + $it.y1 + ',' + $it.x2 + ',' + $it.y2 + ']}')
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
        self._backend = "none"

    @property
    def last_ms(self) -> float:
        return self._last_ms

    @property
    def backend_name(self) -> str:
        return self._backend

    def _find_or_build_native_exe(self) -> Optional[str]:
        """Locate zero_app/bin/zero_native.exe (auto-compiling via Framework64 csc.exe if needed)."""
        if os.name != "nt":
            return None
        base_dir = os.path.dirname(os.path.abspath(__file__))
        src_cs = os.path.join(base_dir, "native", "ZeroNative.cs")
        bin_dir = os.path.join(base_dir, "bin")
        exe_path = os.path.join(bin_dir, "zero_native.exe")
        if os.path.isfile(exe_path):
            if not os.path.isfile(src_cs) or os.path.getmtime(exe_path) >= os.path.getmtime(src_cs):
                return exe_path
        if not os.path.isfile(src_cs):
            return None
        fw64 = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Microsoft.NET", "Framework64", "v4.0.30319")
        csc = os.path.join(fw64, "csc.exe")
        wpf = os.path.join(fw64, "WPF")
        if not (os.path.isfile(csc) and os.path.isdir(wpf)):
            return None
        try:
            os.makedirs(bin_dir, exist_ok=True)
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            r = subprocess.run(
                [
                    csc, "/nologo", "/optimize+", "/target:exe", "/platform:anycpu",
                    f"/out:{exe_path}",
                    f"/r:{os.path.join(wpf, 'WindowsBase.dll')}",
                    f"/r:{os.path.join(wpf, 'UIAutomationTypes.dll')}",
                    f"/r:{os.path.join(wpf, 'UIAutomationClient.dll')}",
                    src_cs,
                ],
                capture_output=True,
                timeout=15,
                creationflags=flags,
            )
            if r.returncode == 0 and os.path.isfile(exe_path):
                return exe_path
        except Exception:
            pass
        return exe_path if os.path.isfile(exe_path) else None

    def _ensure_started(self, timeout_s: float = 8.0) -> bool:
        if os.name != "nt":
            return False
        if self._proc is not None and self._proc.poll() is None and self._ready:
            return True
        self.stop()
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        # 1. Prefer compiled native C# helper (zero PowerShell, ~580ms cold start vs 2,748ms, AV-friendly!)
        native_exe = self._find_or_build_native_exe()
        if native_exe:
            try:
                self._proc = subprocess.Popen(
                    [native_exe],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=creationflags,
                )
                line = self._read_line(timeout_s=min(4.0, timeout_s))
                if line and '"ready":true' in line:
                    self._ready = True
                    self._backend = "native-exe"
                    return True
            except Exception:
                pass
            self.stop()

        # 2. Fallback: inline PowerShell Add-Type daemon
        sys_root = os.environ.get("SystemRoot", r"C:\Windows")
        ps_dir = os.path.join(sys_root, "System32", "WindowsPowerShell", "v1.0")
        ps_exe = os.path.join(ps_dir, "powershell.exe")
        if not os.path.exists(ps_exe):
            ps_exe = "powershell.exe"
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
                self._backend = "powershell"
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
        budget_ms: int = 450,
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
            timeout_s=max(1.2, budget_ms / 1000.0 + 0.8),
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
    budget_ms: int = 450,
) -> Optional[list[dict[str, Any]]]:
    return _FAST_UIA.scan(hwnd=hwnd, max_nodes=max_nodes, max_items=max_items, budget_ms=budget_ms)


def fast_uia_last_ms() -> float:
    return _FAST_UIA.last_ms


def fast_uia_backend_name() -> str:
    return _FAST_UIA.backend_name


def fast_hit_test(x: int, y: int, target_hwnd: int) -> Optional[bool]:
    """In-process Win32 WindowFromPoint + GetAncestor(GA_ROOT) check (~0.02 ms vs ~20 ms PowerShell IPC)."""
    if os.name != "nt" or not target_hwnd:
        return None
    try:
        import ctypes
        import ctypes.wintypes as wt

        u32 = ctypes.windll.user32
        pt = wt.POINT(int(x), int(y))
        hit = u32.WindowFromPoint(pt)
        if not hit:
            return False
        root = int(u32.GetAncestor(hit, 2) or 0)  # GA_ROOT = 2
        return root == int(target_hwnd)
    except Exception:
        return _FAST_UIA.hit_test_hwnd(x, y, target_hwnd)


def is_secure_field_focused() -> Optional[bool]:
    """True when focused control in foreground app is a password field (never type blindly!)."""
    if os.name != "nt":
        return False
    resp = _FAST_UIA._request({"cmd": "secure", "selfPid": os.getpid()}, timeout_s=1.0)
    if not resp or not resp.get("ok"):
        return None
    return bool(resp.get("secure"))


def get_focused_field_info() -> Optional[dict[str, Any]]:
    if os.name != "nt":
        return None
    resp = _FAST_UIA._request({"cmd": "focus", "selfPid": os.getpid()}, timeout_s=1.0)
    return resp if resp and resp.get("ok") else None


def scan_browser_tabs_fast(hwnd: int) -> list[dict[str, Any]]:
    if os.name != "nt" or not hwnd:
        return []
    resp = _FAST_UIA._request({"cmd": "tabs", "hwnd": int(hwnd), "selfPid": os.getpid()}, timeout_s=2.0)
    if not resp or not resp.get("ok"):
        return []
    return list(resp.get("tabs") or [])


def scan_desktop_icons_fast() -> Optional[list[dict[str, Any]]]:
    """Enumerate visible Desktop icons via warm C# CacheRequest daemon (~15-35 ms vs ~372 ms Python COM)."""
    if os.name != "nt":
        return None
    resp = _FAST_UIA._request({"cmd": "desktop_icons"}, timeout_s=2.0)
    if not resp or not resp.get("ok"):
        return None
    return list(resp.get("icons") or [])


def find_control_fast(hwnd: int, query: str, budget_ms: int = 450) -> Optional[dict[str, Any]]:
    """Find a control by name via Document-first C# UIA (~50-150 ms even without CDP 9222!)."""
    if os.name != "nt" or not hwnd or not (query or "").strip():
        return None
    resp = _FAST_UIA._request(
        {
            "cmd": "find",
            "hwnd": int(hwnd),
            "selfPid": os.getpid(),
            "query": str(query).strip(),
            "budgetMs": int(budget_ms),
        },
        timeout_s=max(1.2, budget_ms / 1000.0 + 0.8),
    )
    if not resp or not resp.get("found"):
        return None
    return resp


def probe_gmail_draft_fast(hwnd: int) -> Optional[dict[str, Any]]:
    """Locally inspect Gmail compose recipients/subject before Send (body text NEVER leaves PC!)."""
    if os.name != "nt" or not hwnd:
        return None
    resp = _FAST_UIA._request({"cmd": "gmail_draft", "hwnd": int(hwnd), "selfPid": os.getpid()}, timeout_s=2.2)
    return resp if resp and resp.get("found") else None


def shutdown_fast_uia() -> None:
    _FAST_UIA.stop()
