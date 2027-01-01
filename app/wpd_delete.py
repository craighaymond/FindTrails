"""Windows Portable Devices (WPD) delete for MTP devices.

Shell.Application InvokeVerb('delete') makes Explorer ask for
confirmation for every file (100 courses = 100 popups). The WPD COM
API (IPortableDeviceContent::Delete) is programmatic: no Explorer UI,
no per-file confirmation. This module builds a small C# interop
assembly via PowerShell Add-Type (cached by content hash so a batch
does not recompile per file) that walks DEVICE -> storage -> GARMIN
-> folder -> file by WPD_OBJECT_ORIGINAL_FILE_NAME / WPD_OBJECT_NAME,
fails closed on zero or multiple matches, deletes by object ID, and
verifies the file is gone by re-enumeration.

There is deliberately no silent Shell fallback: if WPD delete fails,
the error is reported and the file stays on the device.
"""
from __future__ import annotations

import hashlib

_CSHARP = r"""
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;

namespace FindTrailsWpd {
  [StructLayout(LayoutKind.Sequential)]
  public struct PROPERTYKEY { public Guid fmtid; public uint pid;
    public PROPERTYKEY(string g, uint p) { fmtid = new Guid(g); pid = p; } }

  [StructLayout(LayoutKind.Explicit, Size = 24)]
  public struct PROPVARIANT {
    [FieldOffset(0)] public ushort vt;
    [FieldOffset(8)] public IntPtr pwszVal;
    [FieldOffset(8)] public int scode;
  }

  [ComImport, Guid("a1567595-4c2f-4574-a6fa-ecef917b9a40"),
   InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IPortableDeviceManager {
    [PreserveSig] int GetDevices(IntPtr pPnPDeviceIDs, ref uint pcPnPDeviceIDs);
    [PreserveSig] int RefreshDeviceList();
    [PreserveSig] int GetDeviceFriendlyName(
      [MarshalAs(UnmanagedType.LPWStr)] string pszPnPDeviceID,
      IntPtr pFriendlyName, ref uint pcchFriendlyName);
    [PreserveSig] int GetDeviceDescription(
      [MarshalAs(UnmanagedType.LPWStr)] string pszPnPDeviceID,
      IntPtr pDescription, ref uint pcchDescription);
    [PreserveSig] int GetDeviceManufacturer(
      [MarshalAs(UnmanagedType.LPWStr)] string pszPnPDeviceID,
      IntPtr pManufacturer, ref uint pcchManufacturer);
  }

  [ComImport, Guid("625e2df8-6392-4cf0-9ad1-3cfa5f17775c"),
   InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IPortableDevice {
    [PreserveSig] int Open(
      [MarshalAs(UnmanagedType.LPWStr)] string pszPnPDeviceID,
      IPortableDeviceValues pClientInfo);
    [PreserveSig] int SendCommand(uint dwFlags,
      IPortableDeviceValues pParameters, out IPortableDeviceValues ppResults);
    [PreserveSig] int Content(out IPortableDeviceContent ppContent);
    [PreserveSig] int Capabilities(out IntPtr ppCapabilities);
    [PreserveSig] int Cancel();
    [PreserveSig] int Close();
  }

  [ComImport, Guid("6a96ed84-7c73-4480-9938-bf5af477d426"),
   InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IPortableDeviceContent {
    [PreserveSig] int EnumObjects(uint dwFlags,
      [MarshalAs(UnmanagedType.LPWStr)] string pszParentObjectID,
      IPortableDeviceValues pFilter,
      out IEnumPortableDeviceObjectIDs ppEnum);
    [PreserveSig] int Properties(out IPortableDeviceProperties ppProperties);
    [PreserveSig] int Transfer(out IntPtr ppResources);
    [PreserveSig] int CreateObjectWithPropertiesOnly(
      IPortableDeviceValues pValues, out IntPtr ppszObjectID);
    [PreserveSig] int CreateObjectWithPropertiesAndData(
      IPortableDeviceValues pValues, out IntPtr ppData,
      out uint pdwOptimalWriteBufferSize, out IntPtr ppszCookie);
    [PreserveSig] int Delete(uint dwOptions,
      IPortableDevicePropVariantCollection pObjectIDs,
      out IPortableDevicePropVariantCollection ppResults);
  }

  [ComImport, Guid("10ece955-cf41-4728-bfa0-41eedf1bbf19"),
   InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IEnumPortableDeviceObjectIDs {
    [PreserveSig] int Next(uint cObjects, IntPtr pObjIDs, out uint pcFetched);
    [PreserveSig] int Skip(uint cObjects);
    [PreserveSig] int Reset();
    [PreserveSig] int Clone(out IEnumPortableDeviceObjectIDs ppEnum);
    [PreserveSig] int Cancel();
  }

  [ComImport, Guid("7f6d695c-03df-4439-a809-59266beee3a6"),
   InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IPortableDeviceProperties {
    [PreserveSig] int GetSupportedProperties(
      [MarshalAs(UnmanagedType.LPWStr)] string pszObjectID,
      out IPortableDeviceKeyCollection ppKeys);
    [PreserveSig] int GetPropertyAttributes(
      [MarshalAs(UnmanagedType.LPWStr)] string pszObjectID,
      ref PROPERTYKEY key, out IPortableDeviceValues ppAttributes);
    [PreserveSig] int GetValues(
      [MarshalAs(UnmanagedType.LPWStr)] string pszObjectID,
      IPortableDeviceKeyCollection pKeys, out IPortableDeviceValues ppValues);
  }

  [ComImport, Guid("6848f6f2-3155-4f86-b6f5-263eeeab3143"),
   InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IPortableDeviceValues {
    [PreserveSig] int GetCount(out uint pcelt);
    [PreserveSig] int GetAt(uint index, out PROPERTYKEY pKey,
      out PROPVARIANT pValue);
    [PreserveSig] int SetValue(ref PROPERTYKEY key, ref PROPVARIANT pValue);
    [PreserveSig] int GetValue(ref PROPERTYKEY key, out PROPVARIANT pValue);
    [PreserveSig] int SetStringValue(ref PROPERTYKEY key,
      [MarshalAs(UnmanagedType.LPWStr)] string Value);
    [PreserveSig] int GetStringValue(ref PROPERTYKEY key,
      [MarshalAs(UnmanagedType.LPWStr)] out string pValue);
    [PreserveSig] int SetUnsignedIntegerValue(ref PROPERTYKEY key, uint Value);
    [PreserveSig] int GetUnsignedIntegerValue(ref PROPERTYKEY key,
      out uint pValue);
  }

  [ComImport, Guid("dada2357-e0ad-492e-98db-dd61c53ba353"),
   InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IPortableDeviceKeyCollection {
    [PreserveSig] int GetCount(out uint pcelt);
    [PreserveSig] int GetAt(uint dwIndex, out PROPERTYKEY pKey);
    [PreserveSig] int Add(ref PROPERTYKEY key);
    [PreserveSig] int Clear();
    [PreserveSig] int RemoveAt(uint dwIndex);
  }

  [ComImport, Guid("89b2e422-4f1b-4316-bcef-a44afea83eb3"),
   InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  public interface IPortableDevicePropVariantCollection {
    [PreserveSig] int GetCount(out uint pcElems);
    [PreserveSig] int GetAt(uint dwIndex, out PROPVARIANT pValue);
    [PreserveSig] int Add(ref PROPVARIANT pValue);
    [PreserveSig] int GetType(out ushort pvt);
    [PreserveSig] int ChangeType(ushort vt);
    [PreserveSig] int Clear();
    [PreserveSig] int RemoveAt(uint dwIndex);
  }

  public static class WpdDelete {
    static readonly PROPERTYKEY NAME = new PROPERTYKEY(
      "ef6b490d-5cd8-437a-affc-da8b60ee4a3c", 4);
    static readonly PROPERTYKEY ORIGINAL = new PROPERTYKEY(
      "ef6b490d-5cd8-437a-affc-da8b60ee4a3c", 12);
    static readonly PROPERTYKEY OBJECT_ID = new PROPERTYKEY(
      "ef6b490d-5cd8-437a-affc-da8b60ee4a3c", 2);
    static readonly PROPERTYKEY CLIENT_NAME = new PROPERTYKEY(
      "204d9f0c-2292-4080-9f42-40664e70f859", 2);
    static readonly PROPERTYKEY CLIENT_MAJOR = new PROPERTYKEY(
      "204d9f0c-2292-4080-9f42-40664e70f859", 3);
    static readonly PROPERTYKEY CLIENT_MINOR = new PROPERTYKEY(
      "204d9f0c-2292-4080-9f42-40664e70f859", 4);
    static readonly PROPERTYKEY CLIENT_REVISION = new PROPERTYKEY(
      "204d9f0c-2292-4080-9f42-40664e70f859", 5);

    static object Create(string clsid) {
      return Activator.CreateInstance(Type.GetTypeFromCLSID(new Guid(clsid)));
    }
    static void Release(object com) {
      // Close handles explicitly: a lingering COM reference keeps
      // the MTP session open on the watch and can hang it.
      if (com != null && Marshal.IsComObject(com)) {
        try { Marshal.FinalReleaseComObject(com); } catch { }
      }
    }
    static void Check(int hr, string what) {
      if (hr < 0) throw new Exception(
        what + " failed (HRESULT 0x" + hr.ToString("X8") + ")");
    }
    static string FriendlyName(IPortableDeviceManager mgr, string pnp) {
      uint cch = 0;
      mgr.GetDeviceFriendlyName(pnp, IntPtr.Zero, ref cch);
      if (cch == 0) return "";
      IntPtr buf = Marshal.AllocHGlobal((int)cch * 2);
      try {
        Check(mgr.GetDeviceFriendlyName(pnp, buf, ref cch),
          "GetDeviceFriendlyName");
        return Marshal.PtrToStringUni(buf) ?? "";
      } finally { Marshal.FreeHGlobal(buf); }
    }
    static List<string> Children(IPortableDeviceContent content,
                                 string parentId) {
      IEnumPortableDeviceObjectIDs en;
      Check(content.EnumObjects(0, parentId, null, out en), "EnumObjects");
      var ids = new List<string>();
      try {
      while (true) {
        IntPtr arr = Marshal.AllocHGlobal(10 * IntPtr.Size);
        try {
          uint fetched;
          int hr = en.Next(10, arr, out fetched);
          for (int i = 0; i < fetched; i++) {
            IntPtr p = Marshal.ReadIntPtr(arr, i * IntPtr.Size);
            if (p != IntPtr.Zero) {
              ids.Add(Marshal.PtrToStringUni(p));
              Marshal.FreeCoTaskMem(p);
            }
          }
          if (fetched == 0 || hr != 0) break;
        } finally { Marshal.FreeHGlobal(arr); }
      }
      return ids;
      } finally { Release(en); }
    }
    static string ObjectName(IPortableDeviceProperties props, string id) {
      var keys = (IPortableDeviceKeyCollection)
        Create("de2d022d-2480-43be-97f0-d1fa2cf98f4f");
      var k1 = ORIGINAL; var k2 = NAME;
      keys.Add(ref k1); keys.Add(ref k2);
      IPortableDeviceValues values = null;
      try {
        if (props.GetValues(id, keys, out values) < 0 || values == null)
          return "";
        string v;
        var ko = ORIGINAL;
        if (values.GetStringValue(ref ko, out v) == 0 &&
            !string.IsNullOrEmpty(v)) return v;
        var kn = NAME;
        if (values.GetStringValue(ref kn, out v) == 0 && v != null) return v;
        return "";
      } finally { Release(values); Release(keys); }
    }
    static List<string> Find(IPortableDeviceContent content,
        IPortableDeviceProperties props, string parentId,
        string[] segments, int index) {
      var found = new List<string>();
      foreach (string id in Children(content, parentId)) {
        string name = ObjectName(props, id);
        if (!string.Equals(name, segments[index],
                           StringComparison.OrdinalIgnoreCase)) continue;
        if (index == segments.Length - 1) found.Add(id);
        else found.AddRange(Find(content, props, id, segments, index + 1));
      }
      return found;
    }
    public static string Delete(string devName, string storage,
        string garmin, string folder, string filename) {
      var mgr = (IPortableDeviceManager)
        Create("0af10cec-2ecd-4b92-9581-34f6ae0637f3");
      uint count = 0;
      Check(mgr.GetDevices(IntPtr.Zero, ref count), "GetDevices");
      if (count == 0) throw new Exception("No portable devices found.");
      IntPtr arr = Marshal.AllocHGlobal((int)count * IntPtr.Size);
      string pnp = null;
      try {
        Check(mgr.GetDevices(arr, ref count), "GetDevices");
        for (int i = 0; i < count; i++) {
          IntPtr p = Marshal.ReadIntPtr(arr, i * IntPtr.Size);
          if (p == IntPtr.Zero) continue;
          string id = Marshal.PtrToStringUni(p);
          Marshal.FreeCoTaskMem(p);
          if (string.Equals(FriendlyName(mgr, id), devName,
                            StringComparison.OrdinalIgnoreCase)) pnp = id;
        }
      } finally { Marshal.FreeHGlobal(arr); }
      if (pnp == null) { Release(mgr); throw new Exception(
        "Garmin MTP device '" + devName + "' not found via WPD."); }
      var device = (IPortableDevice)
        Create("f7c0039a-4762-488a-b4b3-760ef9a1ba9b");
      var client = (IPortableDeviceValues)
        Create("0c15d503-d017-47ce-9016-7b3f978721cc");
      var ck = CLIENT_NAME; client.SetStringValue(ref ck, "FindTrails");
      ck = CLIENT_MAJOR; client.SetUnsignedIntegerValue(ref ck, 1);
      ck = CLIENT_MINOR; client.SetUnsignedIntegerValue(ref ck, 0);
      ck = CLIENT_REVISION; client.SetUnsignedIntegerValue(ref ck, 0);
      IPortableDeviceContent content = null;
      IPortableDeviceProperties props = null;
      IPortableDeviceValues values = null;
      IPortableDevicePropVariantCollection ids = null;
      IPortableDevicePropVariantCollection results = null;
      try {
      Check(device.Open(pnp, client), "Open device");
        Check(device.Content(out content), "Content");
        Check(content.Properties(out props), "Properties");
        string[] withStorage = { storage, garmin, folder, filename };
        string[] noStorage = { garmin, folder, filename };
        var matches = Find(content, props, "DEVICE", withStorage, 0);
        if (matches.Count == 0)
          matches = Find(content, props, "DEVICE", noStorage, 0);
        if (matches.Count == 0) throw new Exception(
          "File '" + filename + "' not found on device.");
        if (matches.Count > 1) throw new Exception(
          "Multiple device objects match '" + filename +
          "'; refusing to guess.");
        string objectId = matches[0];
        values = (IPortableDeviceValues)
          Create("0c15d503-d017-47ce-9016-7b3f978721cc");
        var ok = OBJECT_ID;
        Check(values.SetStringValue(ref ok, objectId), "SetStringValue");
        PROPVARIANT pv;
        Check(values.GetValue(ref ok, out pv), "GetValue");
        ids = (IPortableDevicePropVariantCollection)
          Create("08a99e2f-6d6d-4b80-af5a-baf2bcbe4cb9");
        Check(ids.Add(ref pv), "Add object id");
        int hr = content.Delete(0, ids, out results);
        if (hr == 1 && results != null) {  // S_FALSE: partial
          PROPVARIANT r;
          if (results.GetAt(0, out r) == 0 && r.scode < 0)
            throw new Exception("WPD delete failed for '" + filename +
              "' (HRESULT 0x" + r.scode.ToString("X8") + ")");
        }
        Check(hr, "WPD Delete");
        var still = Find(content, props, "DEVICE", withStorage, 0);
        if (still.Count == 0)
          still = Find(content, props, "DEVICE", noStorage, 0);
        if (still.Count > 0) throw new Exception(
          "Device still lists '" + filename + "' after WPD delete.");
        return "deleted";
      } finally {
        try { device.Close(); } catch { }
        Release(results); Release(ids); Release(values);
        Release(props); Release(content); Release(client);
        Release(device); Release(mgr);
      }
    }
  }
}
"""


def wpd_delete_script() -> str:
    """PowerShell: compile (cached) + run the WPD delete.

    Names arrive via env vars (FT_MTP_*), never interpolated.
    """
    digest = hashlib.sha256(_CSHARP.encode()).hexdigest()[:16]
    return (
        "$ErrorActionPreference = 'Stop'\n"
        f"$dll = Join-Path $env:TEMP 'findtrails-wpd-{digest}.dll'\n"
        "if (-not (Test-Path -LiteralPath $dll)) {\n"
        "  $src = @'\n" + _CSHARP + "\n'@\n"
        "  Add-Type -TypeDefinition $src -OutputAssembly $dll "
        "-OutputType Library\n"
        "}\n"
        "Add-Type -Path $dll\n"
        "[FindTrailsWpd.WpdDelete]::Delete($env:FT_MTP_DEV, "
        "$env:FT_MTP_STORAGE, $env:FT_MTP_GARMIN, $env:FT_MTP_SUB, "
        "$env:FT_MTP_FILE)\n"
    )
