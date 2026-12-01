// CFL-Launcher.exe — puente / actualizador del CFL Launcher (C# 5, .NET Framework 4.x)
//
// Modos:
//   (sin argumentos)  PUENTE. Los launchers viejos (<= 5.3.5) descargan este
//                     asset y lo copian sobre su propio .exe. Al abrirse, baja
//                     SIEMPRE el último CFL-Launcher-real.exe del release
//                     "latest" (no depende de la versión con la que se compiló),
//                     se reemplaza a sí mismo y abre el launcher real.
//   --apply ...       ACTUALIZADOR. El launcher (>= 5.4.0) lo lleva dentro y lo
//                     lanza con el .exe ya descargado y verificado.
//   --swap-only ...   Ayudante elevado (UAC) cuando la carpeta no es escribible.
//   --self-test [--report <json>]  Prueba de arranque usada por el build.
//
// En los dos primeros modos: espera a que el launcher viejo cierre, renombra
// el .exe a .old, copia el nuevo, comprueba el SHA-256, lo abre con un token y
// espera a que el launcher NUEVO confirme que su ventana arrancó
// (updates\boot_ack.json). Si el nuevo muere sin confirmar, restaura el .old y
// reabre la versión anterior. Todo queda en %APPDATA%\CFLLauncher\logs\updater.log.
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

internal static class Cfg
{
    public const string Owner = "AlejandroMtzR";
    public const string Repo = "LauncherCFL";
    public const string RealAsset = "CFL-Launcher-real.exe";
    public const string ApiDefault = "https://api.github.com/repos/" + Owner + "/" + Repo + "/releases/latest";

    // CFL_LAUNCHER_UPDATE_API: solo para pruebas (servidor local que imita GitHub).
    public static string ApiOverride
    {
        get { return (Environment.GetEnvironmentVariable("CFL_LAUNCHER_UPDATE_API") ?? "").Trim(); }
    }
    public static string ApiLatest
    {
        get { return ApiOverride.Length > 0 ? ApiOverride : ApiDefault; }
    }
    public const string LatestPage = "https://github.com/" + Owner + "/" + Repo + "/releases/latest";
    public const string ReleasesPage = "https://github.com/" + Owner + "/" + Repo + "/releases";
    public const long MinExeBytes = 15L * 1024 * 1024;
    public const int AckTimeoutSeconds = 150;

    // Igual que el launcher (Python usa %APPDATA%): ambos deben leer y escribir
    // boot_ack.json en la MISMA carpeta.
    public static string AppDir
    {
        get
        {
            string roaming = Environment.GetEnvironmentVariable("APPDATA");
            if (string.IsNullOrEmpty(roaming))
                roaming = Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData);
            return Path.Combine(roaming, "CFLLauncher");
        }
    }
    public static string UpdatesDir { get { return Path.Combine(AppDir, "updates"); } }
    public static string LogsDir { get { return Path.Combine(AppDir, "logs"); } }
    public static string AckFile { get { return Path.Combine(UpdatesDir, "boot_ack.json"); } }
}

internal static class Log
{
    private static readonly object Gate = new object();

    public static void Write(string msg)
    {
        try
        {
            lock (Gate)
            {
                Directory.CreateDirectory(Cfg.LogsDir);
                string path = Path.Combine(Cfg.LogsDir, "updater.log");
                if (File.Exists(path) && new FileInfo(path).Length > 512 * 1024)
                {
                    string old = path + ".1";
                    if (File.Exists(old)) File.Delete(old);
                    File.Move(path, old);
                }
                File.AppendAllText(path, string.Format("{0:yyyy-MM-dd HH:mm:ss} [updater v{1} pid {2}] {3}\r\n",
                    DateTime.Now, BuildInfo.Version, Process.GetCurrentProcess().Id, msg), Encoding.UTF8);
            }
        }
        catch { }
    }
}

internal sealed class Options
{
    public bool SelfTest, Apply, SwapOnly, Elevated;
    public string Report = "", Target = "", Source = "", Version = "", From = "", Token = "", Backup = "";
    public List<int> WaitPids = new List<int>();

    public static Options Parse(string[] args)
    {
        var o = new Options();
        for (int i = 0; i < args.Length; i++)
        {
            string a = args[i].ToLowerInvariant();
            Func<string> next = () => (i + 1 < args.Length) ? args[++i] : "";
            switch (a)
            {
                case "--self-test": o.SelfTest = true; break;
                case "--report": o.Report = next(); break;
                case "--apply": o.Apply = true; break;
                case "--swap-only": o.SwapOnly = true; break;
                case "--elevated": o.Elevated = true; break;
                case "--target": o.Target = next(); break;
                case "--source": o.Source = next(); break;
                case "--version": o.Version = next(); break;
                case "--from": o.From = next(); break;
                case "--token": o.Token = next(); break;
                case "--backup": o.Backup = next(); break;
                case "--wait-pid":
                    int pid;
                    if (int.TryParse(next(), out pid)) o.WaitPids.Add(pid);
                    break;
            }
        }
        return o;
    }
}

