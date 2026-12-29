using System;
using System.Collections.Concurrent;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;

static class JarvisClapSentinel
{
    private const int SampleRate = 16000;
    private const int BlockSamples = 512; // 32 ms
    private const int NumBuffers = 4;
    private const uint WAVE_MAPPER = 0xFFFFFFFF;
    private const uint CALLBACK_FUNCTION = 0x00030000;
    private const uint WIM_DATA = 0x3C0;
    private const uint SYNCHRONIZE = 0x00100000;
    private const uint EVENT_MODIFY_STATE = 0x0002;
    private const uint SND_MEMORY = 0x0004;
    private const uint SND_ASYNC = 0x0001;

    private const string SentinelMutexName = @"Local\JarvisStandaloneSentinelMutex";
    private const string VoiceMutexName = @"Local\JarvisStandaloneVoiceMutex";
    private const string WakeEventName = @"Local\JarvisClapWakeEvent";

    private delegate void WaveInProc(IntPtr hwi, uint uMsg, IntPtr dwInstance, IntPtr dwParam1, IntPtr dwParam2);

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct WAVEINCAPSW
    {
        public ushort wMid, wPid;
        public uint vDriverVersion;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)]
        public string szPname;
        public uint dwFormats;
        public ushort wChannels, wReserved1;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct WAVEFORMATEX
    {
        public ushort wFormatTag, nChannels;
        public uint nSamplesPerSec, nAvgBytesPerSec;
        public ushort nBlockAlign, wBitsPerSample, cbSize;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct WAVEHDR
    {
        public IntPtr lpData;
        public uint dwBufferLength, dwBytesRecorded;
        public IntPtr dwUser;
        public uint dwFlags, dwLoops;
        public IntPtr lpNext, reserved;
    }

    [DllImport("winmm.dll")] private static extern uint waveInGetNumDevs();
    [DllImport("winmm.dll", CharSet = CharSet.Unicode)] private static extern uint waveInGetDevCapsW(uint uDeviceID, out WAVEINCAPSW pwic, uint cbwic);
    [DllImport("winmm.dll")] private static extern uint waveInOpen(out IntPtr phwi, uint uDeviceID, ref WAVEFORMATEX pwfx, WaveInProc dwCallback, IntPtr dwInstance, uint fdwOpen);
    [DllImport("winmm.dll")] private static extern uint waveInPrepareHeader(IntPtr hwi, IntPtr pwh, uint cbwh);
    [DllImport("winmm.dll")] private static extern uint waveInUnprepareHeader(IntPtr hwi, IntPtr pwh, uint cbwh);
    [DllImport("winmm.dll")] private static extern uint waveInAddBuffer(IntPtr hwi, IntPtr pwh, uint cbwh);
    [DllImport("winmm.dll")] private static extern uint waveInStart(IntPtr hwi);
    [DllImport("winmm.dll")] private static extern uint waveInReset(IntPtr hwi);
    [DllImport("winmm.dll")] private static extern uint waveInClose(IntPtr hwi);
    [DllImport("winmm.dll")] private static extern bool PlaySound(byte[] pszSound, IntPtr hmod, uint fdwSound);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] private static extern IntPtr OpenMutexW(uint dwDesiredAccess, bool bInheritHandle, string lpName);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] private static extern IntPtr OpenEventW(uint dwDesiredAccess, bool bInheritHandle, string lpName);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] private static extern IntPtr CreateEventW(IntPtr lpEventAttributes, bool bManualReset, bool bInitialState, string lpName);
    [DllImport("kernel32.dll")] private static extern bool SetEvent(IntPtr hEvent);
    [DllImport("kernel32.dll")] private static extern bool CloseHandle(IntPtr hObject);
    [DllImport("kernel32.dll")] private static extern bool SetProcessWorkingSetSize(IntPtr proc, IntPtr min, IntPtr max);

    private static volatile bool _running = true;
    private static volatile bool _paused = false;
    private static IntPtr _hWaveIn = IntPtr.Zero;
    private static WaveInProc _waveCallback; // rooted so GC never collects it
    private static readonly BlockingCollection<int> _readyBuffers = new BlockingCollection<int>(8);

    private static byte[] _chimeBoot;
    private static byte[] _chimeWake;
    private static byte[] _chimeDown;
    private static string _appDir;
    private static string _logPath;

    private static void Log(string msg)
    {
        try { File.AppendAllText(_logPath, "[" + DateTime.Now.ToString("HH:mm:ss") + "] " + msg + Environment.NewLine); }
        catch { }
    }

    private static bool IsJarvisRunning()
    {
        IntPtr h = OpenMutexW(SYNCHRONIZE, false, VoiceMutexName);
        if (h != IntPtr.Zero) { CloseHandle(h); return true; }
        return false;
    }

    private static byte[] BuildChimeWav(double[] freqs, double[] durs)
    {
        const int sr = 24000;
        int totalSamples = 0;
        for (int i = 0; i < durs.Length; i++) totalSamples += (int)(sr * durs[i]);
        int dataBytes = totalSamples * 2;
        using (var ms = new MemoryStream(44 + dataBytes))
        using (var bw = new BinaryWriter(ms))
        {
            bw.Write(new char[] { 'R', 'I', 'F', 'F' });
            bw.Write(36 + dataBytes);
            bw.Write(new char[] { 'W', 'A', 'V', 'E', 'f', 'm', 't', ' ' });
            bw.Write(16);
            bw.Write((short)1);
            bw.Write((short)1);
            bw.Write(sr);
            bw.Write(sr * 2);
            bw.Write((short)2);
            bw.Write((short)16);
            bw.Write(new char[] { 'd', 'a', 't', 'a' });
            bw.Write(dataBytes);
            for (int seg = 0; seg < freqs.Length; seg++)
            {
                int n = (int)(sr * durs[seg]);
                int fade = Math.Max(1, (int)(sr * 0.012));
                double w = 2.0 * Math.PI * freqs[seg] / sr;
                for (int i = 0; i < n; i++)
                {
                    double env = 1.0;
                    if (i < fade) env = (double)i / fade;
                    else if (i > n - fade) env = (double)(n - i) / fade;
                    short s = (short)(Math.Sin(w * i) * env * 0.22 * 32767.0);
                    bw.Write(s);
                }
            }
            return ms.ToArray();
        }
    }

    private static void LaunchJarvis()
    {
        if (IsJarvisRunning()) return;
        Log("[Sentinel] Double-clap -> Launching J.A.R.V.I.S...");
        PlaySound(_chimeBoot, IntPtr.Zero, SND_MEMORY | SND_ASYNC);
        try
        {
            string pyw = Path.Combine(_appDir, @".venv\Scripts\pythonw.exe");
            if (!File.Exists(pyw)) pyw = Path.Combine(_appDir, @".venv\Scripts\python.exe");
            if (!File.Exists(pyw)) pyw = "pythonw.exe";
            string script = Path.Combine(_appDir, "jarvis.py");
            Process.Start(new ProcessStartInfo(pyw, "\"" + script + "\" --tray")
            {
                WorkingDirectory = _appDir,
                UseShellExecute = false,
                CreateNoWindow = true
            });
        }
        catch (Exception ex) { Log("[Sentinel] Launch failed: " + ex.Message); }
    }

    private static void SignalJarvisWake()
    {
        Log("[Sentinel] Double-clap -> Signaling running J.A.R.V.I.S. to listen...");
        PlaySound(_chimeWake, IntPtr.Zero, SND_MEMORY | SND_ASYNC);
        try
        {
            IntPtr hEvt = OpenEventW(EVENT_MODIFY_STATE, false, WakeEventName);
            if (hEvt == IntPtr.Zero)
                hEvt = CreateEventW(IntPtr.Zero, false, false, WakeEventName);
            if (hEvt != IntPtr.Zero)
            {
                SetEvent(hEvt);
                CloseHandle(hEvt);
            }
        }
        catch (Exception ex) { Log("[Sentinel] Signal failed: " + ex.Message); }
    }

    private static void WakeOrLaunchJarvisAsync()
    {
        ThreadPool.QueueUserWorkItem(_ =>
        {
            if (IsJarvisRunning()) SignalJarvisWake();
            else LaunchJarvis();
        });
    }

    private static void StopJarvisAsync()
    {
        ThreadPool.QueueUserWorkItem(_ =>
        {
            if (!IsJarvisRunning()) return;
            Log("[Sentinel] Stopping J.A.R.V.I.S...");
            PlaySound(_chimeDown, IntPtr.Zero, SND_MEMORY | SND_ASYNC);
            string escapedDir = _appDir.TrimEnd('\\').Replace("'", "''");
            string ps =
                "$j = Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*jarvis.py*' -and $_.CommandLine -like '*" + escapedDir + "*' }; " +
                "if (-not $j) { $j = Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*jarvis.py*' } }; " +
                "$pids = @($j | ForEach-Object { $_.ProcessId }); " +
                "if ($pids.Count -gt 0) { " +
                "  Get-CimInstance Win32_Process | Where-Object { $pids -contains $_.ParentProcessId } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; " +
                "  $pids | ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue } " +
                "}";
            try
            {
                Process.Start(new ProcessStartInfo("powershell.exe", "-NoProfile -Command \"" + ps + "\"")
                {
                    UseShellExecute = false,
                    CreateNoWindow = true
                });
            }
            catch (Exception ex) { Log("[Sentinel] Stop failed: " + ex.Message); }
        });
    }

    private static uint FindMicDevice(string match)
    {
        string low = (match ?? "").Trim().ToLowerInvariant();
        if (!string.IsNullOrEmpty(low))
        {
            uint count = waveInGetNumDevs();
            for (uint i = 0; i < count; i++)
            {
                WAVEINCAPSW caps;
                if (waveInGetDevCapsW(i, out caps, (uint)Marshal.SizeOf(typeof(WAVEINCAPSW))) == 0)
                {
                    if ((caps.szPname ?? "").ToLowerInvariant().Contains(low))
                    {
                        Log("[Sentinel] Mic [" + i + "]: " + caps.szPname);
                        return i;
                    }
                }
            }
        }
        Log("[Sentinel] Using default Windows mic (WAVE_MAPPER)");
        return WAVE_MAPPER;
    }

    private static Icon CreateTrayIcon(Color accent)
    {
        using (var bmp = new Bitmap(32, 32))
        using (var g = Graphics.FromImage(bmp))
        {
            g.SmoothingMode = System.Drawing.Drawing2D.SmoothingMode.AntiAlias;
            using (var bg = new SolidBrush(Color.FromArgb(13, 17, 23)))
            using (var pen = new Pen(accent, 3f))
            using (var core = new SolidBrush(accent))
            {
                g.FillEllipse(bg, 2, 2, 28, 28);
                g.DrawEllipse(pen, 2, 2, 28, 28);
                g.FillEllipse(core, 10, 10, 12, 12);
            }
            return Icon.FromHandle(bmp.GetHicon());
        }
    }

    [STAThread]
    public static void Main(string[] args)
    {
        bool created;
        using (var mutex = new Mutex(true, SentinelMutexName, out created))
        {
            if (!created) return;

            try { Process.GetCurrentProcess().PriorityClass = ProcessPriorityClass.BelowNormal; } catch { }
            _appDir = AppDomain.CurrentDomain.BaseDirectory;
            _logPath = Path.Combine(_appDir, "clap_sentinel.log");
            _chimeBoot = BuildChimeWav(new[] { 440.0, 554.37, 659.25, 880.0 }, new[] { 0.055, 0.055, 0.06, 0.11 });
            _chimeWake = BuildChimeWav(new[] { 587.33, 880.0 }, new[] { 0.055, 0.09 });
            _chimeDown = BuildChimeWav(new[] { 783.99, 587.33, 392.0 }, new[] { 0.055, 0.055, 0.105 });

            string micMatch = (args != null && args.Length > 0) ? args[0] : "";

            var iconOn = CreateTrayIcon(Color.FromArgb(56, 189, 248));     // Electric Cyan (Jarvis running)
            var iconOff = CreateTrayIcon(Color.FromArgb(245, 158, 11));    // Reactor Amber (Standby to launch)
            var iconPaused = CreateTrayIcon(Color.FromArgb(100, 116, 139)); // Slate (Paused)

            var wakeLaunchItem = new ToolStripMenuItem("Wake / Launch Jarvis Now", null, (s, e) => WakeOrLaunchJarvisAsync());
            var stopItem = new ToolStripMenuItem("Stop Jarvis", null, (s, e) => StopJarvisAsync());
            var pauseItem = new ToolStripMenuItem("Pause Clap Detection", null, (s, e) => { _paused = !_paused; });
            var quitItem = new ToolStripMenuItem("Quit Clap Sentinel", null, (s, e) => { _running = false; Application.Exit(); });

            var menu = new ContextMenuStrip();
            menu.Items.Add(wakeLaunchItem);
            menu.Items.Add(stopItem);
            menu.Items.Add(pauseItem);
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add(quitItem);

            var tray = new NotifyIcon
            {
                Icon = IsJarvisRunning() ? iconOn : iconOff,
                Text = "J.A.R.V.I.S. Clap Sentinel",
                ContextMenuStrip = menu,
                Visible = true
            };
            tray.DoubleClick += (s, e) => WakeOrLaunchJarvisAsync();

            var uiTimer = new System.Windows.Forms.Timer { Interval = 1800 };
            uiTimer.Tick += (s, e) =>
            {
                bool on = IsJarvisRunning();
                tray.Icon = _paused ? iconPaused : (on ? iconOn : iconOff);
                tray.Text = _paused
                    ? "J.A.R.V.I.S. Clap Sentinel — Paused"
                    : (on ? "J.A.R.V.I.S. ON — Double-clap to wake" : "J.A.R.V.I.S. OFF — Double-clap to launch");
                stopItem.Enabled = on;
                pauseItem.Text = _paused ? "Resume Clap Detection" : "Pause Clap Detection";
            };
            uiTimer.Start();

            var audioThread = new Thread(() =>
            {
                uint devId = FindMicDevice(micMatch);
                var fmt = new WAVEFORMATEX
                {
                    wFormatTag = 1,
                    nChannels = 1,
                    nSamplesPerSec = SampleRate,
                    wBitsPerSample = 16,
                    nBlockAlign = 2,
                    nAvgBytesPerSec = SampleRate * 2,
                    cbSize = 0
                };

                _waveCallback = (hwi, uMsg, dwInstance, dwParam1, dwParam2) =>
                {
                    if (uMsg == WIM_DATA && _running)
                    {
                        var hdr = (WAVEHDR)Marshal.PtrToStructure(dwParam1, typeof(WAVEHDR));
                        int idx = hdr.dwUser.ToInt32();
                        _readyBuffers.TryAdd(idx);
                    }
                };

                uint rc = waveInOpen(out _hWaveIn, devId, ref fmt, _waveCallback, IntPtr.Zero, CALLBACK_FUNCTION);
                if (rc != 0)
                {
                    Log("[Sentinel] waveInOpen failed (" + rc + "); retrying WAVE_MAPPER");
                    rc = waveInOpen(out _hWaveIn, WAVE_MAPPER, ref fmt, _waveCallback, IntPtr.Zero, CALLBACK_FUNCTION);
                }
                if (rc != 0)
                {
                    Log("[Sentinel] Fatal audio error: " + rc);
                    return;
                }

                var sampleBufs = new short[NumBuffers][];
                var dataPins = new GCHandle[NumBuffers];
                var hdrPtrs = new IntPtr[NumBuffers];
                int hdrSize = Marshal.SizeOf(typeof(WAVEHDR));

                for (int i = 0; i < NumBuffers; i++)
                {
                    sampleBufs[i] = new short[BlockSamples];
                    dataPins[i] = GCHandle.Alloc(sampleBufs[i], GCHandleType.Pinned);
                    var hdr = new WAVEHDR
                    {
                        lpData = dataPins[i].AddrOfPinnedObject(),
                        dwBufferLength = (uint)(BlockSamples * 2),
                        dwUser = new IntPtr(i)
                    };
                    hdrPtrs[i] = Marshal.AllocHGlobal(hdrSize);
                    Marshal.StructureToPtr(hdr, hdrPtrs[i], false);
                    waveInPrepareHeader(_hWaveIn, hdrPtrs[i], (uint)hdrSize);
                    waveInAddBuffer(_hWaveIn, hdrPtrs[i], (uint)hdrSize);
                }

                waveInStart(_hWaveIn);
                Log("[Sentinel] Native WinMM online. Double-clap to launch or wake J.A.R.V.I.S.");
                try { SetProcessWorkingSetSize(Process.GetCurrentProcess().Handle, new IntPtr(-1), new IntPtr(-1)); } catch { }

                double noiseRms = 0.008;
                bool inSpike = false;
                int spikeFrames = 0;
                double spikePeak = 0.0;
                double spikeHi = 0.0;
                var sw = Stopwatch.StartNew();
                double lastClap = -10.0;
                double lastTrigger = -10.0;

                try
                {
                    while (_running)
                    {
                        int idx;
                        if (!_readyBuffers.TryTake(out idx, 150)) continue;
                        if (!_paused)
                        {
                            short[] buf = sampleBufs[idx];
                            double sumSq = 0, sumAbs = 0, sumDiff = 0, peak = 0;
                            double prev = buf[0] / 32768.0;
                            for (int i = 0; i < BlockSamples; i++)
                            {
                                double v = buf[i] / 32768.0;
                                double av = v < 0 ? -v : v;
                                if (av > peak) peak = av;
                                sumSq += v * v;
                                sumAbs += av;
                                double d = v - prev;
                                sumDiff += d < 0 ? -d : d;
                                prev = v;
                            }
                            double rms = Math.Sqrt(sumSq / BlockSamples);
                            double hiRatio = sumDiff / (sumAbs + 1e-6);

                            if (!inSpike && rms < noiseRms * 3.0)
                                noiseRms = 0.97 * noiseRms + 0.03 * Math.Max(rms, 0.002);

                            double thresh = Math.Max(0.035, noiseRms * 4.2);
                            if (!inSpike)
                            {
                                if (peak >= Math.Max(0.11, thresh * 2.0) && rms >= thresh)
                                {
                                    inSpike = true;
                                    spikeFrames = 1;
                                    spikePeak = peak;
                                    spikeHi = hiRatio;
                                }
                            }
                            else
                            {
                                if (rms >= thresh * 0.60)
                                {
                                    spikeFrames++;
                                    if (peak > spikePeak) spikePeak = peak;
                                    if (hiRatio > spikeHi) spikeHi = hiRatio;
                                }
                                else
                                {
                                    bool isClap = spikeFrames >= 1 && spikeFrames <= 5 && spikePeak >= 0.12 && spikeHi >= 0.55;
                                    inSpike = false;
                                    spikeFrames = 0;
                                    if (isClap)
                                    {
                                        double now = sw.Elapsed.TotalSeconds;
                                        double dt = now - lastClap;
                                        lastClap = now;
                                        if (dt >= 0.14 && dt <= 0.80 && (now - lastTrigger) >= 2.2)
                                        {
                                            lastTrigger = now;
                                            lastClap = -10.0;
                                            WakeOrLaunchJarvisAsync();
                                        }
                                    }
                                }
                            }
                        }
                        if (_running) waveInAddBuffer(_hWaveIn, hdrPtrs[idx], (uint)hdrSize);
                    }
                }
                finally
                {
                    waveInReset(_hWaveIn);
                    for (int i = 0; i < NumBuffers; i++)
                    {
                        waveInUnprepareHeader(_hWaveIn, hdrPtrs[i], (uint)hdrSize);
                        Marshal.FreeHGlobal(hdrPtrs[i]);
                        dataPins[i].Free();
                    }
                    waveInClose(_hWaveIn);
                }
            }) { IsBackground = true };
            audioThread.Start();

            Application.Run();
            _running = false;
            tray.Visible = false;
            tray.Dispose();
        }
    }
}
