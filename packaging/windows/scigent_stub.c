/*
 * Scigent.exe -- the Windows entry point of the desktop bundle (GUI subsystem: no console window).
 *
 * Runs   <dir>\python\pythonw.exe -s -E "<dir>\launcher\launch.py" <the arguments given to us>
 * where <dir> is the folder holding this exe, waits for it and returns its exit code, so
 * `Scigent.exe --stop` / `--setup` work from shortcuts, and from scripts that wait for it
 * (`Start-Process -Wait -PassThru`). It prints NOTHING to a terminal (GUI subsystem; cmd and
 * PowerShell do not even wait for it): the command-line entry for `--status` / `--stop` / `--version`
 * is Scigent.cmd, which runs the console python. Failures before any window are reported by the
 * launcher itself (a message box naming the logs folder; scigent_launcher.cli._notify_failure).
 * Paths are long-path safe (32k buffers, never silently truncated).
 *
 * Why a stub instead of pointing shortcuts at pythonw.exe:
 *   - the portable zip needs a double-clickable, relocatable, console-free entry (a .lnk stores an
 *     absolute path; Scigent.cmd opens a console);
 *   - Explorer, the taskbar's "pin" and the installer show Scigent's own icon (scigent.rc) and
 *     version, not Python's;
 *   - the AppUserModelID is set before anything else, and Python (scigent_launcher.qt_shell /
 *     scigent.platforms.qt.app) sets the same id, so the window, the pinned shortcut and toast
 *     notifications group as "Scigent" (packaging/launcher/tests pins all three ids).
 * Deliberately NOT embedding python312.dll: a child process keeps the stub independent of the
 * CPython ABI and of python-build-standalone's layout. Built in CI with MSVC (cl.exe, already set
 * up for pgvector); clang/MinGW also work (see build_windows.ps1).
 */
#define WIN32_LEAN_AND_MEAN
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#include <windows.h>
#include <shellapi.h>
#include <shlobj.h>
#include <wchar.h>

#define APP_USER_MODEL_ID L"Scigent.Desktop"

typedef HRESULT(WINAPI *SetAppIdFn)(PCWSTR);

static void set_app_user_model_id(void) {
    HMODULE shell32 = LoadLibraryW(L"shell32.dll");
    if (!shell32) return;
    SetAppIdFn fn = (SetAppIdFn)GetProcAddress(shell32, "SetCurrentProcessExplicitAppUserModelID");
    if (fn) fn(APP_USER_MODEL_ID);
}

static void fail(const wchar_t *what, const wchar_t *path) {
    wchar_t msg[2048];
    swprintf(msg, 2048, L"Scigent could not start.\n\n%ls:\n%.1500ls\n\nReinstall Scigent or run Scigent.cmd for details.",
             what, path);
    MessageBoxW(NULL, msg, L"Scigent", MB_ICONERROR | MB_OK);
}

/* Append one argument to cmd using the CommandLineToArgvW quoting rules. */
static size_t append_arg(wchar_t *cmd, size_t pos, size_t cap, const wchar_t *arg) {
    size_t i, backslashes;
    int quote = (*arg == 0) || wcspbrk(arg, L" \t\n\v\"") != NULL;
    if (pos + 1 >= cap) return pos;
    if (pos) cmd[pos++] = L' ';
    if (!quote) {
        for (i = 0; arg[i] && pos + 1 < cap; i++) cmd[pos++] = arg[i];
        cmd[pos] = 0;
        return pos;
    }
    if (pos + 1 < cap) cmd[pos++] = L'"';
    for (i = 0;; i++) {
        backslashes = 0;
        while (arg[i] == L'\\') { i++; backslashes++; }
        if (arg[i] == 0) {
            while (backslashes-- && pos + 2 < cap) { cmd[pos++] = L'\\'; cmd[pos++] = L'\\'; }
            break;
        }
        if (arg[i] == L'"') {
            while (backslashes-- && pos + 2 < cap) { cmd[pos++] = L'\\'; cmd[pos++] = L'\\'; }
            if (pos + 2 < cap) { cmd[pos++] = L'\\'; cmd[pos++] = L'"'; }
        } else {
            while (backslashes-- && pos + 1 < cap) cmd[pos++] = L'\\';
            if (pos + 1 < cap) cmd[pos++] = arg[i];
        }
    }
    if (pos + 1 < cap) cmd[pos++] = L'"';
    cmd[pos] = 0;
    return pos;
}

#define STUB_PATH 32768 /* the NT long-path limit: never truncate a deep install path */
static wchar_t dir[STUB_PATH], python[STUB_PATH], script[STUB_PATH];

int WINAPI wWinMain(HINSTANCE inst, HINSTANCE prev, PWSTR cmdline, int show) {
    wchar_t *cmd, **argv;
    int argc, i;
    size_t cap, pos = 0;
    DWORD code = 1;
    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    (void)inst; (void)prev; (void)cmdline; (void)show;

    set_app_user_model_id();
    DWORD n = GetModuleFileNameW(NULL, dir, STUB_PATH);
    if (!n || n >= STUB_PATH) { fail(L"The install path is too long", L"(over 32767 characters)"); return 1; }
    wchar_t *slash = wcsrchr(dir, L'\\');
    if (!slash) return 1;
    *slash = 0;
    if (swprintf(python, STUB_PATH, L"%ls\\python\\pythonw.exe", dir) < 0 ||
        swprintf(script, STUB_PATH, L"%ls\\launcher\\launch.py", dir) < 0) {
        fail(L"The install path is too long", dir);
        return 1;
    }
    if (GetFileAttributesW(python) == INVALID_FILE_ATTRIBUTES) { fail(L"Missing the bundled Python", python); return 1; }
    if (GetFileAttributesW(script) == INVALID_FILE_ATTRIBUTES) { fail(L"Missing the launcher", script); return 1; }

    argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    cap = 2 * (wcslen(python) + wcslen(script)) + 64;
    for (i = 1; argv && i < argc; i++) cap += 2 * wcslen(argv[i]) + 3;
    cmd = (wchar_t *)HeapAlloc(GetProcessHeap(), HEAP_ZERO_MEMORY, cap * sizeof(wchar_t));
    if (!cmd) return 1;
    pos = append_arg(cmd, pos, cap, python);
    pos = append_arg(cmd, pos, cap, L"-s");
    pos = append_arg(cmd, pos, cap, L"-E");
    pos = append_arg(cmd, pos, cap, script);
    for (i = 1; argv && i < argc; i++) pos = append_arg(cmd, pos, cap, argv[i]);
    if (argv) LocalFree(argv);

    ZeroMemory(&si, sizeof si);
    si.cb = sizeof si;
    ZeroMemory(&pi, sizeof pi);
    /* Forward our own STARTUPINFO show state (e.g. "Run: minimized" on the shortcut). */
    if (!CreateProcessW(python, cmd, NULL, NULL, FALSE, 0, NULL, dir, &si, &pi)) {
        fail(L"Could not run the bundled Python", python);
        return 1;
    }
    /* Let the app take the foreground (a second launch hands focus to the running window). */
    AllowSetForegroundWindow(pi.dwProcessId);
    WaitForSingleObject(pi.hProcess, INFINITE);
    GetExitCodeProcess(pi.hProcess, &code);
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    return (int)code;
}
