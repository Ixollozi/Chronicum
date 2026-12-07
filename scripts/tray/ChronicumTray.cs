using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Reflection;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;

[assembly: AssemblyTitle("Chronicum Local")]
[assembly: AssemblyProduct("Chronicum")]
[assembly: AssemblyDescription("Chronicum local API+Web tray launcher")]
[assembly: AssemblyCompany("Ixollozi")]
[assembly: AssemblyVersion("1.1.0.0")]
[assembly: AssemblyFileVersion("1.1.0.0")]

static class Program {
  [STAThread]
  static void Main() {
    bool created;
    using (var mutex = new Mutex(true, @"Local\ChronicumTraySingleton", out created)) {
      if (!created) return;
      try {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        Application.Run(new TrayApp());
      } catch (Exception ex) {
        try {
          string dir = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
          File.AppendAllText(
            Path.Combine(dir, "ChronicumTray.log"),
            DateTime.Now.ToString("s") + " FATAL " + ex + Environment.NewLine);
        } catch {}
        MessageBox.Show(ex.Message, "ChronicumTray", MessageBoxButtons.OK, MessageBoxIcon.Error);
      }
    }
  }
}

sealed class TrayApp : ApplicationContext {
  const string ApiHealth = "http://127.0.0.1:8010/health";
  const string WebUrl = "http://127.0.0.1:3000/";

