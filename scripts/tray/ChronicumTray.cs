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
[assembly: AssemblyVersion("1.2.0.0")]
[assembly: AssemblyFileVersion("1.2.0.0")]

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
  // Defaults match start-local.ps1 rare ports (override via .env)
  int apiPort = 18710;
  int webPort = 13710;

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
  DateTime lastAutoSyncUtc = DateTime.MinValue;

  string ApiHealth { get { return "http://127.0.0.1:" + apiPort + "/health"; } }
  string WebUrl { get { return "http://127.0.0.1:" + webPort + "/"; } }
  string SyncRunUrl { get { return "http://127.0.0.1:" + apiPort + "/api/sync/run"; } }
  string SyncStatusUrl { get { return "http://127.0.0.1:" + apiPort + "/api/sync/status"; } }
  string LanIp { get { return DetectLanIpv4(); } }
  string PhoneLanWebUrl {
    get {
      string lan = LanIp;
      return string.IsNullOrWhiteSpace(lan) ? "" : ("http://" + lan + ":" + webPort + "/");
    }
  }
  string PhoneLanApiHealth {
    get {
      string lan = LanIp;
      return string.IsNullOrWhiteSpace(lan) ? "" : ("http://" + lan + ":" + apiPort + "/health");
    }
  }
  string PhoneNipWebUrl {
    get {
      string lan = LanIp;
      return string.IsNullOrWhiteSpace(lan) ? "" : ("http://" + lan + ".nip.io:" + webPort + "/");
    }
  }
  string SyncRemoteHost {
    get {
      string raw = (ReadEnvValue("CHRONICUM_SYNC_REMOTE_URL") ?? "").Trim();
      if (string.IsNullOrWhiteSpace(raw)) return "";
      try { return new Uri(raw).GetLeftPart(UriPartial.Authority); }
      catch { return raw; }
    }
  }

  public TrayApp() {
    trayDir = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
    root = Path.GetFullPath(Path.Combine(trayDir, "..", ".."));
    startPs1 = Path.Combine(root, "scripts", "start-local.ps1");
    stopPs1 = Path.Combine(root, "scripts", "stop-local.ps1");
    LoadEnvCache();
    RefreshPortsFromEnv();
    Log("boot root=" + root + " api=" + apiPort + " web=" + webPort);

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
    pollTimer.Tick += (s, e) => {
      RefreshTrayState(forceProbe: true);
      if (lastOn && !syncBusy && !startBusy) RefreshSyncStatusQuiet();
    };
    pollTimer.Start();

    // Backend owns hybrid auto-sync (event debounce + rare safety-pull).
    // Tray: boot catch-up, manual Sync, and status display only.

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

    bool apiOk, webOk, lanOk;
    bool on = ProbeDetailed(out apiOk, out webOk, out lanOk);
    string detail = BuildStatusDetail(on, apiOk, webOk, lanOk);
    Ui(() => {
      lastOn = on;
      statusDetail = detail;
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
    AddItem(menu, "Open panel (full info)", ShowPanel);
    menu.Items.Add(new ToolStripSeparator());
    AddItem(menu, "Open web (PC)", () => OpenUrl(WebUrl));
    AddItem(menu, "Open phone (LAN)", () => OpenUrl(FirstNonEmpty(PhoneLanWebUrl, PhoneWebUrl())));
    AddItem(menu, "Open phone (nip.io)", () => {
      string u = PhoneNipWebUrl;
      if (!string.IsNullOrWhiteSpace(u)) OpenUrl(u);
    });
    menu.Items.Add(new ToolStripSeparator());
    AddItem(menu, "Copy all links", () => CopyText(BuildLinksBlock()));
    AddItem(menu, "Copy PC web", () => CopyText(WebUrl));
    AddItem(menu, "Copy phone LAN", () => CopyText(FirstNonEmpty(PhoneLanWebUrl, PhoneWebUrl())));
    AddItem(menu, "Copy phone nip.io", () => CopyText(PhoneNipWebUrl));
    AddItem(menu, "Copy API health", () => CopyText(ApiHealth));
    menu.Items.Add(new ToolStripSeparator());
    AddItem(menu, "Sync now", () => RunSync(false));
    AddItem(menu, "Restart servers", () => RestartStack());
    menu.Items.Add(new ToolStripSeparator());
    AddItem(menu, "Quit tray (keep servers)", () => ExitApp(false));
    AddItem(menu, "Quit + Stop", () => ExitApp(true));
    return menu;
  }

  static string FirstNonEmpty(params string[] values) {
    if (values == null) return "";
    foreach (var v in values) {
      if (!string.IsNullOrWhiteSpace(v)) return v;
    }
    return "";
  }

  string BuildLinksBlock() {
    RefreshPortsFromEnv();
    var lines = new List<string>();
    lines.Add("Chronicum local");
    lines.Add("PC web:    " + WebUrl);
    lines.Add("API health: " + ApiHealth);
    string lanWeb = PhoneLanWebUrl;
    string lanApi = PhoneLanApiHealth;
    string nip = PhoneNipWebUrl;
    string preferred = PhoneWebUrl();
    if (!string.IsNullOrWhiteSpace(lanWeb)) lines.Add("Phone LAN:  " + lanWeb);
    if (!string.IsNullOrWhiteSpace(lanApi)) lines.Add("Phone API:  " + lanApi);
    if (!string.IsNullOrWhiteSpace(nip)) lines.Add("Phone OAuth: " + nip);
    if (!string.IsNullOrWhiteSpace(preferred) && preferred != lanWeb && preferred != nip)
      lines.Add("WEB_ORIGIN: " + preferred);
    string remote = SyncRemoteHost;
    if (!string.IsNullOrWhiteSpace(remote)) lines.Add("Sync remote: " + remote);
    lines.Add("Ports: API " + apiPort + " · Web " + webPort);
    return string.Join(Environment.NewLine, lines.ToArray());
  }

  static void AddItem(ContextMenuStrip menu, string text, Action action) {
    var item = new ToolStripMenuItem(text);
    item.Click += (s, e) => action();
    menu.Items.Add(item);
  }

  void ShowPanel() {
    if (string.IsNullOrWhiteSpace(statusDetail) || !statusDetail.Contains("PC web"))
      RefreshTrayState(forceProbe: true);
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
      () => OpenUrl(FirstNonEmpty(PhoneLanWebUrl, PhoneWebUrl())),
      () => CopyText(BuildLinksBlock()),
      () => ExitApp(false),
      () => ExitApp(true)
    );
    panel.FormClosed += (s, e) => { panel = null; };
    panel.ShowNearTray();
  }

  static void OpenUrl(string url) {
    try { Process.Start(new ProcessStartInfo(url) { UseShellExecute = true }); } catch {}
  }

  static void CopyText(string text) {
    try { Clipboard.SetText(text ?? ""); } catch {}
  }

  void RefreshPortsFromEnv() {
    int ap, wp;
    if (int.TryParse((ReadEnvValue("CHRONICUM_API_PORT") ?? "").Trim(), out ap) && ap > 0 && ap < 65536)
      apiPort = ap;
    if (int.TryParse((ReadEnvValue("CHRONICUM_WEB_PORT") ?? "").Trim(), out wp) && wp > 0 && wp < 65536)
      webPort = wp;
  }

  string PhoneWebUrl() {
    string origin = (ReadEnvValue("WEB_ORIGIN") ?? "").Trim();
    if (!string.IsNullOrWhiteSpace(origin)) {
      try {
        var u = new Uri(origin);
        if (!string.IsNullOrWhiteSpace(u.Host) && u.Host != "127.0.0.1" && u.Host != "localhost")
          return u.GetLeftPart(UriPartial.Authority).TrimEnd('/') + "/";
      } catch {}
    }
    string lan = DetectLanIpv4();
    if (!string.IsNullOrWhiteSpace(lan))
      return "http://" + lan + ":" + webPort + "/";
    return WebUrl;
  }

  static string DetectLanIpv4() {
    // Prefer real Wi-Fi/Ethernet 192.168/10 over VPN (Radmin 26.x, WARP 172.16, etc.).
    string best192 = "";
    string best10 = "";
    string best172 = "";
    try {
      foreach (var ni in System.Net.NetworkInformation.NetworkInterface.GetAllNetworkInterfaces()) {
        if (ni.OperationalStatus != System.Net.NetworkInformation.OperationalStatus.Up) continue;
        if (ni.NetworkInterfaceType == System.Net.NetworkInformation.NetworkInterfaceType.Loopback) continue;
        string name = (ni.Name ?? "") + " " + (ni.Description ?? "");
        string nameL = name.ToLowerInvariant();
        if (nameL.Contains("radmin") || nameL.Contains("warp") || nameL.Contains("vpn")
            || nameL.Contains("virtual") || nameL.Contains("vethernet") || nameL.Contains("hyper-v"))
          continue;
        var props = ni.GetIPProperties();
        foreach (var ua in props.UnicastAddresses) {
          if (ua.Address.AddressFamily != AddressFamily.InterNetwork) continue;
          string ip = ua.Address.ToString();
          if (ip.StartsWith("192.168.") && string.IsNullOrEmpty(best192)) best192 = ip;
          else if (ip.StartsWith("10.") && string.IsNullOrEmpty(best10)) best10 = ip;
          else if (ip.StartsWith("172.") && string.IsNullOrEmpty(best172)) {
            string[] parts = ip.Split('.');
            int second;
            if (parts.Length > 1 && int.TryParse(parts[1], out second) && second >= 16 && second <= 31)
              best172 = ip;
          }
        }
      }
    } catch {}
    if (!string.IsNullOrEmpty(best192)) return best192;
    if (!string.IsNullOrEmpty(best10)) return best10;
    return best172;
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
    bool api, web, lan;
    return ProbeDetailed(out api, out web, out lan);
  }

  bool ProbeDetailed(out bool apiOk, out bool webOk, out bool lanOk) {
    apiOk = false;
    webOk = false;
    lanOk = false;
    RefreshPortsFromEnv();
    bool apiListening = PortOpen(apiPort, 120);
    bool webListening = PortOpen(webPort, 120);
    if (!apiListening && !webListening) return false;
    bool api = false, web = false, lan = false;
    string lanApi = PhoneLanApiHealth;
    Parallel.Invoke(
      () => { if (apiListening) api = HttpOk(ApiHealth, 600); },
      () => { if (webListening) web = HttpOk(WebUrl, 800); },
      () => {
        if (!string.IsNullOrWhiteSpace(lanApi))
          lan = HttpOk(lanApi, 900);
      }
    );
    apiOk = api;
    webOk = web;
    lanOk = lan;
    return api && web;
  }

  string BuildStatusDetail(bool on, bool apiOk, bool webOk, bool lanOk) {
    RefreshPortsFromEnv();
    var lines = new List<string>();
    lines.Add((on ? "Stack ON" : "Stack OFF")
      + " · API :" + apiPort + (apiOk ? " ✓" : " ✗")
      + " · Web :" + webPort + (webOk ? " ✓" : " ✗")
      + " · LAN " + (lanOk ? "✓" : "✗"));
    lines.Add("");
    lines.Add("PC web");
    lines.Add(WebUrl);
    lines.Add("API health");
    lines.Add(ApiHealth);
    string lanWeb = PhoneLanWebUrl;
    string lanApi = PhoneLanApiHealth;
    string nip = PhoneNipWebUrl;
    if (!string.IsNullOrWhiteSpace(lanWeb)) {
      lines.Add("Phone (LAN)");
      lines.Add(lanWeb);
    }
    if (!string.IsNullOrWhiteSpace(lanApi)) {
      lines.Add("Phone API");
      lines.Add(lanApi);
    }
    if (!string.IsNullOrWhiteSpace(nip)) {
      lines.Add("Phone OAuth (nip.io)");
      lines.Add(nip);
    }
    string preferred = PhoneWebUrl();
    if (!string.IsNullOrWhiteSpace(preferred) && preferred != lanWeb && preferred != nip) {
      lines.Add("WEB_ORIGIN");
      lines.Add(preferred);
    }
    string remote = SyncRemoteHost;
    lines.Add("Sync remote");
    lines.Add(string.IsNullOrWhiteSpace(remote) ? "(not configured)" : remote);
    string lan = LanIp;
    lines.Add("LAN IP: " + (string.IsNullOrWhiteSpace(lan) ? "(none)" : lan));
    return string.Join(Environment.NewLine, lines.ToArray());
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
      bool apiOk, webOk, lanOk;
      bool on = ProbeDetailed(out apiOk, out webOk, out lanOk);
      string detail = BuildStatusDetail(on, apiOk, webOk, lanOk);
      Ui(() => {
        lastOn = on;
        statusDetail = detail;
        ApplyTrayVisual(on, false);
        if (panel != null && !panel.IsDisposed)
          panel.RefreshUi(on, startBusy, syncBusy, lastSyncText, statusDetail);
      });
    });
  }

  void ApplyTrayVisual(bool on, bool busyNow) {
    Icon ic = on ? (_brandOn ?? iconOn) : iconOff;
    try { tray.Icon = ic; } catch {}
    // NotifyIcon.Text max ~63 chars on Windows
    string tip;
    if (busyNow) tip = startBusy ? "Chronicum · starting…" : "Chronicum · syncing…";
    else if (on) tip = "Chronicum ON · :" + apiPort + "/:" + webPort + " · click = links";
    else tip = "Chronicum OFF · click for panel";
    if (tip.Length > 63) tip = tip.Substring(0, 63);
    try { tray.Text = tip; } catch {}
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

  void RefreshSyncStatusQuiet() {
    if (!SyncRemoteConfigured()) return;
    string token = LocalApiToken();
    if (string.IsNullOrWhiteSpace(token)) return;
    Task.Factory.StartNew(() => {
      try {
        RefreshPortsFromEnv();
        var req = (HttpWebRequest)WebRequest.Create(SyncStatusUrl);
        req.Method = "GET";
        req.Timeout = 2500;
        req.ReadWriteTimeout = 2500;
        req.Proxy = null;
        req.Headers["Authorization"] = "Bearer " + token;
        using (var resp = (HttpWebResponse)req.GetResponse())
        using (var sr = new StreamReader(resp.GetResponseStream())) {
          string body = sr.ReadToEnd() ?? "";
          string pushAt = ExtractJsonString(body, "last_push_at");
          bool busy = body.IndexOf("\"busy\":true", StringComparison.OrdinalIgnoreCase) >= 0
            || body.IndexOf("\"busy\": true", StringComparison.OrdinalIgnoreCase) >= 0;
          bool dirty = body.IndexOf("\"dirty\":true", StringComparison.OrdinalIgnoreCase) >= 0
            || body.IndexOf("\"dirty\": true", StringComparison.OrdinalIgnoreCase) >= 0;
          string text;
          if (busy) text = "Sync: running (auto)…";
          else if (dirty) text = "Sync: pending…";
          else if (!string.IsNullOrWhiteSpace(pushAt)) {
            DateTime dt;
            if (DateTime.TryParse(pushAt, out dt))
              text = "Sync: OK · " + dt.ToLocalTime().ToString("HH:mm");
            else
              text = "Sync: OK";
          } else text = "Sync: idle";
          Ui(() => {
            if (!syncBusy) {
              lastSyncText = text;
              if (panel != null && !panel.IsDisposed)
                panel.RefreshUi(lastOn, startBusy, syncBusy, lastSyncText, statusDetail);
            }
          });
        }
      } catch {}
    });
  }

  static string ExtractJsonString(string json, string key) {
    if (string.IsNullOrEmpty(json) || string.IsNullOrEmpty(key)) return "";
    string needle = "\"" + key + "\"";
    int i = json.IndexOf(needle, StringComparison.OrdinalIgnoreCase);
    if (i < 0) return "";
    int colon = json.IndexOf(':', i + needle.Length);
    if (colon < 0) return "";
    int q1 = json.IndexOf('"', colon + 1);
    if (q1 < 0) return "";
    if (json.Length > colon + 1) {
      string after = json.Substring(colon + 1).TrimStart();
      if (after.StartsWith("null", StringComparison.OrdinalIgnoreCase)) return "";
    }
    int q2 = json.IndexOf('"', q1 + 1);
    if (q2 < 0) return "";
    return json.Substring(q1 + 1, q2 - q1 - 1);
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
    RefreshTrayState(false);

    Task.Factory.StartNew(() => {
      string resultText = "Sync: failed";
      bool ok = false;
      bool busySkip = false;
      var sw = Stopwatch.StartNew();
      try {
        RefreshPortsFromEnv();
        var req = (HttpWebRequest)WebRequest.Create(SyncRunUrl);
        req.Method = "POST";
        req.Timeout = 180000;
        req.ReadWriteTimeout = 180000;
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
      } catch (WebException wex) {
        var http = wex.Response as HttpWebResponse;
        if (http != null && (int)http.StatusCode == 409) {
          busySkip = true;
          resultText = "Sync: busy (auto) · " + DateTime.Now.ToString("HH:mm");
          ok = true;
        } else {
          resultText = "Sync: " + TrimMsg(wex.Message);
          ok = false;
        }
      } catch (Exception ex) {
        resultText = "Sync: " + TrimMsg(ex.Message);
        ok = false;
      }
      string finalText = resultText;
      bool finalOk = ok;
      bool skippedBusy = busySkip;
      Ui(() => {
        syncBusy = false;
        if (!skippedBusy) lastAutoSyncUtc = DateTime.UtcNow;
        lastSyncText = finalText;
        RefreshTrayState(true);
        if (!quiet && !skippedBusy) {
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
    bool apiOk0, webOk0, lanOk0;
    if (ProbeDetailed(out apiOk0, out webOk0, out lanOk0)) {
      lastOn = true;
      statusDetail = BuildStatusDetail(true, apiOk0, webOk0, lanOk0);
      ApplyTrayVisual(true, false);
      if (panel != null && !panel.IsDisposed)
        panel.RefreshUi(true, false, syncBusy, lastSyncText, statusDetail);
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
      bool apiOk = false, webOk = false, lanOk = false, on = false;
      for (int i = 0; i < 40 && !on; i++) {
        on = ProbeDetailed(out apiOk, out webOk, out lanOk);
        if (!on) Thread.Sleep(150);
      }
      sw.Stop();
      string detail = on
        ? BuildStatusDetail(true, apiOk, webOk, lanOk)
        : ("start failed (" + code + ")" + Environment.NewLine + BuildStatusDetail(false, apiOk, webOk, lanOk));
      Ui(() => {
        startBusy = false;
        lastOn = on;
        statusDetail = detail;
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
          tray.ShowBalloonTip(2200, "Chronicum",
            "ON · :" + apiPort + "/:" + webPort + " · " + sw.Elapsed.TotalSeconds.ToString("0.0") + "s",
            ToolTipIcon.Info);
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
      bool apiOk = false, webOk = false, lanOk = false, on = false;
      for (int i = 0; i < 50 && !on; i++) {
        on = ProbeDetailed(out apiOk, out webOk, out lanOk);
        if (!on) Thread.Sleep(150);
      }
      string detail = on
        ? BuildStatusDetail(true, apiOk, webOk, lanOk)
        : ("restart failed (" + code + ")" + Environment.NewLine + BuildStatusDetail(false, apiOk, webOk, lanOk));
      Ui(() => {
        startBusy = false;
        lastOn = on;
        statusDetail = detail;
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
      string detail = "stopped" + Environment.NewLine + BuildStatusDetail(false, false, false, false);
      Ui(() => {
        startBusy = false;
        lastOn = false;
        statusDetail = detail;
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
  readonly Label syncStatus;
  readonly TextBox infoBox;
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
    Action onOpenPhone,
    Action onCopyLinks,
    Action onQuitKeep,
    Action onQuitStop
  ) {
    Text = "Chronicum Local";
    FormBorderStyle = FormBorderStyle.FixedToolWindow;
    ShowInTaskbar = false;
    TopMost = true;
    StartPosition = FormStartPosition.Manual;
    ClientSize = new Size(360, 430);
    BackColor = Color.FromArgb(24, 28, 36);
    ForeColor = Color.White;
    Font = new Font("Segoe UI", 9f);

    status = new Label {
      AutoSize = false,
      Location = new Point(12, 8),
      Size = new Size(336, 22),
      Font = new Font("Segoe UI", 10.5f, FontStyle.Bold)
    };
    syncStatus = new Label {
      AutoSize = false,
      Location = new Point(12, 30),
      Size = new Size(336, 18),
      ForeColor = Color.FromArgb(150, 156, 166)
    };
    infoBox = new TextBox {
      Multiline = true,
      ReadOnly = true,
      BorderStyle = BorderStyle.FixedSingle,
      ScrollBars = ScrollBars.Vertical,
      Location = new Point(12, 52),
      Size = new Size(336, 210),
      BackColor = Color.FromArgb(16, 18, 22),
      ForeColor = Color.FromArgb(220, 224, 230),
      Font = new Font("Consolas", 8.5f),
      WordWrap = false,
      ShortcutsEnabled = true
    };
    Controls.Add(status);
    Controls.Add(syncStatus);
    Controls.Add(infoBox);

    btnStart = MakeBtn("Start", 12, 274, 164, 30, Color.FromArgb(52, 211, 153), Color.FromArgb(10, 14, 20));
    btnStop = MakeBtn("Stop", 184, 274, 164, 30, Color.FromArgb(55, 62, 74), Color.White);
    btnStart.Click += (s, e) => onStart();
    btnStop.Click += (s, e) => onStop();
    Controls.Add(btnStart);
    Controls.Add(btnStop);

    btnSync = MakeBtn("Sync", 12, 310, 164, 28, Color.FromArgb(56, 189, 248), Color.FromArgb(10, 14, 20));
    btnRestart = MakeBtn("Restart", 184, 310, 164, 28, Color.FromArgb(45, 52, 64), Color.White);
    btnSync.Click += (s, e) => onSync();
    btnRestart.Click += (s, e) => onRestart();
    Controls.Add(btnSync);
    Controls.Add(btnRestart);

    var openWeb = MakeBtn("Open PC", 12, 344, 108, 26, Color.FromArgb(45, 52, 64), Color.White);
    openWeb.Click += (s, e) => onOpenWeb();
    var openPhone = MakeBtn("Open phone", 126, 344, 108, 26, Color.FromArgb(45, 52, 64), Color.White);
    openPhone.Click += (s, e) => onOpenPhone();
    var copyLinks = MakeBtn("Copy links", 240, 344, 108, 26, Color.FromArgb(99, 102, 241), Color.White);
    copyLinks.Click += (s, e) => onCopyLinks();
    Controls.Add(openWeb);
    Controls.Add(openPhone);
    Controls.Add(copyLinks);

    var quitKeep = MakeBtn("Quit tray", 12, 378, 164, 26, Color.FromArgb(36, 40, 48), Color.FromArgb(180, 186, 196));
    quitKeep.Click += (s, e) => onQuitKeep();
    var quitStop = MakeBtn("Quit + Stop", 184, 378, 164, 26, Color.FromArgb(36, 40, 48), Color.FromArgb(180, 186, 196));
    quitStop.Click += (s, e) => onQuitStop();
    Controls.Add(quitKeep);
    Controls.Add(quitStop);

    // Don't auto-hide while selecting/copying text in the info box
    Deactivate += (s, e) => {
      try {
        if (infoBox.Focused) return;
        if (!ContainsFocus) Hide();
      } catch {}
    };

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
    if (!string.IsNullOrWhiteSpace(detailText))
      infoBox.Text = detailText;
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
    Left = Math.Max(8, screen.Right - Width - 12);
    Top = Math.Max(8, screen.Bottom - Height - 12);
    Show();
    Activate();
  }
}