internal static class Program
{
    [STAThread]
    private static int Main(string[] args)
    {
        Options opt = Options.Parse(args);

        if (opt.SelfTest)
        {
            if (opt.Report.Length > 0)
            {
                try
                {
                    File.WriteAllText(opt.Report, "{\"version\": \"" + BuildInfo.Version + "\", \"ok\": true, \"kind\": \"updater\"}",
                        new UTF8Encoding(false));
                }
                catch { return 2; }
            }
            return 0;
        }

        try { ServicePointManager.SecurityProtocol = (SecurityProtocolType)3072; } catch { }

        if (opt.SwapOnly)
        {
            try
            {
                string backup = opt.Backup;
                Swapper.Swap(opt.Source, opt.Target, ref backup);
                return 0;
            }
            catch (Exception ex)
            {
                Log.Write("swap-only falló: " + ex);
                return 1;
            }
        }

        bool created;
        using (var mutex = new Mutex(true, "CFL_LAUNCHER_UPDATER_V1", out created))
        {
            if (!created)
            {
                Log.Write("Ya hay un actualizador en curso; esta instancia sale.");
                return 0;
            }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            var form = new UpdateForm();
            var job = new UpdateJob(opt, form);
            form.Shown += delegate { job.Start(); };
            Application.Run(form);
            return job.ExitCode;
        }
    }
}

// ─────────────────────────────────────────────────────────────────────────
// Lógica de actualización (hilo de fondo)
// ─────────────────────────────────────────────────────────────────────────
internal sealed class UpdateJob
{
    private readonly Options _opt;
    private readonly UpdateForm _ui;
    private volatile bool _swapStarted;
    public int ExitCode = 0;

    public UpdateJob(Options opt, UpdateForm ui)
    {
        _opt = opt;
        _ui = ui;
        _ui.CancelRequested += OnCancel;
    }

    public void Start()
    {
        var t = new Thread(Run);
        t.IsBackground = true;
        t.Start();
    }

    private void OnCancel()
    {
        if (_swapStarted) return;     // a mitad del cambio no se puede cancelar
        Log.Write("Cancelado por el usuario antes del reemplazo.");
        if (_opt.Apply && File.Exists(_opt.Target))
            Launcher.Start(_opt.Target, "", null);   // no dejar al usuario sin launcher
        ExitCode = 3;
        _ui.CloseSoon(0);
    }

    private void Run()
    {
        string target = "", source = "", backup = "";
        bool swapped = false;
        try
        {
            Directory.CreateDirectory(Cfg.UpdatesDir);
            string token = _opt.Token.Length > 0 ? _opt.Token : Guid.NewGuid().ToString("N");
            string expected = _opt.Version;

            if (_opt.Apply)
            {
                target = Path.GetFullPath(_opt.Target);
                source = Path.GetFullPath(_opt.Source);
                Log.Write(string.Format("--apply v{0} -> v{1}: {2}", _opt.From, expected, target));
                if (!File.Exists(source)) throw new UpdateException("No se encontró el launcher descargado.");
                _ui.SetStatus("Cerrando el launcher anterior...", "Versión " + (expected.Length > 0 ? "v" + expected : "nueva"), -1);
                ProcessWaiter.WaitForExit(_opt.WaitPids, target, Process.GetCurrentProcess().Id, 30);
            }
            else
            {
                // PUENTE: este .exe ES el launcher del usuario (lo copió un launcher viejo).
                target = Process.GetCurrentProcess().MainModule.FileName;
                Log.Write("Modo puente: " + target);
                if (_opt.Source.Length > 0 && File.Exists(_opt.Source))
                {
                    // --source <exe>: instalar un launcher ya descargado (recuperación manual).
                    source = Path.Combine(Cfg.UpdatesDir, "CFL-Launcher-local.exe");
                    File.Copy(Path.GetFullPath(_opt.Source), source, true);
                }
                else
                {
                    _ui.SetStatus("Buscando la última versión...", "Conectando con GitHub", -1);
                    ReleaseInfo rel = Releases.Latest();
                    expected = rel.Version;
                    Log.Write(string.Format("Último release: v{0} ({1} bytes) {2}", rel.Version, rel.Size, rel.Url));
                    source = Path.Combine(Cfg.UpdatesDir, "CFL-Launcher-" + (rel.Version.Length > 0 ? rel.Version : "latest") + ".exe");
                    Downloader.Download(rel, source, _ui);
                }
                _ui.SetStatus("Verificando la versión descargada...", "Prueba de arranque", -1);
                Verifier.SelfTest(source, expected);
            }

            if (string.Equals(source, target, StringComparison.OrdinalIgnoreCase))
                throw new UpdateException("Origen y destino son el mismo archivo.");

            _ui.SetStatus("Instalando " + (expected.Length > 0 ? "v" + expected : "la actualización") + "...", "Reemplazando el ejecutable", -1);
            _ui.AllowCancel(false);
            _swapStarted = true;
            backup = target + ".old";
            Swapper.SwapWithElevation(source, target, ref backup);
            swapped = true;
            Log.Write("Reemplazo correcto (hash verificado). Respaldo: " + backup);

            _ui.SetStatus("Abriendo CFL Launcher...", "Esperando a que la nueva versión arranque", -1);
            TryDelete(Cfg.AckFile);
            string args = string.Format("--updated-from {0} --update-token {1}", Quote(_opt.From.Length > 0 ? _opt.From : "bridge"), token);
            Process launched = Launcher.Start(target, args, null);
            if (launched == null) throw new UpdateException("Windows no permitió abrir el launcher actualizado.");

            AckResult ack = AckWaiter.Wait(token, launched, Cfg.AckTimeoutSeconds, _ui);
            if (ack == AckResult.Died)
            {
                Log.Write("El launcher nuevo se cerró sin confirmar el arranque -> restaurando respaldo");
                Rollback(target, backup);
                throw new UpdateException("La nueva versión no pudo iniciar. Se restauró la versión anterior.");
            }
            if (ack == AckResult.Timeout)
                Log.Write("Sin confirmación tras " + Cfg.AckTimeoutSeconds + " s, pero el proceso sigue vivo (PC lenta). Se conserva.");
            else
                Log.Write("Arranque confirmado por la versión nueva.");

            _ui.SetStatus("¡Listo! CFL Launcher " + (expected.Length > 0 ? "v" + expected : "") + " está abierto.", "Actualización verificada", 100);
            Cleanup(source, backup);
            _ui.CloseSoon(1200);
        }
        catch (Exception ex)
        {
            ExitCode = 1;
            Log.Write("ERROR: " + ex);
            string msg = (ex is UpdateException || ex is WebException || ex is IOException || ex is UnauthorizedAccessException)
                ? ex.Message : ex.ToString();
            if (_opt.Apply && !swapped && File.Exists(target))
                Launcher.Start(target, "", null);            // el viejo sigue intacto: reabrirlo
            _ui.ShowError(msg);
        }
    }