  readonly NotifyIcon tray;
  readonly Icon iconOn;
  readonly Icon iconOff;
  readonly Form syncHost;
  readonly string root;
  readonly string trayDir;
  readonly string startPs1;
  readonly string stopPs1;
  readonly System.Windows.Forms.Timer pollTimer;
  readonly Dictionary<string, string> envCache = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);

  MiniPanel panel;
  bool startBusy;
  bool syncBusy;
  bool lastOn;
  string lastSyncText = "Sync: —";
  string statusDetail = "";

  public TrayApp() {
    trayDir = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
    root = Path.GetFullPath(Path.Combine(trayDir, "..", ".."));
    startPs1 = Path.Combine(root, "scripts", "start-local.ps1");
    stopPs1 = Path.Combine(root, "scripts", "stop-local.ps1");
    Log("boot root=" + root);

    // Instant tray: drawn icons, no PNG decode on UI thread
    iconOn = DrawIcon(true);
    iconOff = DrawIcon(false);

    syncHost = new Form {
      Opacity = 0,
      ShowInTaskbar = false,
      FormBorderStyle = FormBorderStyle.FixedToolWindow,
      Size = new Size(1, 1),
      StartPosition = FormStartPosition.Manual,
      Location = new Point(-4000, -4000)
    };
    syncHost.Show();
    syncHost.Hide();

    tray = new NotifyIcon {
      Icon = iconOff,
      Text = "Chronicum · starting…",
      Visible = true,
      ContextMenuStrip = BuildMenu()
    };
    tray.MouseClick += (s, e) => { if (e.Button == MouseButtons.Left) ShowPanel(); };

    pollTimer = new System.Windows.Forms.Timer { Interval = 2500 };
    pollTimer.Tick += (s, e) => RefreshTrayState(forceProbe: true);
    pollTimer.Start();

    // Defer heavy work: brand icon + start/sync off UI thread
    Task.Factory.StartNew(BootBackground);
  }

  void BootBackground() {
    try {
      var brand = TryLoadBrandIcon();
      if (brand != null) {
        Ui(() => {
          try {
            tray.Icon = lastOn ? brand : iconOff;
            // keep on-icon upgraded
            // cannot reassign readonly; swap via tray only when on
          } catch {}
        });
        // Replace on-icon by mutating usage: store in field via reflection-free approach —
        // use tray icon directly when ON in RefreshTrayState with cached brand
        _brandOn = brand;
      }
    } catch {}

    bool on = ProbeFast();
    Ui(() => {
      lastOn = on;
      ApplyTrayVisual(on, startBusy || syncBusy);
      if (panel != null && !panel.IsDisposed)
        panel.RefreshUi(on, startBusy, syncBusy, lastSyncText, statusDetail);
    });

    if (!on) StartStack(showErrors: false, syncAfter: true);
    else if (SyncAutoEnabled()) RunSync(quiet: true);
  }

  Icon _brandOn;

  void Log(string msg) {
    try {
      File.AppendAllText(Path.Combine(trayDir, "ChronicumTray.log"),
        DateTime.Now.ToString("s") + " " + msg + Environment.NewLine);
    } catch {}
  }

  void Ui(Action a) {
    try {
      if (syncHost.IsHandleCreated && syncHost.InvokeRequired) syncHost.BeginInvoke(a);
      else a();
    } catch { try { a(); } catch {} }
  }

  ContextMenuStrip BuildMenu() {
    var menu = new ContextMenuStrip();
    AddItem(menu, "Open panel", ShowPanel);
    AddItem(menu, "Open web", () => OpenUrl(WebUrl));
    AddItem(menu, "Sync now", () => RunSync(false));
    menu.Items.Add(new ToolStripSeparator());
    AddItem(menu, "Restart servers", () => RestartStack());
    menu.Items.Add(new ToolStripSeparator());
    AddItem(menu, "Quit tray (keep servers)", () => ExitApp(false));
    AddItem(menu, "Quit + Stop", () => ExitApp(true));
    return menu;
  }

  static void AddItem(ContextMenuStrip menu, string text, Action action) {
    var item = new ToolStripMenuItem(text);
    item.Click += (s, e) => action();
    menu.Items.Add(item);
  }

  void ShowPanel() {
    if (panel != null && !panel.IsDisposed) {
      panel.RefreshUi(lastOn, startBusy, syncBusy, lastSyncText, statusDetail);
      panel.ShowNearTray();
      panel.Activate();
      return;
    }
    panel = new MiniPanel(
      lastOn,
      lastSyncText,
      statusDetail,
      () => StartStack(true, true),
      StopStack,
      () => RunSync(false),
      () => RestartStack(),
      () => OpenUrl(WebUrl),
      () => ExitApp(false),
      () => ExitApp(true)
    );
    panel.FormClosed += (s, e) => { panel = null; };
    panel.ShowNearTray();
  }

  static void OpenUrl(string url) {
    try { Process.Start(new ProcessStartInfo(url) { UseShellExecute = true }); } catch {}
  }

  static bool PortOpen(int port, int timeoutMs) {
    try {
      using (var c = new TcpClient()) {
        var ar = c.BeginConnect(IPAddress.Loopback, port, null, null);
        if (!ar.AsyncWaitHandle.WaitOne(timeoutMs)) return false;
        c.EndConnect(ar);
        return c.Connected;
      }
    } catch { return false; }
  }

  static bool HttpOk(string url, int timeoutMs) {
    try {
      var req = (HttpWebRequest)WebRequest.Create(url);
      req.Method = "GET";
      req.Timeout = timeoutMs;
      req.ReadWriteTimeout = timeoutMs;
      req.KeepAlive = false;
      req.Proxy = null;
      using (var resp = (HttpWebResponse)req.GetResponse())
        return (int)resp.StatusCode == 200;
    } catch { return false; }
  }

  bool ProbeFast() {
    // Fail fast if ports closed; only then HTTP
    bool apiPort = PortOpen(8010, 120);
    bool webPort = PortOpen(3000, 120);
    if (!apiPort || !webPort) return false;
    bool api = false, web = false;
    Parallel.Invoke(
      () => { api = HttpOk(ApiHealth, 600); },
      () => { web = HttpOk(WebUrl, 800); }
    );
    return api && web;
  }

  void RefreshTrayState(bool forceProbe) {
    if (startBusy || syncBusy) {
      ApplyTrayVisual(lastOn, true);
      if (panel != null && !panel.IsDisposed)
        panel.RefreshUi(lastOn, startBusy, syncBusy, lastSyncText, statusDetail);
      return;
    }
    if (!forceProbe) {
      ApplyTrayVisual(lastOn, false);
      return;
    }
    Task.Factory.StartNew(() => {
      bool on = ProbeFast();
      Ui(() => {
        lastOn = on;
        ApplyTrayVisual(on, false);
        if (panel != null && !panel.IsDisposed)
          panel.RefreshUi(on, startBusy, syncBusy, lastSyncText, statusDetail);
      });
    });
  }

  void ApplyTrayVisual(bool on, bool busyNow) {
    Icon ic = on ? (_brandOn ?? iconOn) : iconOff;
    try { tray.Icon = ic; } catch {}
    if (busyNow) tray.Text = startBusy ? "Chronicum · starting…" : "Chronicum · syncing…";
    else tray.Text = on ? "Chronicum · ON" : "Chronicum · OFF";
  }

  void LoadEnvCache() {
    envCache.Clear();
    string envPath = Path.Combine(root, ".env");
    if (!File.Exists(envPath)) return;
    foreach (var line in File.ReadAllLines(envPath)) {
      string t = (line ?? "").Trim();
      if (t.Length == 0 || t.StartsWith("#")) continue;
      int eq = t.IndexOf('=');
      if (eq <= 0) continue;
      string key = t.Substring(0, eq).Trim();
      string val = t.Substring(eq + 1).Trim();
      if ((val.StartsWith("\"") && val.EndsWith("\"")) || (val.StartsWith("'") && val.EndsWith("'")))
        val = val.Substring(1, val.Length - 2);
      envCache[key] = val;
    }
  }

  string ReadEnvValue(string key) {
    if (envCache.Count == 0) LoadEnvCache();
    string val;
    return envCache.TryGetValue(key, out val) ? (val ?? "") : "";
  }

  bool SyncAutoEnabled() {
    string v = ReadEnvValue("CHRONICUM_SYNC_AUTO");
    if (string.IsNullOrWhiteSpace(v)) return true;
    v = v.Trim().ToLowerInvariant();
    return !(v == "0" || v == "false" || v == "no" || v == "off");
  }

  bool SyncRemoteConfigured() {
    return !string.IsNullOrWhiteSpace(ReadEnvValue("CHRONICUM_SYNC_REMOTE_URL"))
      && !string.IsNullOrWhiteSpace(ReadEnvValue("CHRONICUM_SYNC_TOKEN"));
  }

  string LocalApiToken() {
    string tok = ReadEnvValue("CHRONICUM_TOKEN");
    if (!string.IsNullOrWhiteSpace(tok)) return tok.Trim();
    return (ReadEnvValue("WEB_API_TOKEN") ?? "").Trim();
  }

  void RunSync(bool quiet) {
    if (syncBusy) return;
    if (!ProbeFast()) {
      if (!quiet) MessageBox.Show("Сначала запусти Chronicum (Start).", "Chronicum", MessageBoxButtons.OK, MessageBoxIcon.Information);
      return;
    }
    if (!SyncRemoteConfigured()) {
      lastSyncText = "Sync: remote not configured";
      if (!quiet) MessageBox.Show(
        "В .env задай:\nCHRONICUM_SYNC_REMOTE_URL\nCHRONICUM_SYNC_TOKEN\nи локальный CHRONICUM_TOKEN / WEB_API_TOKEN",
        "Chronicum Sync", MessageBoxButtons.OK, MessageBoxIcon.Information);
      RefreshTrayState(false);
      return;
    }
    string token = LocalApiToken();
    if (string.IsNullOrWhiteSpace(token)) {
      if (!quiet) MessageBox.Show("Нет CHRONICUM_TOKEN / WEB_API_TOKEN в .env", "Chronicum Sync", MessageBoxButtons.OK, MessageBoxIcon.Warning);
      return;
    }

    syncBusy = true;
    lastSyncText = "Sync: running…";
    statusDetail = "";
    RefreshTrayState(false);

    Task.Factory.StartNew(() => {
      string resultText = "Sync: failed";
      bool ok = false;
      var sw = Stopwatch.StartNew();
      try {
        var req = (HttpWebRequest)WebRequest.Create("http://127.0.0.1:8010/api/sync/run");
        req.Method = "POST";
        req.Timeout = 120000;
        req.ReadWriteTimeout = 120000;
        req.ContentType = "application/json";
        req.Proxy = null;
        req.Headers["Authorization"] = "Bearer " + token;
        req.ContentLength = 0;
        using (var resp = (HttpWebResponse)req.GetResponse())
        using (var sr = new StreamReader(resp.GetResponseStream())) {
          string body = sr.ReadToEnd();
          ok = ((int)resp.StatusCode == 200) && (
            body.IndexOf("\"ok\":true", StringComparison.OrdinalIgnoreCase) >= 0
            || body.IndexOf("\"ok\": true", StringComparison.OrdinalIgnoreCase) >= 0);
          resultText = ok
            ? ("Sync: OK · " + sw.Elapsed.TotalSeconds.ToString("0.0") + "s · " + DateTime.Now.ToString("HH:mm"))
            : ("Sync: error · " + DateTime.Now.ToString("HH:mm"));
        }
      } catch (Exception ex) {
        resultText = "Sync: " + TrimMsg(ex.Message);
        ok = false;
      }
      string finalText = resultText;
      bool finalOk = ok;
      Ui(() => {
        syncBusy = false;
        lastSyncText = finalText;
        RefreshTrayState(true);
        if (!quiet) {
          if (finalOk) tray.ShowBalloonTip(2000, "Chronicum", finalText, ToolTipIcon.Info);
          else MessageBox.Show(finalText, "Chronicum Sync", MessageBoxButtons.OK, MessageBoxIcon.Warning);
        }
      });
    });
  }

  static string TrimMsg(string s) {
    if (string.IsNullOrEmpty(s)) return "error";
    s = s.Replace("The remote server returned an error: ", "");
    return s.Length > 80 ? s.Substring(0, 80) + "…" : s;
  }

  void StartStack(bool showErrors, bool syncAfter) {
    if (startBusy) return;
    if (!File.Exists(startPs1)) {
      MessageBox.Show("start-local.ps1 not found", "Chronicum", MessageBoxButtons.OK, MessageBoxIcon.Error);
      return;
    }
    if (ProbeFast()) {
      lastOn = true;
      statusDetail = "already running";
      ApplyTrayVisual(true, false);
      if (syncAfter && SyncAutoEnabled()) RunSync(true);
      return;
    }

    startBusy = true;
    statusDetail = "starting…";
    ApplyTrayVisual(false, true);
    if (panel != null && !panel.IsDisposed)
      panel.RefreshUi(false, true, syncBusy, lastSyncText, statusDetail);

    Task.Factory.StartNew(() => {
      var sw = Stopwatch.StartNew();
      int code = RunPs1QuickStart();
      // brief poll if script returned early
      bool on = false;
      for (int i = 0; i < 40 && !on; i++) {
        on = ProbeFast();
        if (!on) Thread.Sleep(150);
      }
      sw.Stop();
      Ui(() => {
        startBusy = false;
        lastOn = on;
        statusDetail = on
          ? ("up in " + sw.Elapsed.TotalSeconds.ToString("0.0") + "s")
          : ("start failed (" + code + ")");
        ApplyTrayVisual(on, syncBusy);
        if (panel != null && !panel.IsDisposed)
          panel.RefreshUi(on, false, syncBusy, lastSyncText, statusDetail);
        if (showErrors && !on) {
          MessageBox.Show(
            "Не поднялся API/Web.\nСмотри logs\\api.err.log и web.err.log",
            "Chronicum", MessageBoxButtons.OK, MessageBoxIcon.Warning);
          return;
        }
        if (on) {
          tray.ShowBalloonTip(1800, "Chronicum", "Готово · " + statusDetail, ToolTipIcon.Info);
          if (syncAfter && SyncAutoEnabled()) RunSync(true);
        }
      });
    });
  }

  void RestartStack() {
    if (startBusy) return;
    startBusy = true;
    statusDetail = "restarting…";
    ApplyTrayVisual(lastOn, true);
    Task.Factory.StartNew(() => {
      RunPs1(stopPs1, null);
      Thread.Sleep(300);
      int code = RunPs1QuickStart();
      bool on = false;
      for (int i = 0; i < 50 && !on; i++) {
        on = ProbeFast();
        if (!on) Thread.Sleep(150);
      }
      Ui(() => {
        startBusy = false;
        lastOn = on;
        statusDetail = on ? "restarted" : ("restart failed (" + code + ")");
        ApplyTrayVisual(on, syncBusy);
        if (panel != null && !panel.IsDisposed)
          panel.RefreshUi(on, false, syncBusy, lastSyncText, statusDetail);
      });
    });
  }

  void StopStack() {
    if (startBusy) return;
    startBusy = true;
    statusDetail = "stopping…";
    ApplyTrayVisual(lastOn, true);
    Task.Factory.StartNew(() => {
      RunPs1(stopPs1, null);
      Thread.Sleep(200);
      Ui(() => {
        startBusy = false;
        lastOn = false;
        statusDetail = "stopped";
        ApplyTrayVisual(false, syncBusy);
        if (panel != null && !panel.IsDisposed)
          panel.RefreshUi(false, false, syncBusy, lastSyncText, statusDetail);
      });
    });
  }

  int RunPs1QuickStart() {
    // Quick: skip restart if healthy; faster health waits; no LAN probe
    return RunPs1(startPs1, new string[] { "-Quick" });
  }

  int RunPs1(string path, string[] extraArgs) {
    try {
      var args = new System.Text.StringBuilder();
      args.Append("-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"");
      args.Append(path);
      args.Append("\"");
      if (extraArgs != null) {
        foreach (var a in extraArgs) {
          args.Append(' ');
          args.Append(a);
        }
      }
      var psi = new ProcessStartInfo {
        FileName = Path.Combine(Environment.SystemDirectory, @"WindowsPowerShell\v1.0\powershell.exe"),
        Arguments = args.ToString(),
        UseShellExecute = false,
        CreateNoWindow = true,
        WorkingDirectory = root,
        RedirectStandardOutput = true,
        RedirectStandardError = true
      };
      // Help start-local skip heavy bits when launched from tray
      psi.EnvironmentVariables["CHRONICUM_TRAY_QUICK"] = "1";
      using (var p = Process.Start(psi)) {
        if (p == null) return 2;
        // Don't deadlock: async read
        p.BeginOutputReadLine();
        p.BeginErrorReadLine();
        if (!p.WaitForExit(90000)) {
          try { p.Kill(); } catch {}
          return 3;
        }
        return p.ExitCode;
      }
    } catch (Exception ex) {
      Log("RunPs1 error " + ex.Message);
      return 1;
    }
  }

  Icon TryLoadBrandIcon() {
    string[] candidates = new string[] {
      Path.Combine(trayDir, "ChronicumTray.ico"),
      Path.Combine(root, "web", "public", "icon-192.png")
    };
    foreach (var c in candidates) {
      if (!File.Exists(c)) continue;
      try {
        if (c.EndsWith(".png", StringComparison.OrdinalIgnoreCase)) {
          using (var img = Image.FromFile(c))
          using (var bmp = new Bitmap(img, new Size(32, 32))) {
            IntPtr h = bmp.GetHicon();
            using (var tmp = Icon.FromHandle(h))
              return (Icon)tmp.Clone();
          }
        }
        using (var ico = new Icon(c, 32, 32))
          return (Icon)ico.Clone();
      } catch {}
    }
    return null;
  }

  static Icon DrawIcon(bool colored) {
    var bmp = new Bitmap(32, 32);
    using (var g = Graphics.FromImage(bmp)) {
      g.Clear(Color.FromArgb(18, 24, 32));
      g.SmoothingMode = System.Drawing.Drawing2D.SmoothingMode.AntiAlias;
      Color fill = colored ? Color.FromArgb(52, 211, 153) : Color.FromArgb(110, 118, 128);
      using (var b = new SolidBrush(fill))
        g.FillEllipse(b, 3, 3, 26, 26);
      using (var f = new Font("Segoe UI", 11, FontStyle.Bold, GraphicsUnit.Pixel))
      using (var tb = new SolidBrush(Color.FromArgb(10, 14, 20))) {
        var sf = new StringFormat { Alignment = StringAlignment.Center, LineAlignment = StringAlignment.Center };
        g.DrawString("Ch", f, tb, new RectangleF(0, 0, 32, 32), sf);
      }
    }
    IntPtr h = bmp.GetHicon();
    using (var tmp = Icon.FromHandle(h))
      return (Icon)tmp.Clone();
  }

  void ExitApp(bool stopServers) {
    pollTimer.Stop();
    if (stopServers) {
      try { RunPs1(stopPs1, null); } catch {}
    }
    if (panel != null && !panel.IsDisposed) panel.Close();
    tray.Visible = false;
    tray.Dispose();
    try { syncHost.Close(); } catch {}
    Application.Exit();
  }

  protected override void Dispose(bool disposing) {
    if (disposing) {
      try { pollTimer.Dispose(); } catch {}
      if (panel != null && !panel.IsDisposed) panel.Dispose();
      if (tray != null) { tray.Visible = false; tray.Dispose(); }
      try { if (syncHost != null && !syncHost.IsDisposed) syncHost.Dispose(); } catch {}
    }
    base.Dispose(disposing);
  }
}

