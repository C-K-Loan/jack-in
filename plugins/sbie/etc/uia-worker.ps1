# The UIA + screenshot worker of boxd (design 12.4 / 12.11, slice W3). boxd starts it at MEDIUM integrity as its
# own user (PowerShell cannot start at Low IL, RC7 finding P) inside a Job object (kill-on-close, no child
# processes once it is up, memory + CPU caps, and NO UI restrictions: any JOB_OBJECT_UILIMIT bit blinds it,
# RC12 W3-Q; an act on a Win32 menu may inject input, which boxd excuses per call, W3-R), with no handle to the boxd pipe; it talks JSON lines on
# stdin/stdout and nothing else.
# It parses what a hostile boxed app's UIA provider answers, so boxd treats every reply as untrusted
# (plugins/sbie/sbieworker.py kills it on a bad or slow reply, plugins/sbie/sbieui.py re-clamps everything).
# What it CAN do: ops `selftest`, `tree` (read a window's UIA tree), `act` (one UIA pattern call),
# `shot` (PrintWindow of ONE hwnd into a memory bitmap). It has NO input injection, NO process start,
# NO screen or desktop capture, NO file access; tests/lint (test_sbie_w3) keep it that way.
# Deploy: the box host's admin copies this file to @DATA@\boxd\uia-worker.ps1 (admin-write only).
# RC7 live test: `selftest` compiled fine (Add-Type, 403 ms). The DPI, MenuItem and exception fixes below are new.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes, System.Drawing, System.Web.Extensions
$src = @'
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Automation;