    private static string Quote(string s) { return "\"" + s.Replace("\"", "") + "\""; }

    private static void Rollback(string target, string backup)
    {
        try
        {
            if (!File.Exists(backup)) return;
            for (int i = 0; i < 20; i++)
            {
                try
                {
                    if (File.Exists(target)) File.Delete(target);
                    File.Move(backup, target);
                    Log.Write("Respaldo restaurado.");
                    Launcher.Start(target, "", null);
                    return;
                }
                catch (IOException) { Thread.Sleep(500); }
                catch (UnauthorizedAccessException) { Thread.Sleep(500); }
            }
        }
        catch (Exception ex) { Log.Write("Rollback falló: " + ex.Message); }
    }

    private void Cleanup(string source, string backup)
    {
        TryDelete(source);
        if (!TryDelete(backup))
        {
            // En modo puente el respaldo es este mismo .exe (sigue en uso):
            // borrarlo unos segundos después de cerrar. El launcher también
            // limpia "*.old" junto a su .exe al arrancar.
            try
            {
                var psi = new ProcessStartInfo("cmd.exe",
                    "/c ping 127.0.0.1 -n 4 >nul & del /f /q \"" + backup + "\"");
                psi.CreateNoWindow = true;
                psi.UseShellExecute = false;
                Process.Start(psi);
            }
            catch { }
        }
    }

    internal static bool TryDelete(string path)
    {
        try
        {
            if (string.IsNullOrEmpty(path) || !File.Exists(path)) return true;
            File.SetAttributes(path, FileAttributes.Normal);
            File.Delete(path);
            return true;
        }
        catch { return false; }
    }
}

internal sealed class UpdateException : Exception
{
    public UpdateException(string msg) : base(msg) { }
}

// ─────────────────────────────────────────────────────────────────────────
internal sealed class ReleaseInfo
{
    public string Version = "", Url = "", Sha256 = "";
    public long Size;
}

internal static class Releases
{
    public static ReleaseInfo Latest()
    {
        try { return FromApi(); }
        catch (Exception ex)
        {
            Log.Write("API de GitHub falló (" + ex.Message + "); probando redirección");
            if (Cfg.ApiOverride.Length > 0) throw;
        }
        return FromRedirect();
    }

    private static HttpWebRequest Request(string url)
    {
        var req = (HttpWebRequest)WebRequest.Create(url);
        req.UserAgent = "CFL-Launcher-Updater/" + BuildInfo.Version;
        req.Timeout = 20000;
        req.ReadWriteTimeout = 30000;
        return req;
    }

    private static ReleaseInfo FromApi()
    {
        var req = Request(Cfg.ApiLatest);
        req.Accept = "application/vnd.github+json";
        string json;
        using (var resp = (HttpWebResponse)req.GetResponse())
        using (var sr = new StreamReader(resp.GetResponseStream(), Encoding.UTF8))
            json = sr.ReadToEnd();
        var data = new JavaScriptSerializer().DeserializeObject(json) as Dictionary<string, object>;
        if (data == null) throw new UpdateException("Respuesta inválida de GitHub.");
        var rel = new ReleaseInfo();
        rel.Version = Convert.ToString(Get(data, "tag_name")).TrimStart('v', 'V');
        var assets = Get(data, "assets") as object[];
        if (assets != null)
        {
            foreach (object o in assets)
            {
                var a = o as Dictionary<string, object>;
                if (a == null) continue;
                if (!string.Equals(Convert.ToString(Get(a, "name")), Cfg.RealAsset, StringComparison.OrdinalIgnoreCase)) continue;
                rel.Url = Convert.ToString(Get(a, "browser_download_url"));
                rel.Size = Convert.ToInt64(Get(a, "size") ?? 0);
                string digest = Convert.ToString(Get(a, "digest") ?? "");
                if (digest.StartsWith("sha256:", StringComparison.OrdinalIgnoreCase))
                    rel.Sha256 = digest.Substring(7).ToLowerInvariant();
            }
        }
        if (rel.Url.Length == 0) throw new UpdateException("El último release no contiene " + Cfg.RealAsset + ".");
        return rel;
    }