sealed class MiniPanel : Form {
  readonly Label status;
  readonly Label detail;
  readonly Label syncStatus;
  readonly Button btnStart;
  readonly Button btnStop;
  readonly Button btnSync;
  readonly Button btnRestart;

  public MiniPanel(
    bool running,
    string syncText,
    string detailText,
    Action onStart,
    Action onStop,
    Action onSync,
    Action onRestart,
    Action onOpenWeb,
    Action onQuitKeep,
    Action onQuitStop
  ) {
    Text = "Chronicum";
    FormBorderStyle = FormBorderStyle.FixedToolWindow;
    ShowInTaskbar = false;
    TopMost = true;
    StartPosition = FormStartPosition.Manual;
    ClientSize = new Size(268, 236);
    BackColor = Color.FromArgb(24, 28, 36);
    ForeColor = Color.White;
    Font = new Font("Segoe UI", 9f);

    status = new Label {
      AutoSize = false,
      Location = new Point(12, 8),
      Size = new Size(244, 22),
      Font = new Font("Segoe UI", 10f, FontStyle.Bold)
    };
    detail = new Label {
      AutoSize = false,
      Location = new Point(12, 30),
      Size = new Size(244, 18),
      ForeColor = Color.FromArgb(150, 156, 166)
    };
    syncStatus = new Label {
      AutoSize = false,
      Location = new Point(12, 48),
      Size = new Size(244, 18),
      ForeColor = Color.FromArgb(150, 156, 166)
    };
    Controls.Add(status);
    Controls.Add(detail);
    Controls.Add(syncStatus);

    btnStart = MakeBtn("Start", 12, 74, 118, 30, Color.FromArgb(52, 211, 153), Color.FromArgb(10, 14, 20));
    btnStop = MakeBtn("Stop", 138, 74, 118, 30, Color.FromArgb(55, 62, 74), Color.White);
    btnStart.Click += (s, e) => onStart();
    btnStop.Click += (s, e) => onStop();
    Controls.Add(btnStart);
    Controls.Add(btnStop);

    btnSync = MakeBtn("Sync", 12, 110, 118, 28, Color.FromArgb(56, 189, 248), Color.FromArgb(10, 14, 20));
    btnRestart = MakeBtn("Restart", 138, 110, 118, 28, Color.FromArgb(45, 52, 64), Color.White);
    btnSync.Click += (s, e) => onSync();
    btnRestart.Click += (s, e) => onRestart();
    Controls.Add(btnSync);
    Controls.Add(btnRestart);

    var openWeb = MakeBtn("Open web", 12, 146, 244, 26, Color.FromArgb(45, 52, 64), Color.White);
    openWeb.Click += (s, e) => onOpenWeb();
    Controls.Add(openWeb);

    var quitKeep = MakeBtn("Quit tray", 12, 180, 118, 26, Color.FromArgb(36, 40, 48), Color.FromArgb(180, 186, 196));
    quitKeep.Click += (s, e) => onQuitKeep();
    var quitStop = MakeBtn("Quit + Stop", 138, 180, 118, 26, Color.FromArgb(36, 40, 48), Color.FromArgb(180, 186, 196));
    quitStop.Click += (s, e) => onQuitStop();
    Controls.Add(quitKeep);
    Controls.Add(quitStop);

    // Keep open while using folder/dialogs elsewhere — only hide on deactivate when idle click-away
    Deactivate += (s, e) => { try { if (!ContainsFocus) Hide(); } catch {} };

    RefreshUi(running, false, false, syncText, detailText);
  }

