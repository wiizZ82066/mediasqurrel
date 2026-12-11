// Source-run host: load the selected local CPython, with no packaged runtime.
using System;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;

[assembly: AssemblyTitle("Media Squirrel")]
[assembly: AssemblyDescription("Media Squirrel local media service")]
[assembly: AssemblyProduct("Media Squirrel")]
[assembly: AssemblyCompany("Media Squirrel")]
[assembly: AssemblyVersion("1.0.0.0")]

internal static class MediaSquirrelHost
{
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr LoadLibraryExW(string name, IntPtr file, uint flags);
    [DllImport("kernel32.dll", CharSet = CharSet.Ansi)]
    private static extern IntPtr GetProcAddress(IntPtr module, string name);
    [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
    private delegate int PythonMain(int argc, IntPtr argv);

    [STAThread]
    private static int Main(string[] args)
    {
        string python, dll;
        using (var config = new StreamReader(Assembly.GetExecutingAssembly().GetManifestResourceStream("PythonRuntime")))
        {
            python = config.ReadLine();
            dll = config.ReadLine();
        }
        if (!Path.IsPathRooted(python) || !File.Exists(python) ||
            !Path.IsPathRooted(dll) || !File.Exists(dll))
            return 2;
        IntPtr argv = IntPtr.Zero;
        IntPtr[] values = new IntPtr[args.Length + 1];
        try
        {
            // Search the explicit DLL directory and Windows defaults, not CWD.
            IntPtr library = LoadLibraryExW(dll, IntPtr.Zero, 0x00000100 | 0x00001000);
            if (library == IntPtr.Zero) return 126;
            IntPtr entry = GetProcAddress(library, "Py_Main");
            if (entry == IntPtr.Zero) return 127;
            values[0] = Marshal.StringToHGlobalUni(python);
            for (int index = 0; index < args.Length; index++)
                values[index + 1] = Marshal.StringToHGlobalUni(args[index]);
            argv = Marshal.AllocHGlobal((values.Length + 1) * IntPtr.Size);
            for (int index = 0; index < values.Length; index++)
                Marshal.WriteIntPtr(argv, index * IntPtr.Size, values[index]);
            Marshal.WriteIntPtr(argv, values.Length * IntPtr.Size, IntPtr.Zero);
            // Bind the marker to this process; Python children must not inherit
            // a false claim that they themselves are the branded host.
            Environment.SetEnvironmentVariable("MS_BRANDED_HOST",
                System.Diagnostics.Process.GetCurrentProcess().Id.ToString());
            PythonMain main = (PythonMain)Marshal.GetDelegateForFunctionPointer(entry, typeof(PythonMain));
            return main(values.Length, argv);
        }
        finally
        {
            foreach (IntPtr value in values) if (value != IntPtr.Zero) Marshal.FreeHGlobal(value);
            if (argv != IntPtr.Zero) Marshal.FreeHGlobal(argv);
        }
    }
}
