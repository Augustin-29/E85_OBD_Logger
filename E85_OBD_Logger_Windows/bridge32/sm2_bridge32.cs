// =============================================================================
// Pont J2534 32-bit (x86) v2 pour Python 64-bit sous Windows 10/11 64-bit
// Support complet :
//   - CAN / D-CAN / ISO15765
//   - ISO14230_PS & ISO9141_PS (Multiplexeur matériel de broches J1962_PINS SM2 Pro)
//   - FAST_INIT (KWP2000 25ms) ET FIVE_BAUD_INIT (5 bauds SBYTE_ARRAY ABS/Airbag/Toit 206)
// =============================================================================
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Globalization;

class SM2Bridge32
{
    const int MSG_HEADER_SIZE = 24;
    const int MSG_DATA_MAX = 4128;
    const int MSG_TOTAL_SIZE = MSG_HEADER_SIZE + MSG_DATA_MAX; // 4152 octets

    const uint SET_CONFIG = 0x02;
    const uint READ_VBATT = 0x03;
    const uint FIVE_BAUD_INIT = 0x04;
    const uint FAST_INIT = 0x05;
    const uint CLEAR_TX_BUFFER = 0x07;
    const uint CLEAR_RX_BUFFER = 0x08;

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool SetDllDirectory(string lpPathName);

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern IntPtr LoadLibrary(string lpFileName);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool FreeLibrary(IntPtr hModule);

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Ansi)]
    static extern IntPtr GetProcAddress(IntPtr hModule, string procName);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PassThruOpenDel(IntPtr pName, out uint pDeviceID);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PassThruCloseDel(uint DeviceID);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PassThruConnectDel(uint DeviceID, uint ProtocolID, uint Flags, uint BaudRate, out uint pChannelID);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PassThruDisconnectDel(uint ChannelID);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PassThruReadMsgsDel(uint ChannelID, IntPtr pMsg, ref uint pNumMsgs, uint Timeout);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PassThruWriteMsgsDel(uint ChannelID, IntPtr pMsg, ref uint pNumMsgs, uint Timeout);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PassThruStartMsgFilterDel(uint ChannelID, uint FilterType, IntPtr pMaskMsg, IntPtr pPatternMsg, IntPtr pFlowControlMsg, out uint pFilterID);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PassThruStopMsgFilterDel(uint ChannelID, uint FilterID);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PassThruIoctlDel(uint HandleID, uint IoctlID, IntPtr pInput, IntPtr pOutput);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PassThruReadVersionDel(uint DeviceID, byte[] pFirmwareVersion, byte[] pDllVersion, byte[] pApiVersion);

    [UnmanagedFunctionPointer(CallingConvention.StdCall)]
    delegate int PassThruGetLastErrorDel(byte[] pErrorDescription);

    static IntPtr hDll = IntPtr.Zero;
    static PassThruOpenDel fnOpen;
    static PassThruCloseDel fnClose;
    static PassThruConnectDel fnConnect;
    static PassThruDisconnectDel fnDisconnect;
    static PassThruReadMsgsDel fnReadMsgs;
    static PassThruWriteMsgsDel fnWriteMsgs;
    static PassThruStartMsgFilterDel fnStartFilter;
    static PassThruStopMsgFilterDel fnStopFilter;
    static PassThruIoctlDel fnIoctl;
    static PassThruReadVersionDel fnReadVersion;
    static PassThruGetLastErrorDel fnGetLastError;

    static IntPtr bufMsg1 = IntPtr.Zero;
    static IntPtr bufMsg2 = IntPtr.Zero;
    static IntPtr bufMsg3 = IntPtr.Zero;
    static byte[] zeroArray = new byte[MSG_TOTAL_SIZE];
    static bool hasOpenDevice = false;
    static uint activeDeviceId = 0;

    static void ZeroMsg(IntPtr ptr)
    {
        Marshal.Copy(zeroArray, 0, ptr, MSG_TOTAL_SIZE);
    }

    static void FillMsg(IntPtr ptr, uint proto, uint txFlags, byte[] data)
    {
        ZeroMsg(ptr);
        int len = data != null ? Math.Min(data.Length, MSG_DATA_MAX) : 0;
        Marshal.WriteInt32(ptr, 0, unchecked((int)proto));
        Marshal.WriteInt32(ptr, 4, 0);
        Marshal.WriteInt32(ptr, 8, unchecked((int)txFlags));
        Marshal.WriteInt32(ptr, 12, 0);
        Marshal.WriteInt32(ptr, 16, len);
        Marshal.WriteInt32(ptr, 20, 0);
        if (len > 0)
        {
            Marshal.Copy(data, 0, IntPtr.Add(ptr, MSG_HEADER_SIZE), len);
        }
    }

    static string GetLastErrText()
    {
        if (fnGetLastError == null) return "";
        byte[] buf = new byte[256];
        try
        {
            fnGetLastError(buf);
            int end = Array.IndexOf<byte>(buf, 0);
            if (end < 0) end = buf.Length;
            return Encoding.ASCII.GetString(buf, 0, end).Replace("|", "/").Replace("\r", " ").Replace("\n", " ").Trim();
        }
        catch
        {
            return "";
        }
    }

    static string BytesToHex(byte[] data, int count)
    {
        if (count <= 0) return "";
        StringBuilder sb = new StringBuilder(count * 2);
        for (int i = 0; i < count; i++)
        {
            sb.Append(data[i].ToString("X2"));
        }
        return sb.ToString();
    }

    static byte[] HexToBytes(string hex)
    {
        if (string.IsNullOrEmpty(hex)) return new byte[0];
        hex = hex.Trim();
        int n = hex.Length / 2;
        byte[] res = new byte[n];
        for (int i = 0; i < n; i++)
        {
            res[i] = byte.Parse(hex.Substring(i * 2, 2), NumberStyles.HexNumber, CultureInfo.InvariantCulture);
        }
        return res;
    }

    static T Bind<T>(string name) where T : class
    {
        IntPtr p = GetProcAddress(hDll, name);
        if (p == IntPtr.Zero) return null;
        return Marshal.GetDelegateForFunctionPointer(p, typeof(T)) as T;
    }

    static string HandleLoad(string dllPath)
    {
        if (hDll != IntPtr.Zero)
        {
            if (hasOpenDevice && fnClose != null)
            {
                try { fnClose(activeDeviceId); } catch { }
                hasOpenDevice = false;
            }
            FreeLibrary(hDll);
            hDll = IntPtr.Zero;
        }

        string dir = Path.GetDirectoryName(dllPath);
        if (!string.IsNullOrEmpty(dir) && Directory.Exists(dir))
        {
            SetDllDirectory(dir);
        }

        hDll = LoadLibrary(dllPath);
        if (hDll == IntPtr.Zero)
        {
            int werr = Marshal.GetLastWin32Error();
            return "ERR|" + werr + "|LoadLibrary Win32Error=" + werr;
        }

        fnOpen = Bind<PassThruOpenDel>("PassThruOpen");
        fnClose = Bind<PassThruCloseDel>("PassThruClose");
        fnConnect = Bind<PassThruConnectDel>("PassThruConnect");
        fnDisconnect = Bind<PassThruDisconnectDel>("PassThruDisconnect");
        fnReadMsgs = Bind<PassThruReadMsgsDel>("PassThruReadMsgs");
        fnWriteMsgs = Bind<PassThruWriteMsgsDel>("PassThruWriteMsgs");
        fnStartFilter = Bind<PassThruStartMsgFilterDel>("PassThruStartMsgFilter");
        fnStopFilter = Bind<PassThruStopMsgFilterDel>("PassThruStopMsgFilter");
        fnIoctl = Bind<PassThruIoctlDel>("PassThruIoctl");
        fnReadVersion = Bind<PassThruReadVersionDel>("PassThruReadVersion");
        fnGetLastError = Bind<PassThruGetLastErrorDel>("PassThruGetLastError");

        if (fnOpen == null || fnClose == null || fnConnect == null || fnReadMsgs == null || fnWriteMsgs == null || fnIoctl == null)
        {
            return "ERR|999|Fonctions PassThru manquantes dans la DLL";
        }
        return "OK|LOADED|" + (IntPtr.Size * 8) + "bit";
    }

    static string ProcessCommand(string line)
    {
        string[] p = line.Split('|');
        string cmd = p[0].Trim().ToUpperInvariant();

        if (cmd == "PING") return "OK|PONG|" + (IntPtr.Size * 8);
        if (cmd == "LOAD")
        {
            if (p.Length < 2) return "ERR|4|Chemin DLL manquant";
            return HandleLoad(p[1]);
        }
        if (hDll == IntPtr.Zero) return "ERR|998|DLL non chargee";

        if (cmd == "OPEN")
        {
            uint devId = 0;
            int ret = fnOpen(IntPtr.Zero, out devId);
            if (ret == 0)
            {
                hasOpenDevice = true;
                activeDeviceId = devId;
                return "OK|" + devId;
            }
            return "ERR|" + ret + "|" + GetLastErrText();
        }
        if (cmd == "CLOSE")
        {
            uint devId = uint.Parse(p[1], CultureInfo.InvariantCulture);
            int ret = fnClose(devId);
            hasOpenDevice = false;
            if (ret == 0) return "OK|0";
            return "ERR|" + ret + "|" + GetLastErrText();
        }
        if (cmd == "VERSION")
        {
            if (fnReadVersion == null) return "ERR|1|PassThruReadVersion non supporte";
            uint devId = uint.Parse(p[1], CultureInfo.InvariantCulture);
            byte[] fw = new byte[128];
            byte[] dll = new byte[128];
            byte[] api = new byte[128];
            int ret = fnReadVersion(devId, fw, dll, api);
            if (ret == 0)
            {
                string sFw = Encoding.ASCII.GetString(fw).Split('\0')[0].Replace("|", "/").Trim();
                string sDll = Encoding.ASCII.GetString(dll).Split('\0')[0].Replace("|", "/").Trim();
                string sApi = Encoding.ASCII.GetString(api).Split('\0')[0].Replace("|", "/").Trim();
                return "OK|" + sFw + "|" + sDll + "|" + sApi;
            }
            return "ERR|" + ret + "|" + GetLastErrText();
        }
        if (cmd == "VBATT")
        {
            uint devId = uint.Parse(p[1], CultureInfo.InvariantCulture);
            IntPtr pOut = Marshal.AllocHGlobal(4);
            try
            {
                Marshal.WriteInt32(pOut, 0, 0);
                int ret = fnIoctl(devId, READ_VBATT, IntPtr.Zero, pOut);
                if (ret == 0)
                {
                    uint mv = unchecked((uint)Marshal.ReadInt32(pOut, 0));
                    return "OK|" + mv;
                }
                return "ERR|" + ret + "|" + GetLastErrText();
            }
            finally
            {
                Marshal.FreeHGlobal(pOut);
            }
        }
        if (cmd == "CONNECT")
        {
            uint devId = uint.Parse(p[1], CultureInfo.InvariantCulture);
            uint proto = uint.Parse(p[2], CultureInfo.InvariantCulture);
            uint flags = uint.Parse(p[3], CultureInfo.InvariantCulture);
            uint baud = uint.Parse(p[4], CultureInfo.InvariantCulture);
            uint chanId = 0;
            int ret = fnConnect(devId, proto, flags, baud, out chanId);
            if (ret == 0) return "OK|" + chanId;
            return "ERR|" + ret + "|" + GetLastErrText();
        }
        if (cmd == "DISCONNECT")
        {
            uint chanId = uint.Parse(p[1], CultureInfo.InvariantCulture);
            int ret = fnDisconnect(chanId);
            if (ret == 0) return "OK|0";
            return "ERR|" + ret + "|" + GetLastErrText();
        }
        if (cmd == "CLEAR_RX")
        {
            uint chanId = uint.Parse(p[1], CultureInfo.InvariantCulture);
            int ret = fnIoctl(chanId, CLEAR_RX_BUFFER, IntPtr.Zero, IntPtr.Zero);
            return "OK|" + ret;
        }
        if (cmd == "CLEAR_TX")
        {
            uint chanId = uint.Parse(p[1], CultureInfo.InvariantCulture);
            int ret = fnIoctl(chanId, CLEAR_TX_BUFFER, IntPtr.Zero, IntPtr.Zero);
            return "OK|" + ret;
        }
        if (cmd == "SET_CONFIG")
        {
            uint chanId = uint.Parse(p[1], CultureInfo.InvariantCulture);
            uint param = uint.Parse(p[2], CultureInfo.InvariantCulture);
            uint val = uint.Parse(p[3], CultureInfo.InvariantCulture);
            IntPtr pCfg = Marshal.AllocHGlobal(8);
            IntPtr pList = Marshal.AllocHGlobal(8);
            try
            {
                Marshal.WriteInt32(pCfg, 0, unchecked((int)param));
                Marshal.WriteInt32(pCfg, 4, unchecked((int)val));
                Marshal.WriteInt32(pList, 0, 1);
                Marshal.WriteIntPtr(pList, 4, pCfg);
                int ret = fnIoctl(chanId, SET_CONFIG, pList, IntPtr.Zero);
                if (ret == 0) return "OK|0";
                return "ERR|" + ret + "|" + GetLastErrText();
            }
            finally
            {
                Marshal.FreeHGlobal(pList);
                Marshal.FreeHGlobal(pCfg);
            }
        }
        if (cmd == "FAST_INIT")
        {
            uint chanId = uint.Parse(p[1], CultureInfo.InvariantCulture);
            uint proto = uint.Parse(p[2], CultureInfo.InvariantCulture);
            uint txFlags = uint.Parse(p[3], CultureInfo.InvariantCulture);
            byte[] txData = HexToBytes(p.Length > 4 ? p[4] : "");
            FillMsg(bufMsg1, proto, txFlags, txData);
            ZeroMsg(bufMsg2);
            Marshal.WriteInt32(bufMsg2, 0, unchecked((int)proto));
            int ret = fnIoctl(chanId, FAST_INIT, bufMsg1, bufMsg2);
            if (ret == 0)
            {
                int rxLen = Marshal.ReadInt32(bufMsg2, 16);
                if (rxLen < 0) rxLen = 0;
                if (rxLen > MSG_DATA_MAX) rxLen = MSG_DATA_MAX;
                byte[] rxData = new byte[rxLen];
                if (rxLen > 0) Marshal.Copy(IntPtr.Add(bufMsg2, MSG_HEADER_SIZE), rxData, 0, rxLen);
                return "OK|" + BytesToHex(rxData, rxLen);
            }
            return "ERR|" + ret + "|" + GetLastErrText();
        }
        if (cmd == "FIVE_BAUD_INIT")
        {
            // SAE J2534-1 : pInput = SBYTE_ARRAY (1 octet adresse), pOutput = SBYTE_ARRAY (2 octets KW1, KW2)
            uint chanId = uint.Parse(p[1], CultureInfo.InvariantCulture);
            uint targetAddr = uint.Parse(p[2], CultureInfo.InvariantCulture);

            IntPtr pInByte = Marshal.AllocHGlobal(4);
            IntPtr pOutBytes = Marshal.AllocHGlobal(8);
            IntPtr pInArr = Marshal.AllocHGlobal(8);
            IntPtr pOutArr = Marshal.AllocHGlobal(8);
            try
            {
                Marshal.WriteByte(pInByte, 0, (byte)(targetAddr & 0xFF));
                Marshal.WriteByte(pOutBytes, 0, 0);
                Marshal.WriteByte(pOutBytes, 1, 0);

                Marshal.WriteInt32(pInArr, 0, 1);
                Marshal.WriteIntPtr(pInArr, 4, pInByte);

                Marshal.WriteInt32(pOutArr, 0, 2);
                Marshal.WriteIntPtr(pOutArr, 4, pOutBytes);

                int ret = fnIoctl(chanId, FIVE_BAUD_INIT, pInArr, pOutArr);
                if (ret == 0)
                {
                    int outCount = Marshal.ReadInt32(pOutArr, 0);
                    if (outCount < 0) outCount = 0;
                    if (outCount > 4) outCount = 4;
                    byte[] kw = new byte[outCount];
                    for (int i = 0; i < outCount; i++) kw[i] = Marshal.ReadByte(pOutBytes, i);
                    return "OK|" + BytesToHex(kw, outCount);
                }
                return "ERR|" + ret + "|" + GetLastErrText();
            }
            finally
            {
                Marshal.FreeHGlobal(pOutArr);
                Marshal.FreeHGlobal(pInArr);
                Marshal.FreeHGlobal(pOutBytes);
                Marshal.FreeHGlobal(pInByte);
            }
        }
        if (cmd == "START_FILTER")
        {
            uint chanId = uint.Parse(p[1], CultureInfo.InvariantCulture);
            uint proto = uint.Parse(p[2], CultureInfo.InvariantCulture);
            uint fType = uint.Parse(p[3], CultureInfo.InvariantCulture);
            byte[] mask = HexToBytes(p.Length > 4 ? p[4] : "");
            byte[] pat = HexToBytes(p.Length > 5 ? p[5] : "");
            byte[] fc = HexToBytes(p.Length > 6 ? p[6] : "");

            FillMsg(bufMsg1, proto, 0, mask);
            FillMsg(bufMsg2, proto, 0, pat);
            IntPtr pFc = IntPtr.Zero;
            if (fc.Length > 0)
            {
                FillMsg(bufMsg3, proto, 0, fc);
                pFc = bufMsg3;
            }
            uint filterId = 0;
            int ret = fnStartFilter(chanId, fType, bufMsg1, bufMsg2, pFc, out filterId);
            if (ret == 0) return "OK|" + filterId;
            return "ERR|" + ret + "|" + GetLastErrText();
        }
        if (cmd == "STOP_FILTER")
        {
            uint chanId = uint.Parse(p[1], CultureInfo.InvariantCulture);
            uint filterId = uint.Parse(p[2], CultureInfo.InvariantCulture);
            int ret = fnStopFilter(chanId, filterId);
            if (ret == 0) return "OK|0";
            return "ERR|" + ret + "|" + GetLastErrText();
        }
        if (cmd == "WRITE")
        {
            uint chanId = uint.Parse(p[1], CultureInfo.InvariantCulture);
            uint proto = uint.Parse(p[2], CultureInfo.InvariantCulture);
            uint txFlags = uint.Parse(p[3], CultureInfo.InvariantCulture);
            uint timeout = uint.Parse(p[4], CultureInfo.InvariantCulture);
            byte[] data = HexToBytes(p.Length > 5 ? p[5] : "");

            FillMsg(bufMsg1, proto, txFlags, data);
            uint num = 1;
            int ret = fnWriteMsgs(chanId, bufMsg1, ref num, timeout);
            if (ret == 0) return "OK|" + num;
            return "ERR|" + ret + "|" + GetLastErrText();
        }
        if (cmd == "READ")
        {
            uint chanId = uint.Parse(p[1], CultureInfo.InvariantCulture);
            uint timeout = uint.Parse(p[2], CultureInfo.InvariantCulture);
            ZeroMsg(bufMsg1);
            uint num = 1;
            int ret = fnReadMsgs(chanId, bufMsg1, ref num, timeout);
            if (ret == 0 && num > 0)
            {
                uint rxStatus = unchecked((uint)Marshal.ReadInt32(bufMsg1, 4));
                uint ts = unchecked((uint)Marshal.ReadInt32(bufMsg1, 12));
                int dSize = Marshal.ReadInt32(bufMsg1, 16);
                uint extraIdx = unchecked((uint)Marshal.ReadInt32(bufMsg1, 20));
                if (dSize < 0) dSize = 0;
                if (dSize > MSG_DATA_MAX) dSize = MSG_DATA_MAX;
                byte[] rxBytes = new byte[dSize];
                if (dSize > 0) Marshal.Copy(IntPtr.Add(bufMsg1, MSG_HEADER_SIZE), rxBytes, 0, dSize);
                return "OK|" + rxStatus + "|" + ts + "|" + extraIdx + "|" + BytesToHex(rxBytes, dSize);
            }
            return "EMPTY|" + ret + "|" + GetLastErrText();
        }
        if (cmd == "LAST_ERROR") return "OK|" + GetLastErrText();
        return "ERR|997|Commande inconnue: " + cmd;
    }

    static int Main(string[] args)
    {
        Console.InputEncoding = new UTF8Encoding(false);
        Console.OutputEncoding = new UTF8Encoding(false);

        bufMsg1 = Marshal.AllocHGlobal(MSG_TOTAL_SIZE);
        bufMsg2 = Marshal.AllocHGlobal(MSG_TOTAL_SIZE);
        bufMsg3 = Marshal.AllocHGlobal(MSG_TOTAL_SIZE);

        try
        {
            string line;
            while ((line = Console.ReadLine()) != null)
            {
                line = line.Trim();
                if (line.Length == 0) continue;
                if (line.Equals("QUIT", StringComparison.OrdinalIgnoreCase))
                {
                    Console.WriteLine("OK|BYE");
                    Console.Out.Flush();
                    break;
                }
                string resp;
                try
                {
                    resp = ProcessCommand(line);
                }
                catch (Exception ex)
                {
                    resp = "ERR|999|Exception Bridge32: " + ex.Message.Replace("|", "/").Replace("\r", " ").Replace("\n", " ");
                }
                Console.WriteLine(resp);
                Console.Out.Flush();
            }
        }
        finally
        {
            if (hasOpenDevice && fnClose != null)
            {
                try { fnClose(activeDeviceId); } catch { }
            }
            if (hDll != IntPtr.Zero)
            {
                try { FreeLibrary(hDll); } catch { }
            }
            Marshal.FreeHGlobal(bufMsg1);
            Marshal.FreeHGlobal(bufMsg2);
            Marshal.FreeHGlobal(bufMsg3);
        }
        return 0;
    }
}