    private static ReleaseInfo FromRedirect()
    {
        var req = Request(Cfg.LatestPage);
        req.Method = "HEAD";
        req.AllowAutoRedirect = false;
        string location;
        using (var resp = (HttpWebResponse)req.GetResponse())
            location = resp.Headers["Location"] ?? "";
        Match m = Regex.Match(location, "/releases/tag/([^/?#]+)");
        if (!m.Success) throw new UpdateException("No se pudo averiguar la última versión en GitHub.");
        var rel = new ReleaseInfo();
        string tag = Uri.UnescapeDataString(m.Groups[1].Value);
        rel.Version = tag.TrimStart('v', 'V');
        rel.Url = "https://github.com/" + Cfg.Owner + "/" + Cfg.Repo + "/releases/download/" + tag + "/" + Cfg.RealAsset;
        return rel;
    }

    private static object Get(Dictionary<string, object> d, string key)
    {
        object v;
        return d.TryGetValue(key, out v) ? v : null;
    }
}

internal static class Downloader
{
    public static void Download(ReleaseInfo rel, string dest, UpdateForm ui)
    {
        string part = dest + ".download";
        Exception last = null;
        for (int attempt = 1; attempt <= 3; attempt++)
        {
            try
            {
                DownloadOnce(rel, part, ui);
                UpdateJob.TryDelete(dest);
                File.Move(part, dest);
                return;
            }
            catch (Exception ex)
            {
                last = ex;
                Log.Write(string.Format("Descarga intento {0} falló: {1}", attempt, ex.Message));
                UpdateJob.TryDelete(part);
                if (attempt < 3)
                {
                    ui.SetStatus("Reintentando la descarga...", ex.Message, -1);
                    Thread.Sleep(2000 * attempt);
                }
            }
        }
        throw new UpdateException("No se pudo descargar el launcher: " + (last != null ? last.Message : ""));
    }

    private static void DownloadOnce(ReleaseInfo rel, string part, UpdateForm ui)
    {
        var req = (HttpWebRequest)WebRequest.Create(rel.Url);
        req.UserAgent = "CFL-Launcher-Updater/" + BuildInfo.Version;
        req.Timeout = 30000;
        req.ReadWriteTimeout = 60000;
        req.AllowAutoRedirect = true;
        using (var sha = SHA256.Create())
        using (var resp = (HttpWebResponse)req.GetResponse())
        using (var input = resp.GetResponseStream())
        using (var output = new FileStream(part, FileMode.Create, FileAccess.Write, FileShare.None, 1 << 16))
        {
            long total = resp.ContentLength > 0 ? resp.ContentLength : rel.Size;
            long done = 0;
            var buffer = new byte[1 << 16];
            var sw = Stopwatch.StartNew();
            long lastUi = -1000;
            int read;
            while ((read = input.Read(buffer, 0, buffer.Length)) > 0)
            {
                output.Write(buffer, 0, read);
                sha.TransformBlock(buffer, 0, read, null, 0);
                done += read;
                if (sw.ElapsedMilliseconds - lastUi >= 150)
                {
                    lastUi = sw.ElapsedMilliseconds;
                    double secs = Math.Max(0.001, sw.Elapsed.TotalSeconds);
                    double speed = done / secs;
                    string detail = total > 0
                        ? string.Format("{0:0.0} de {1:0.0} MB · {2:0.0} MB/s", done / 1048576.0, total / 1048576.0, speed / 1048576.0)
                        : string.Format("{0:0.0} MB · {1:0.0} MB/s", done / 1048576.0, speed / 1048576.0);
                    int pct = total > 0 ? (int)Math.Min(99, done * 100 / total) : -1;
                    ui.SetStatus("Descargando CFL Launcher" + (rel.Version.Length > 0 ? " v" + rel.Version : "") + "...", detail, pct);
                }
            }
            sha.TransformFinalBlock(new byte[0], 0, 0);
            output.Flush(true);
            if (rel.Size > 0 && done != rel.Size)
                throw new IOException(string.Format("Descarga incompleta ({0} de {1} bytes).", done, rel.Size));
            if (done < Cfg.MinExeBytes)
                throw new IOException("El archivo descargado es demasiado pequeño.");
            string hex = BitConverter.ToString(sha.Hash).Replace("-", "").ToLowerInvariant();
            if (rel.Sha256.Length > 0 && hex != rel.Sha256)
                throw new IOException("El archivo descargado está dañado (SHA-256 no coincide).");
            Log.Write("Descargado " + done + " bytes, SHA-256 " + hex);
        }
        using (var fs = File.OpenRead(part))
        {
            if (fs.ReadByte() != 'M' || fs.ReadByte() != 'Z')
                throw new IOException("El archivo descargado no es un .exe válido.");
        }
    }
}

