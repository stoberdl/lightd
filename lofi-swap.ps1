param([int]$DelaySeconds = 0, [switch]$TestAudioOnly)
# One-shot: at bedtime, close the YouTube tab in Brave, open the Lofi Girl
# sleep stream, and make sure it is actually playing (checks Brave's audio
# output level; presses "k" on the player if it is silent).

$url   = 'https://www.youtube.com/watch?v=rUxyKA_-grg'
$brave = 'C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe'
$log   = 'D:\lightd\logs\lofi-swap.log'
function Log($m) { Add-Content -Path $log -Value ("{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m) -Encoding ascii }

Add-Type @'
using System; using System.Text; using System.Runtime.InteropServices; using System.Collections.Generic; using System.Diagnostics;
public static class Win {
  public delegate bool P(IntPtr h, IntPtr l);
  [DllImport("user32.dll")] static extern bool EnumWindows(P p, IntPtr l);
  [DllImport("user32.dll")] static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] static extern int GetClassName(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr h, int c);
  [DllImport("user32.dll")] static extern bool IsIconic(IntPtr h);
  [DllImport("user32.dll")] static extern void keybd_event(byte vk, byte sc, uint f, UIntPtr e);
  public static IntPtr Find(string needle) {
    IntPtr found = IntPtr.Zero;
    EnumWindows((h,l)=>{ if(!IsWindowVisible(h)) return true;
      var c=new StringBuilder(256); GetClassName(h,c,256); if(c.ToString()!="Chrome_WidgetWin_1") return true;
      uint pid; GetWindowThreadProcessId(h,out pid);
      try { if(Process.GetProcessById((int)pid).ProcessName!="brave") return true; } catch { return true; }
      var t=new StringBuilder(512); GetWindowText(h,t,512);
      if(needle==null ? t.Length>0 : t.ToString().Contains(needle)) { found=h; return false; }
      return true; }, IntPtr.Zero);
    return found; }
  public static string Title(IntPtr h) { var t=new StringBuilder(512); GetWindowText(h,t,512); return t.ToString(); }
  public static bool Focus(IntPtr h) {
    if (IsIconic(h)) ShowWindow(h, 9);
    keybd_event(0x12,0,0,UIntPtr.Zero); keybd_event(0x12,0,2,UIntPtr.Zero); // Alt tap unlocks SetForegroundWindow
    SetForegroundWindow(h); System.Threading.Thread.Sleep(400);
    return GetForegroundWindow()==h; }
}

[Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDeviceEnumerator { int NotImpl1(); [PreserveSig] int GetDefaultAudioEndpoint(int flow, int role, out IMMDevice dev); }
[Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDevice { [PreserveSig] int Activate(ref Guid iid, int ctx, IntPtr p, [MarshalAs(UnmanagedType.IUnknown)] out object o); }
[Guid("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioSessionManager2 { int NotImpl1(); int NotImpl2(); [PreserveSig] int GetSessionEnumerator(out IAudioSessionEnumerator e); }
[Guid("E2F5BB11-0570-40CA-ACDD-3AA01277DEE8"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioSessionEnumerator { [PreserveSig] int GetCount(out int n); [PreserveSig] int GetSession(int i, out IAudioSessionControl2 s); }
[Guid("bfb7ff88-7239-4fc9-8fa2-07c950be9c6d"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioSessionControl2 { int a(); int b(); int c(); int d(); int e(); int f(); int g(); int h(); int i();
  int j(); int k(); [PreserveSig] int GetProcessId(out uint pid); }
[Guid("C02216F6-8C67-4B5B-9D00-D008E73E0064"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioMeterInformation { [PreserveSig] int GetPeakValue(out float peak); }
[ComImport, Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")] class MMDeviceEnumeratorCo { }

public static class Audio {
  // Loudest current peak across all of Brave's audio sessions on the default output.
  public static float BravePeak() {
    var en = (IMMDeviceEnumerator)new MMDeviceEnumeratorCo(); IMMDevice dev; en.GetDefaultAudioEndpoint(0, 1, out dev);
    var iid = typeof(IAudioSessionManager2).GUID; object o; dev.Activate(ref iid, 23, IntPtr.Zero, out o);
    IAudioSessionEnumerator se; ((IAudioSessionManager2)o).GetSessionEnumerator(out se);
    int n; se.GetCount(out n); float max = 0;
    for (int i = 0; i < n; i++) { IAudioSessionControl2 s; se.GetSession(i, out s); uint pid; s.GetProcessId(out pid);
      string name = ""; try { name = Process.GetProcessById((int)pid).ProcessName; } catch { }
      if (name != "brave") continue;
      float p; ((IAudioMeterInformation)s).GetPeakValue(out p); if (p > max) max = p; }
    return max; }
}
'@

# Peak sampled over ~3 s, so a quiet moment does not read as "paused".
function Test-Playing { $m = 0; 1..15 | ForEach-Object { $p = [Audio]::BravePeak(); if ($p -gt $m) { $m = $p }; Start-Sleep -Milliseconds 200 }; return $m -gt 0.001 }

if ($TestAudioOnly) { "brave audible: " + (Test-Playing); return }

if ($DelaySeconds -gt 0) { Start-Sleep -Seconds $DelaySeconds }
Add-Type -AssemblyName System.Windows.Forms
Log 'lofi swap starting'

# 1. Close the YouTube tab. Ctrl+W closes only the active tab, which does not
#    trip Brave's "close window with multiple tabs?" confirmation.
$yt = [Win]::Find(' - YouTube - Brave')
if ($yt -ne [IntPtr]::Zero) {
    $title = [Win]::Title($yt)
    if ([Win]::Focus($yt)) {
        [System.Windows.Forms.SendKeys]::SendWait('^w')
        Log "closed tab: $title"
    } else { Log "could not focus YouTube window; leaving it open: $title" }
    Start-Sleep -Seconds 2
} else { Log 'no YouTube window open' }

# 2. Open the sleep stream (new tab in the running Brave, or a fresh Brave).
if (Get-Process brave -ErrorAction SilentlyContinue) {
    Start-Process $brave -ArgumentList $url
} else {
    Start-Process $brave -ArgumentList '--disable-features=Dav1dVideoDecoder', '--autoplay-policy=no-user-gesture-required', $url
}
Log 'opened lofi sleep stream'

# 3. Make sure it plays: if Brave is silent once the page has loaded, press
#    "k" (YouTube's play/pause) on that tab. Up to two tries.
Start-Sleep -Seconds 15
for ($try = 1; $try -le 2; $try++) {
    if (Test-Playing) { Log 'playing'; break }
    $w = [Win]::Find('lofi hip hop radio')
    if ($w -eq [IntPtr]::Zero) { $w = [Win]::Find(' - YouTube - Brave') }
    if ($w -ne [IntPtr]::Zero -and [Win]::Focus($w)) {
        [System.Windows.Forms.SendKeys]::SendWait('k'); Log "silent - pressed play (try $try)"
    } else { Log "silent and could not focus the lofi tab (try $try)" }
    Start-Sleep -Seconds 6
}
if (Test-Playing) { Log 'done: lofi is playing' } else { Log 'done: could not confirm playback' }

# 4. Screen off (audio keeps playing; moving the mouse wakes it).
Add-Type @'
using System; using System.Runtime.InteropServices;
public static class Monitor { [DllImport("user32.dll")] public static extern IntPtr PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
  public static void Off() { PostMessage((IntPtr)0xFFFF, 0x0112, (IntPtr)0xF170, (IntPtr)2); } }
'@
Start-Sleep -Seconds 2
[Monitor]::Off()
Log 'screen off'