  Button MakeBtn(string text, int x, int y, int w, int h, Color bg, Color fg) {
    var b = new Button {
      Text = text,
      Location = new Point(x, y),
      Size = new Size(w, h),
      FlatStyle = FlatStyle.Flat,
      BackColor = bg,
      ForeColor = fg
    };
    b.FlatAppearance.BorderSize = 0;
    return b;
  }

  public void RefreshUi(bool running, bool startBusy, bool syncBusy, string syncText, string detailText) {
    if (IsDisposed) return;
    syncStatus.Text = syncText ?? "";
    detail.Text = detailText ?? "";
    bool busy = startBusy || syncBusy;
    if (busy) {
      status.Text = startBusy ? "Chronicum · starting…" : "Chronicum · syncing…";
      status.ForeColor = Color.FromArgb(250, 204, 21);
    } else {
      status.Text = running ? "Chronicum · ON" : "Chronicum · OFF";
      status.ForeColor = running ? Color.FromArgb(52, 211, 153) : Color.FromArgb(160, 166, 176);
    }
    btnStart.Enabled = !running && !startBusy;
    btnStop.Enabled = running && !startBusy;
    btnRestart.Enabled = !startBusy;
    btnSync.Enabled = running && !syncBusy;
  }

  public void ShowNearTray() {
    var screen = Screen.PrimaryScreen.WorkingArea;
    Left = screen.Right - Width - 12;
    Top = screen.Bottom - Height - 12;
    Show();
    Activate();
  }
}