internal static class Verifier
{
    // Un fallo de la prueba puede ser pasajero (antivirus escaneando el .exe
    // recién descargado, reinicio del driver de video...): reintentar una vez.
    public static void SelfTest(string exe, string expectedVersion)
    {
        try { SelfTestOnce(exe, expectedVersion); }
        catch (UpdateException ex)
        {
            if (ex.Message.StartsWith("El archivo publicado es")) throw;   // versión equivocada: no reintentar
            Log.Write("Prueba de arranque falló (" + ex.Message + "); reintentando en 3 s");
            Thread.Sleep(3000);
            SelfTestOnce(exe, expectedVersion);
        }
    }

    // Arranca el launcher descargado con --self-test --report y compara su versión.
    private static void SelfTestOnce(string exe, string expectedVersion)
    {
        string report = Path.Combine(Cfg.UpdatesDir, "selftest-" + Guid.NewGuid().ToString("N").Substring(0, 8) + ".json");
        try
        {
            var psi = new ProcessStartInfo(exe, "--self-test --report \"" + report + "\"");
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            Launcher.CleanEnvironment(psi);
            using (Process p = Process.Start(psi))
            {
                if (!p.WaitForExit(150000))
                {
                    try { p.Kill(); } catch { }
                    throw new UpdateException("El launcher descargado tardó demasiado en su prueba de arranque.");
                }
                if (p.ExitCode != 0)
                    throw new UpdateException("El launcher descargado no arrancó (código " + p.ExitCode + ").");
            }
            if (!File.Exists(report))
                throw new UpdateException("El launcher descargado no reportó su versión.");
            var data = new JavaScriptSerializer().DeserializeObject(File.ReadAllText(report, Encoding.UTF8)) as Dictionary<string, object>;
            object v;
            string got = (data != null && data.TryGetValue("version", out v)) ? Convert.ToString(v) : "";
            Log.Write("Prueba de arranque: v" + got);
            if (expectedVersion.Length > 0 && VersionUtil.Compare(got, expectedVersion) != 0)
                throw new UpdateException(string.Format(
                    "El archivo publicado es v{0}, no v{1}. Avísale al administrador del launcher.", got, expectedVersion));
        }
        finally { UpdateJob.TryDelete(report); }
    }
}

internal static class VersionUtil
{
    public static int Compare(string a, string b)
    {
        int[] x = Parse(a), y = Parse(b);
        for (int i = 0; i < 4; i++)
            if (x[i] != y[i]) return x[i].CompareTo(y[i]);
        return 0;
    }

    private static int[] Parse(string v)
    {
        var r = new int[4];
        int i = 0;
        foreach (Match m in Regex.Matches(v ?? "", "\\d+"))
        {
            if (i >= 4) break;
            int n;
            int.TryParse(m.Value, out n);
            r[i++] = n;
        }
        return r;
    }
}

internal static class ProcessWaiter
{
    // Espera a los PIDs indicados y a cualquier proceso que corra desde
    // "target". Pasado el plazo, cierra a la fuerza SOLO esos procesos.
    public static void WaitForExit(List<int> pids, string target, int selfPid, int seconds)
    {
        var deadline = DateTime.UtcNow.AddSeconds(seconds);
        while (DateTime.UtcNow < deadline)
        {
            if (Alive(pids, target, selfPid).Count == 0) { Thread.Sleep(400); return; }
            Thread.Sleep(300);
        }
        foreach (Process p in Alive(pids, target, selfPid))
        {
            try { Log.Write("Forzando cierre del launcher viejo (pid " + p.Id + ")"); p.Kill(); p.WaitForExit(5000); }
            catch { }
        }
        Thread.Sleep(500);
    }

    private static List<Process> Alive(List<int> pids, string target, int selfPid)
    {
        var list = new List<Process>();
        foreach (int pid in pids)
        {
            try
            {
                Process p = Process.GetProcessById(pid);
                if (!p.HasExited) list.Add(p);
            }
            catch { }
        }
        string name = Path.GetFileNameWithoutExtension(target);
        foreach (Process p in Process.GetProcessesByName(name))
        {
            try
            {
                if (p.Id == selfPid || list.Exists(q => q.Id == p.Id)) continue;
                string path = p.MainModule.FileName;
                if (string.Equals(Path.GetFullPath(path), target, StringComparison.OrdinalIgnoreCase))
                    list.Add(p);
            }
            catch { }
        }
        return list;
    }
}

internal static class Swapper
{
    public static void SwapWithElevation(string source, string target, ref string backup)
    {
        try
        {
            Swap(source, target, ref backup);
        }
        catch (UnauthorizedAccessException ex)
        {
            Log.Write("Sin permisos en la carpeta del launcher (" + ex.Message + "); pidiendo permisos de administrador");
            var psi = new ProcessStartInfo(Process.GetCurrentProcess().MainModule.FileName,
                string.Format("--swap-only --elevated --source \"{0}\" --target \"{1}\" --backup \"{2}\"", source, target, backup));
            psi.UseShellExecute = true;
            psi.Verb = "runas";
            try
            {
                using (Process p = Process.Start(psi))
                {
                    p.WaitForExit();
                    if (p.ExitCode != 0)
                        throw new UpdateException("No se pudo reemplazar el launcher ni con permisos de administrador.");
                }
            }
            catch (Win32Exception w)
            {
                if (w.NativeErrorCode == 1223)
                    throw new UpdateException("Se canceló el permiso de administrador. El launcher está en una carpeta protegida (" +
                        Path.GetDirectoryName(target) + "); muévelo, por ejemplo, al Escritorio.");
                throw;
            }
            if (!HashesMatch(source, target))
                throw new UpdateException("La copia elevada no coincide con el archivo descargado.");
        }
    }