public static class BoxWorker
{
    [DllImport("user32.dll")] static extern bool PrintWindow(IntPtr hwnd, IntPtr hdc, uint flags);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hwnd, out RECT r);
    // A hung window (a busy or fullscreen app that stopped pumping messages) blocks UIA and PrintWindow until the
    // caller's timeout kills this worker. boxd already marks such windows {hung:true} and never sends them here;
    // this is the second line of defence for a window that hangs between boxd's check and the call.
    [DllImport("user32.dll")] static extern bool IsHungAppWindow(IntPtr hwnd);
    // PerMonitorV2 (-4): GetWindowRect then returns PHYSICAL pixels, like PrintWindow renders them. A DPI-unaware
    // process got logical rects and the PNG came out cropped to the top-left part (RC7 step 5).
    [DllImport("user32.dll")] static extern bool SetProcessDpiAwarenessContext(IntPtr value);
    [StructLayout(LayoutKind.Sequential)] struct RECT { public int L, T, R, B; }

    const int MaxDepth = 8, MaxNodes = 400, MaxText = 200, MaxPng = 1 << 20;
    const int SoftDeadlineMs = 5000, ActWaitMs = 1500;

    public static void Run()
    {
        try { SetProcessDpiAwarenessContext(new IntPtr(-4)); } catch (Exception) { } // before any window or UIA call
        Console.OutputEncoding = new UTF8Encoding(false);
        var ser = new JavaScriptSerializer();
        ser.MaxJsonLength = 4 << 20;
        string line;
        while ((line = Console.In.ReadLine()) != null)
        {
            Dictionary<string, object> rep;
            try { rep = Handle(ser.Deserialize<Dictionary<string, object>>(line)); }
            catch (Exception) { rep = Err("exception"); }
            Console.Out.WriteLine(ser.Serialize(rep));
            Console.Out.Flush();
        }
    }

    static Dictionary<string, object> Err(string why)
    {
        return new Dictionary<string, object> { { "ok", false }, { "error", why } };
    }

    static int Int(object o) { return Convert.ToInt32(o); }

    static Dictionary<string, object> Handle(Dictionary<string, object> q)
    {
        string op = q["op"] as string;
        if (op == "selftest") return new Dictionary<string, object> { { "ok", true }, { "worker", "0.1" } };
        IntPtr hwnd = new IntPtr(Convert.ToInt64(q["hwnd"]));
        if (IsHungAppWindow(hwnd)) return Err("hung");
        if (op == "tree") return Tree(hwnd, Math.Min(MaxDepth, Int(q["max_depth"])), Math.Min(MaxNodes, Int(q["max_nodes"])));
        if (op == "act") return Act(hwnd, (string)q["rid"], Int(q["pid"]), (string)q["action"], q.ContainsKey("value") ? (string)q["value"] : null);
        if (op == "shot") return Shot(hwnd, Int(q["max_w"]), Int(q["max_h"]));
        return Err("unknown_op");
    }

    static string Cut(string s)
    {
        if (s == null) return "";
        return s.Length > MaxText ? s.Substring(0, MaxText) : s;
    }

    static string RidText(int[] rid) { return string.Join(".", Array.ConvertAll(rid, delegate (int i) { return i.ToString(); })); }

    static Dictionary<string, object> Tree(IntPtr hwnd, int maxDepth, int maxNodes)
    {
        var sw = Stopwatch.StartNew();
        var nodes = new List<object>();
        bool trunc = false;
        var walker = TreeWalker.ControlViewWalker;
        var stack = new Stack<object[]>();
        stack.Push(new object[] { AutomationElement.FromHandle(hwnd), 0, -1 });
        while (stack.Count > 0)
        {
            if (nodes.Count >= maxNodes || sw.ElapsedMilliseconds > SoftDeadlineMs) { trunc = true; break; }
            object[] it = stack.Pop();
            AutomationElement el = (AutomationElement)it[0];
            int depth = (int)it[1], parent = (int)it[2];
            Dictionary<string, object> node;
            try { node = Describe(el, depth, parent); } catch (Exception) { continue; } // element vanished
            int me = nodes.Count;
            nodes.Add(node);
            if (depth >= maxDepth) { trunc = true; continue; }
            var kids = new List<AutomationElement>();
            try
            {
                for (AutomationElement k = walker.GetFirstChild(el); k != null && kids.Count < maxNodes; k = walker.GetNextSibling(k)) kids.Add(k);
            }
            catch (Exception) { }
            for (int i = kids.Count - 1; i >= 0; i--) stack.Push(new object[] { kids[i], depth + 1, me });
        }
        return new Dictionary<string, object> { { "ok", true }, { "nodes", nodes }, { "truncated", trunc } };
    }

    static Dictionary<string, object> Describe(AutomationElement el, int depth, int parent)
    {
        var c = el.Current;
        object value = null;
        bool pw = c.IsPassword;
        object vp;
        if (!pw && el.TryGetCurrentPattern(ValuePattern.Pattern, out vp))
        {
            try { value = Cut(((ValuePattern)vp).Current.Value); } catch (Exception) { }
        }
        string type = c.ControlType.ProgrammaticName;
        if (type.StartsWith("ControlType.")) type = type.Substring(12);
        return new Dictionary<string, object> {
            { "rid", RidText(el.GetRuntimeId()) }, { "pid", c.ProcessId }, { "depth", depth }, { "parent", parent },
            { "type", type }, { "name", Cut(c.Name) }, { "auto_id", Cut(c.AutomationId) },
            { "enabled", c.IsEnabled }, { "value", value }, { "password", pw } };
    }

    static Dictionary<string, object> Act(IntPtr hwnd, string rid, int pid, string action, string value)
    {
        int[] id;
        try { id = Array.ConvertAll(rid.Split('.'), delegate (string s) { return int.Parse(s); }); }
        catch (Exception) { return Err("gone"); }
        AutomationElement el;
        try
        {
            el = AutomationElement.FromHandle(hwnd).FindFirst(TreeScope.Subtree,
                new PropertyCondition(AutomationElement.RuntimeIdProperty, id));
            if (el == null) return Err("gone");
            if (el.Current.ProcessId != pid) return Err("pid_mismatch");
            if (!el.Current.IsEnabled) return Err("disabled");
            if (action == "set_text" && el.Current.IsPassword) return Err("password_field");
        }
        catch (ElementNotAvailableException) { return Err("gone"); }
        catch (Exception) { return Err("failed"); }
        string result = "no_pattern";
        // Invoke on a button that opens a modal dialog can block until the dialog closes: run the call on a
        // thread and answer "pending" after ActWaitMs instead of hanging the worker.
        var t = new Thread(delegate () { try { result = Pattern(el, action, value); } catch (Exception) { result = "failed"; } });
        t.IsBackground = true;
        t.Start();
        if (!t.Join(ActWaitMs)) return new Dictionary<string, object> { { "ok", true }, { "pending", true } };
        if (result == "ok") return new Dictionary<string, object> { { "ok", true } };
        return Err(result);
    }

    static string Pattern(AutomationElement el, string action, string value)
    {
        object p;
        try
        {
            switch (action)
            {
                case "invoke":
                    if (el.TryGetCurrentPattern(InvokePattern.Pattern, out p)) { ((InvokePattern)p).Invoke(); break; }
                    // a menu (bar) item only expands: there is nothing to invoke (RC7 step 4)
                    if (el.Current.ControlType == ControlType.MenuItem && el.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out p)) { ((ExpandCollapsePattern)p).Expand(); break; }
                    return "no_pattern";
                case "toggle": if (!el.TryGetCurrentPattern(TogglePattern.Pattern, out p)) return "no_pattern"; ((TogglePattern)p).Toggle(); break;
                case "select": if (!el.TryGetCurrentPattern(SelectionItemPattern.Pattern, out p)) return "no_pattern"; ((SelectionItemPattern)p).Select(); break;
                case "expand": if (!el.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out p)) return "no_pattern"; ((ExpandCollapsePattern)p).Expand(); break;
                case "collapse": if (!el.TryGetCurrentPattern(ExpandCollapsePattern.Pattern, out p)) return "no_pattern"; ((ExpandCollapsePattern)p).Collapse(); break;
                case "set_text": if (!el.TryGetCurrentPattern(ValuePattern.Pattern, out p)) return "no_pattern"; ((ValuePattern)p).SetValue(value ?? ""); break;
                default: return "no_pattern";
            }
        }
        catch (ElementNotAvailableException) { return "gone"; }
        catch (InvalidOperationException) { return "disabled"; }
        catch (Exception) { return "failed"; } // e.g. Collapse on a menu that is not open: a clean error, not a crash
        return "ok";
    }

    static Dictionary<string, object> Shot(IntPtr hwnd, int maxW, int maxH)
    {
        RECT r;
        if (!GetWindowRect(hwnd, out r)) return Err("gone");
        int w = r.R - r.L, h = r.B - r.T;
        if (w <= 0 || h <= 0 || w > 16384 || h > 16384) return Err("bad_size");
        using (var bmp = new Bitmap(w, h, PixelFormat.Format32bppArgb))
        {
            using (var g = Graphics.FromImage(bmp))
            {
                IntPtr hdc = g.GetHdc(); // a memory DC of our own bitmap: never a screen or desktop DC
                bool ok = PrintWindow(hwnd, hdc, 2); // PW_RENDERFULLCONTENT
                g.ReleaseHdc(hdc);
                if (!ok) return Err("print_failed");
            }
            double s = Math.Min(1.0, Math.Min(maxW / (double)w, maxH / (double)h));
            int nw = Math.Max(1, (int)(w * s)), nh = Math.Max(1, (int)(h * s));
            using (var small = new Bitmap(nw, nh))
            using (var ms = new MemoryStream())
            {
                using (var g2 = Graphics.FromImage(small))
                {
                    g2.InterpolationMode = System.Drawing.Drawing2D.InterpolationMode.HighQualityBicubic;
                    g2.DrawImage(bmp, 0, 0, nw, nh);
                }
                small.Save(ms, ImageFormat.Png);
                if (ms.Length > MaxPng) return Err("too_big");
                return new Dictionary<string, object> { { "ok", true }, { "png", Convert.ToBase64String(ms.ToArray()) }, { "w", nw }, { "h", nh } };
            }
        }
    }

    public static void Main2()
    {
        var t = new Thread(Run); // UIA client calls want an MTA thread
        t.SetApartmentState(ApartmentState.MTA);
        t.Start();
        t.Join();
    }
}
'@
Add-Type -TypeDefinition $src -Language CSharp -ReferencedAssemblies UIAutomationClient, UIAutomationTypes, System.Drawing, System.Web.Extensions, WindowsBase
[BoxWorker]::Main2()
