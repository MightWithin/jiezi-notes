// Windows x64 single-file distribution. The background process outlives this launcher.
#define UNICODE
#define _UNICODE
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <strsafe.h>
#include <string.h>
#include "payload.h"

static const WCHAR title[] = L"芥子听课";
static const WCHAR setup[] = L"components-setup.ps1";

static BOOL directory(const WCHAR *path) {
    if (!CreateDirectoryW(path, NULL) && GetLastError() != ERROR_ALREADY_EXISTS) return FALSE;
    DWORD attr = GetFileAttributesW(path);
    return attr != INVALID_FILE_ATTRIBUTES &&
           (attr & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT)) == FILE_ATTRIBUTE_DIRECTORY;
}

static BOOL matches(const WCHAR *path, const BYTE *data, DWORD size) {
    HANDLE f = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING,
                           FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_SEQUENTIAL_SCAN, NULL);
    if (f == INVALID_HANDLE_VALUE) return FALSE;
    LARGE_INTEGER length;
    BOOL ok = GetFileSizeEx(f, &length) && length.QuadPart == size;
    BYTE buf[16384];
    while (ok && size) {
        DWORD n = size > sizeof(buf) ? (DWORD)sizeof(buf) : size, got;
        ok = ReadFile(f, buf, n, &got, NULL) && got == n && memcmp(buf, data, n) == 0;
        data += n;
        size -= n;
    }
    CloseHandle(f);
    return ok;
}

// The manifest is generated only from build_portable.py's fixed allowlist.
static BOOL prepare(HINSTANCE module, const WCHAR *root) {
    WCHAR path[MAX_PATH], temp[MAX_PATH];
    if (!directory(root)) return FALSE;
    for (size_t i = 0; i < ARRAYSIZE(files); ++i) {
        if (FAILED(StringCchPrintfW(path, MAX_PATH, L"%ls\\%ls", root, files[i].name))) return FALSE;
        for (WCHAR *p = path + lstrlenW(root) + 1; *p; ++p) {
            if (*p != L'\\') continue;
            *p = 0;
            if (!directory(path)) return FALSE;
            *p = L'\\';
        }
        HRSRC info = FindResourceW(module, MAKEINTRESOURCEW(files[i].id), RT_RCDATA);
        if (!info || SizeofResource(module, info) != files[i].length) return FALSE;
        HGLOBAL resource = LoadResource(module, info);
        const BYTE *data = resource ? (const BYTE *)LockResource(resource) : NULL;
        if (!data) return FALSE;
        DWORD size = files[i].length, written = 0;
        if (matches(path, data, size)) continue;
        if (!GetTempFileNameW(root, L"jzt", 0, temp)) return FALSE;
        HANDLE f = CreateFileW(temp, GENERIC_WRITE, 0, NULL, TRUNCATE_EXISTING,
                               FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, NULL);
        BOOL ok = FALSE;
        if (f != INVALID_HANDLE_VALUE) {
            ok = WriteFile(f, data, size, &written, NULL) && written == size;
            if (!CloseHandle(f)) ok = FALSE;
        }
        if (!ok || !MoveFileExW(temp, path, MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH)) {
            DeleteFileW(temp);
            return FALSE;
        }
    }
    return TRUE;
}

static int start(const WCHAR *root) {
    WCHAR system[MAX_PATH], exe[MAX_PATH], cmd[1024];
    UINT len = GetSystemDirectoryW(system, MAX_PATH);
    if (!len || len >= MAX_PATH ||
        FAILED(StringCchPrintfW(exe, MAX_PATH, L"%ls\\WindowsPowerShell\\v1.0\\powershell.exe", system)) ||
        FAILED(StringCchPrintfW(cmd, ARRAYSIZE(cmd),
            L"\"%ls\" -NoProfile -STA -ExecutionPolicy Bypass -File \"%ls\\%ls\" -Launch", exe, root, setup)))
        return -1;
    STARTUPINFOW startup = {0};
    startup.cb = sizeof(startup);
    PROCESS_INFORMATION proc = {0};
    if (!CreateProcessW(exe, cmd, NULL, NULL, FALSE, CREATE_NO_WINDOW, NULL, root, &startup, &proc))
        return -1;
    CloseHandle(proc.hThread);
    DWORD code = 1;
    if (WaitForSingleObject(proc.hProcess, INFINITE) == WAIT_OBJECT_0)
        GetExitCodeProcess(proc.hProcess, &code);
    CloseHandle(proc.hProcess);
    return (int)code;
}

int WINAPI WinMain(HINSTANCE module, HINSTANCE previous, LPSTR args, int show) {
    (void)previous; (void)args; (void)show;
    WCHAR local[MAX_PATH], base[MAX_PATH], root[MAX_PATH];
    DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", local, MAX_PATH);
    if (!n || n >= MAX_PATH || FAILED(StringCchPrintfW(base, MAX_PATH, L"%ls\\JieziTingke", local)) ||
        FAILED(StringCchPrintfW(root, MAX_PATH, L"%ls\\%ls", base, build_dir)) || !directory(base)) {
        MessageBoxW(NULL, L"无法创建本机应用目录，请检查当前用户的 LocalAppData 路径和写入权限。", title, MB_ICONERROR);
        return 1;
    }
    // Also serialize first-time Python setup and the second launch's instance probe.
    HANDLE lock = CreateMutexW(NULL, FALSE, L"Local\\JieziTingke-Setup-x64");
    DWORD wait = lock ? WaitForSingleObject(lock, 60000) : WAIT_FAILED;
    if (wait != WAIT_OBJECT_0 && wait != WAIT_ABANDONED) {
        if (lock) CloseHandle(lock);
        MessageBoxW(NULL, L"其他窗口可能正在准备运行环境，请稍后重试。", title, MB_ICONWARNING);
        return 1;
    }
    int result = prepare(module, root) ? start(root) : -2;
    ReleaseMutex(lock);
    CloseHandle(lock);
    if (result < 0) {
        MessageBoxW(NULL, result == -2 ?
            L"无法准备程序文件，请检查磁盘空间、路径长度和文件权限，或重新获取完整安装包。" :
            L"无法启动 Windows PowerShell，请检查系统组件与运行权限。", title, MB_ICONERROR);
        return 1;
    }
    return result;
}