    // Renombrar el .exe (funciona aunque esté en uso) y copiar el nuevo.
    public static void Swap(string source, string target, ref string backup)
    {
        string sourceHash = Sha256(source);
        if (File.Exists(backup) && !UpdateJob.TryDelete(backup))
            backup = target + ".old-" + DateTime.Now.Ticks;
        string bak = backup;
        bool moved = false;
        if (File.Exists(target))
        {
            Retry(delegate { File.Move(target, bak); }, "renombrar el launcher actual");
            moved = true;
        }
        try
        {
            Retry(delegate { File.Copy(source, target, true); }, "copiar la versión nueva");
            if (!string.Equals(Sha256(target), sourceHash, StringComparison.OrdinalIgnoreCase))
                throw new IOException("La copia quedó distinta al archivo descargado (hash).");
        }
        catch
        {
            if (moved)
            {
                try
                {
                    if (File.Exists(target)) File.Delete(target);
                    File.Move(bak, target);
                    Log.Write("Copia fallida: se dejó el launcher anterior intacto.");
                }
                catch (Exception ex) { Log.Write("No se pudo deshacer el renombrado: " + ex.Message); }
            }
            throw;
        }
    }

    private static void Retry(Action action, string what)
    {
        for (int i = 1; ; i++)
        {
            try { action(); return; }
            catch (UnauthorizedAccessException)
            {
                // Puede ser el antivirus escaneando o falta de permisos reales.
                if (i >= 6) throw;
                Thread.Sleep(700);
            }
            catch (IOException ex)
            {
                if (i >= 30) throw new IOException("No se pudo " + what + ": " + ex.Message, ex);
                Thread.Sleep(500);
            }
        }
    }

    public static bool HashesMatch(string a, string b)
    {
        try { return string.Equals(Sha256(a), Sha256(b), StringComparison.OrdinalIgnoreCase); }
        catch { return false; }
    }

    public static string Sha256(string path)
    {
        using (var sha = SHA256.Create())
        using (var fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete, 1 << 16))
            return BitConverter.ToString(sha.ComputeHash(fs)).Replace("-", "");
    }
}

internal static class Launcher
{
    public static Process Start(string exe, string args, string workDir)
    {
        try
        {
            var psi = new ProcessStartInfo(exe, args ?? "");
            psi.UseShellExecute = false;
            psi.WorkingDirectory = workDir ?? Path.GetDirectoryName(exe);
            CleanEnvironment(psi);
            Process p = Process.Start(psi);
            Log.Write("Abierto: " + exe + " " + args + " (pid " + (p != null ? p.Id : 0) + ")");
            return p;
        }
        catch (Exception ex)
        {
            Log.Write("No se pudo abrir " + exe + ": " + ex.Message);
            return null;
        }
    }

    // Variables de PyInstaller heredadas harían que el .exe nuevo reutilice la
    // carpeta temporal del viejo (interfaz vieja / "Failed to load Python DLL").
    public static void CleanEnvironment(ProcessStartInfo psi)
    {
        var remove = new List<string>();
        foreach (string key in psi.EnvironmentVariables.Keys)
        {
            string up = key.ToUpperInvariant();
            if (up.StartsWith("_PYI") || up.StartsWith("PYINSTALLER_") || up == "_MEIPASS2")
                remove.Add(key);
        }
        foreach (string key in remove) psi.EnvironmentVariables.Remove(key);
        psi.EnvironmentVariables["PYINSTALLER_RESET_ENVIRONMENT"] = "1";
    }
}

internal enum AckResult { Ok, Died, Timeout }

internal static class AckWaiter
{
    public static AckResult Wait(string token, Process launched, int seconds, UpdateForm ui)
    {
        var sw = Stopwatch.StartNew();
        while (sw.Elapsed.TotalSeconds < seconds)
        {
            if (ReadToken() == token) return AckResult.Ok;
            bool exited;
            try { exited = launched.HasExited; } catch { exited = false; }
            if (exited)
            {
                // Margen por si escribió el ack justo al cerrarse.
                Thread.Sleep(500);
                if (ReadToken() == token) return AckResult.Ok;
                int code = 0;
                try { code = launched.ExitCode; } catch { }
                Log.Write("El launcher nuevo terminó con código " + code + " sin confirmar.");
                return AckResult.Died;
            }
            int s = (int)sw.Elapsed.TotalSeconds;
            if (s >= 8)
                ui.SetStatus("Abriendo CFL Launcher...", "La primera apertura tras actualizar puede tardar (" + s + " s)", -1);
            Thread.Sleep(250);
        }
        return AckResult.Timeout;
    }

    private static string ReadToken()
    {
        try
        {
            if (!File.Exists(Cfg.AckFile)) return null;
            string json;
            using (var fs = new FileStream(Cfg.AckFile, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
            using (var sr = new StreamReader(fs, Encoding.UTF8))
                json = sr.ReadToEnd();
            var data = new JavaScriptSerializer().DeserializeObject(json) as Dictionary<string, object>;
            object t;
            return (data != null && data.TryGetValue("token", out t)) ? Convert.ToString(t) : null;
        }
        catch { return null; }
    }
}

// ─────────────────────────────────────────────────────────────────────────
// Ventana (oscura, como el launcher)
// ─────────────────────────────────────────────────────────────────────────
internal sealed class UpdateForm : Form
{
    private static readonly Color Bg = Color.FromArgb(10, 14, 20);
    private static readonly Color Card = Color.FromArgb(18, 22, 31);
    private static readonly Color Border = Color.FromArgb(40, 46, 58);
    private static readonly Color Text1 = Color.FromArgb(216, 222, 228);
    private static readonly Color Muted = Color.FromArgb(125, 133, 144);
    private static readonly Color Accent = Color.FromArgb(249, 115, 22);
    private static readonly Color AccentHi = Color.FromArgb(251, 146, 60);
    private static readonly Color ErrorCol = Color.FromArgb(248, 113, 113);

    public event Action CancelRequested;

    private string _status = "Preparando actualización...";
    private string _detail = "";
    private int _percent = -1;
    private bool _error;
    private bool _canCancel = true;
    private bool _closingAllowed;
    private float _marquee;
    private readonly System.Windows.Forms.Timer _anim = new System.Windows.Forms.Timer();
    private readonly Font _fTitle = new Font("Segoe UI", 8.5f, FontStyle.Bold);
    private readonly Font _fStatus = new Font("Segoe UI Semibold", 11.5f, FontStyle.Regular);
    private readonly Font _fDetail = new Font("Segoe UI", 9f, FontStyle.Regular);
    private readonly Font _fClose = new Font("Segoe UI", 10f, FontStyle.Regular);
    private Rectangle _closeRect;
    private bool _closeHover;
    private Image _logo;

    public UpdateForm()
    {
        Text = "Actualizador de CFL Launcher";
        FormBorderStyle = FormBorderStyle.None;
        StartPosition = FormStartPosition.CenterScreen;
        ClientSize = new Size(470, 168);
        BackColor = Bg;
        DoubleBuffered = true;
        ShowInTaskbar = true;
        try
        {
            Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            _logo = new Icon(Icon, 48, 48).ToBitmap();
        }
        catch { }
        _anim.Interval = 33;
        _anim.Tick += delegate { _marquee = (_marquee + 0.018f) % 1.4f; Invalidate(BarRect()); };
        _anim.Start();
        _closeRect = new Rectangle(ClientSize.Width - 38, 8, 28, 24);
    }

    protected override void OnHandleCreated(EventArgs e)
    {
        base.OnHandleCreated(e);
        try
        {
            int pref = 2; // DWMWCP_ROUND (Windows 11)
            DwmSetWindowAttribute(Handle, 33, ref pref, sizeof(int));
        }
        catch { }
    }

    [DllImport("dwmapi.dll")]
    private static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int value, int size);
    [DllImport("user32.dll")]
    private static extern bool ReleaseCapture();
    [DllImport("user32.dll")]
    private static extern IntPtr SendMessage(IntPtr hWnd, int msg, int wParam, int lParam);

    private Rectangle BarRect() { return new Rectangle(24, 128, ClientSize.Width - 48, 8); }

    public void SetStatus(string status, string detail, int percent)
    {
        Ui(delegate
        {
            _status = status ?? "";
            _detail = detail ?? "";
            _percent = percent;
            _anim.Enabled = percent < 0 && !_error;
            Invalidate();
        });
    }

    public void AllowCancel(bool allow) { Ui(delegate { _canCancel = allow; Invalidate(); }); }

    public void ShowError(string message)
    {
        Ui(delegate
        {
            _error = true;
            _anim.Enabled = false;
            _status = "No se pudo completar la actualización";
            _detail = message;
            _percent = 100;
            _closingAllowed = true;
            Invalidate();
            var r = MessageBox.Show(this,
                message + "\r\n\r\nRegistro: " + Path.Combine(Cfg.LogsDir, "updater.log") +
                "\r\n\r\n¿Abrir la página de descargas para bajar el launcher manualmente?",
                "CFL Launcher", MessageBoxButtons.YesNo, MessageBoxIcon.Warning);
            if (r == DialogResult.Yes)
            {
                try { Process.Start(Cfg.ReleasesPage); } catch { }
            }
            Close();
        });
    }

    public void CloseSoon(int ms)
    {
        Ui(delegate
        {
            _closingAllowed = true;
            if (ms <= 0) { Close(); return; }
            var t = new System.Windows.Forms.Timer();
            t.Interval = ms;
            t.Tick += delegate { t.Stop(); Close(); };
            t.Start();
        });
    }

    private void Ui(MethodInvoker action)
    {
        if (IsDisposed) return;
        try
        {
            if (InvokeRequired) BeginInvoke(action);
            else action();
        }
        catch (ObjectDisposedException) { }
        catch (InvalidOperationException) { }
    }

    protected override void OnMouseDown(MouseEventArgs e)
    {
        base.OnMouseDown(e);
        if (e.Button != MouseButtons.Left) return;
        if (_closeRect.Contains(e.Location))
        {
            if (_canCancel || _error)
            {
                Action h = CancelRequested;
                if (h != null && !_error) h();
                else { _closingAllowed = true; Close(); }
            }
            return;
        }
        ReleaseCapture();
        SendMessage(Handle, 0xA1, 0x2, 0); // WM_NCLBUTTONDOWN / HTCAPTION: arrastrar
    }

    protected override void OnMouseMove(MouseEventArgs e)
    {
        base.OnMouseMove(e);
        bool hover = _closeRect.Contains(e.Location);
        if (hover != _closeHover) { _closeHover = hover; Invalidate(_closeRect); }
        Cursor = hover && (_canCancel || _error) ? Cursors.Hand : Cursors.Default;
    }

    protected override void OnFormClosing(FormClosingEventArgs e)
    {
        // Durante el reemplazo no se debe cerrar (Alt+F4 incluido).
        if (!_closingAllowed && !_canCancel && !_error && e.CloseReason == CloseReason.UserClosing)
        {
            e.Cancel = true;
            return;
        }
        base.OnFormClosing(e);
    }

    protected override void OnPaint(PaintEventArgs e)
    {
        Graphics g = e.Graphics;
        g.SmoothingMode = SmoothingMode.AntiAlias;
        g.TextRenderingHint = System.Drawing.Text.TextRenderingHint.ClearTypeGridFit;
        int w = ClientSize.Width, h = ClientSize.Height;

        using (var pen = new Pen(Border)) g.DrawRectangle(pen, 0, 0, w - 1, h - 1);

        if (_logo != null) g.DrawImage(_logo, new Rectangle(24, 26, 40, 40));
        using (var b = new SolidBrush(Accent))
            g.DrawString("CFL LAUNCHER · ACTUALIZADOR", _fTitle, b, 76, 24);

        var statusRect = new RectangleF(76, 42, w - 76 - 24, 26);
        var detailRect = new RectangleF(76, 70, w - 76 - 24, 44);
        using (var b = new SolidBrush(_error ? ErrorCol : Text1))
        using (var sf = new StringFormat { Trimming = StringTrimming.EllipsisCharacter, FormatFlags = StringFormatFlags.NoWrap })
            g.DrawString(_status, _fStatus, b, statusRect, sf);
        using (var b = new SolidBrush(Muted))
        using (var sf = new StringFormat { Trimming = StringTrimming.EllipsisWord })
            g.DrawString(_detail, _fDetail, b, detailRect, sf);

        // Barra de progreso (determinada o indeterminada)
        Rectangle bar = BarRect();
        using (var track = RoundRect(bar, 4))
        using (var b = new SolidBrush(Card))
            g.FillPath(b, track);
        Region old = g.Clip;
        using (var clip = RoundRect(bar, 4))
        {
            g.SetClip(clip, CombineMode.Intersect);
            Color c1 = _error ? ErrorCol : Accent, c2 = _error ? ErrorCol : AccentHi;
            if (_percent >= 0)
            {
                int fill = (int)(bar.Width * Math.Min(100, _percent) / 100.0);
                if (fill > 0)
                {
                    var r = new Rectangle(bar.X, bar.Y, fill, bar.Height);
                    using (var lg = new LinearGradientBrush(new Rectangle(bar.X - 1, bar.Y, bar.Width + 2, bar.Height), c1, c2, 0f))
                        g.FillRectangle(lg, r);
                }
            }
            else
            {
                int segW = bar.Width / 3;
                int x = bar.X + (int)((_marquee - 0.4f) * bar.Width);
                var r = new Rectangle(x, bar.Y, segW, bar.Height);
                using (var lg = new LinearGradientBrush(new Rectangle(r.X - 1, r.Y, r.Width + 2, r.Height), Color.FromArgb(0, c1), c2, 0f))
                    g.FillRectangle(lg, r);
            }
        }
        g.Clip = old;

        if (_percent >= 0 && !_error)
        {
            using (var b = new SolidBrush(Muted))
            using (var sf = new StringFormat { Alignment = StringAlignment.Far })
                g.DrawString(_percent + "%", _fDetail, b, new RectangleF(bar.X, bar.Bottom + 6, bar.Width, 18), sf);
        }

        if (_canCancel || _error)
        {
            if (_closeHover)
                using (var b = new SolidBrush(Color.FromArgb(127, 29, 29)))
                using (var p = RoundRect(_closeRect, 5))
                    g.FillPath(b, p);
            using (var b = new SolidBrush(_closeHover ? Color.White : Muted))
            using (var sf = new StringFormat { Alignment = StringAlignment.Center, LineAlignment = StringAlignment.Center })
                g.DrawString("✕", _fClose, b, _closeRect, sf);
        }
    }

    private static GraphicsPath RoundRect(Rectangle r, int radius)
    {
        var p = new GraphicsPath();
        int d = radius * 2;
        if (r.Width < d || r.Height < d) { p.AddRectangle(r); return p; }
        p.AddArc(r.X, r.Y, d, d, 180, 90);
        p.AddArc(r.Right - d, r.Y, d, d, 270, 90);
        p.AddArc(r.Right - d, r.Bottom - d, d, d, 0, 90);
        p.AddArc(r.X, r.Bottom - d, d, d, 90, 90);
        p.CloseFigure();
        return p;
    }

    protected override void Dispose(bool disposing)
    {
        if (disposing)
        {
            _anim.Dispose();
            _fTitle.Dispose(); _fStatus.Dispose(); _fDetail.Dispose(); _fClose.Dispose();
            if (_logo != null) _logo.Dispose();
        }
        base.Dispose(disposing);
    }
}
