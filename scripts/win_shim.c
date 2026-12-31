/*
 * Native Win32 relocatable launcher shim for rtljet-toolchain.
 *
 * Resolves paths relative to its own executable location (<tc_root>\bin\<tool>.exe),
 * optionally prepends isolated runtime directories to PATH and sets VERILATOR_ROOT / MAKE,
 * then launches the real target binary via CreateProcessW with verbatim command-line
 * forwarding (no cmd.exe quoting corruption or 8191-char batch limits).
 */

#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif

#include <stdio.h>
#include <stdlib.h>
#include <wchar.h>
#include <windows.h>

#include "shim_cfg.h"

#ifndef SHIM_TARGET_REL
#error "SHIM_TARGET_REL must be defined in shim_cfg.h"
#endif

#define WSTR_INNER(x) L##x
#define WSTR(x) WSTR_INNER(x)

static const wchar_t *skip_argv0(const wchar_t *cmd) {
    while (*cmd == L' ' || *cmd == L'\t') {
        cmd++;
    }
    if (*cmd == L'"') {
        cmd++;
        while (*cmd && *cmd != L'"') {
            cmd++;
        }
        if (*cmd == L'"') {
            cmd++;
        }
    } else {
        while (*cmd && *cmd != L' ' && *cmd != L'\t') {
            cmd++;
        }
    }
    return cmd;
}

static void to_forward_slashes(wchar_t *s) {
    for (; *s; s++) {
        if (*s == L'\\') {
            *s = L'/';
        }
    }
}

static wchar_t *join_root_rel(const wchar_t *root, const wchar_t *rel, int forward_slashes) {
    size_t n = wcslen(root) + wcslen(rel) + 4;
    wchar_t *buf = (wchar_t *)malloc(n * sizeof(wchar_t));
    if (!buf) {
        return NULL;
    }
    wcscpy(buf, root);
    wcscat(buf, rel);
    if (forward_slashes) {
        to_forward_slashes(buf);
    }
    return buf;
}

static void prepend_path_dirs(const wchar_t *root, const wchar_t *rel_list) {
    if (!rel_list || !*rel_list) {
        return;
    }
    /* Count semicolon-separated entries to size prefix buffer generously */
    size_t entries = 1;
    for (const wchar_t *p = rel_list; *p; p++) {
        if (*p == L';') {
            entries++;
        }
    }
    size_t root_len = wcslen(root);
    size_t list_len = wcslen(rel_list);
    size_t prefix_cap = entries * (root_len + 2) + list_len + 16;
    wchar_t *prefix = (wchar_t *)malloc(prefix_cap * sizeof(wchar_t));
    if (!prefix) {
        return;
    }
    prefix[0] = L'\0';

    const wchar_t *cur = rel_list;
    while (*cur) {
        const wchar_t *semi = wcschr(cur, L';');
        size_t seg_len = semi ? (size_t)(semi - cur) : wcslen(cur);
        if (seg_len > 0) {
            if (prefix[0] != L'\0') {
                wcscat(prefix, L";");
            }
            wcscat(prefix, root);
            size_t cur_len = wcslen(prefix);
            wcsncat(prefix + cur_len, cur, seg_len);
            prefix[cur_len + seg_len] = L'\0';
        }
        if (!semi) {
            break;
        }
        cur = semi + 1;
    }

    DWORD old_len = GetEnvironmentVariableW(L"PATH", NULL, 0);
    size_t total_len = wcslen(prefix) + (size_t)old_len + 8;
    wchar_t *new_path = (wchar_t *)malloc(total_len * sizeof(wchar_t));
    if (new_path) {
        wcscpy(new_path, prefix);
        if (old_len > 0) {
            wchar_t *old_path = (wchar_t *)malloc(((size_t)old_len + 2) * sizeof(wchar_t));
            if (old_path) {
                if (GetEnvironmentVariableW(L"PATH", old_path, old_len + 1) > 0 && old_path[0] != L'\0') {
                    wcscat(new_path, L";");
                    wcscat(new_path, old_path);
                }
                free(old_path);
            }
        }
        SetEnvironmentVariableW(L"PATH", new_path);
        free(new_path);
    }
    free(prefix);
}

int wmain(void) {
    DWORD cap = 1024;
    wchar_t *self_path = NULL;
    for (;;) {
        self_path = (wchar_t *)malloc((size_t)cap * sizeof(wchar_t));
        if (!self_path) {
            fwprintf(stderr, L"rtljet-shim: out of memory\n");
            return 127;
        }
        DWORD got = GetModuleFileNameW(NULL, self_path, cap);
        if (got == 0) {
            free(self_path);
            fwprintf(stderr, L"rtljet-shim: GetModuleFileNameW failed (%lu)\n", GetLastError());
            return 127;
        }
        if (got < cap - 1) {
            break;
        }
        free(self_path);
        cap *= 2;
        if (cap > 65536) {
            fwprintf(stderr, L"rtljet-shim: executable path too long\n");
            return 127;
        }
    }

    /* Strip \<tool>.exe -> <tc_root>\bin, then strip \bin -> <tc_root> */
    wchar_t *sep = wcsrchr(self_path, L'\\');
    if (!sep) {
        free(self_path);
        fwprintf(stderr, L"rtljet-shim: cannot resolve bin directory\n");
        return 127;
    }
    *sep = L'\0';
    sep = wcsrchr(self_path, L'\\');
    if (!sep) {
        free(self_path);
        fwprintf(stderr, L"rtljet-shim: cannot resolve toolchain root\n");
        return 127;
    }
    *sep = L'\0';

    const wchar_t *tc_root = self_path;
    wchar_t *target_exe = join_root_rel(tc_root, WSTR(SHIM_TARGET_REL), 0);
    if (!target_exe) {
        free(self_path);
        fwprintf(stderr, L"rtljet-shim: out of memory\n");
        return 127;
    }

#ifdef SHIM_PREPEND_PATH_REL
    prepend_path_dirs(tc_root, WSTR(SHIM_PREPEND_PATH_REL));
#endif

#ifdef SHIM_VERILATOR_ROOT_REL
    {
        wchar_t *vroot = join_root_rel(tc_root, WSTR(SHIM_VERILATOR_ROOT_REL), 1);
        if (vroot) {
            SetEnvironmentVariableW(L"VERILATOR_ROOT", vroot);
            free(vroot);
        }
    }
#endif

#ifdef SHIM_MAKE_REL
    if (GetEnvironmentVariableW(L"MAKE", NULL, 0) == 0) {
        wchar_t *make_exe = join_root_rel(tc_root, WSTR(SHIM_MAKE_REL), 1);
        if (make_exe) {
            SetEnvironmentVariableW(L"MAKE", make_exe);
            free(make_exe);
        }
    }
#endif

    const wchar_t *orig_cmd = GetCommandLineW();
    const wchar_t *args_tail = skip_argv0(orig_cmd);
    size_t cmd_len = wcslen(target_exe) + wcslen(args_tail) + 8;
    wchar_t *child_cmd = (wchar_t *)malloc(cmd_len * sizeof(wchar_t));
    if (!child_cmd) {
        free(target_exe);
        free(self_path);
        fwprintf(stderr, L"rtljet-shim: out of memory\n");
        return 127;
    }
    swprintf(child_cmd, cmd_len, L"\"%ls\"%ls", target_exe, args_tail);

    /* Ignore Ctrl-C in the shim so the child process handles it and exits cleanly */
    SetConsoleCtrlHandler(NULL, TRUE);

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    ZeroMemory(&pi, sizeof(pi));
    si.cb = sizeof(si);

    if (!CreateProcessW(target_exe, child_cmd, NULL, NULL, TRUE, 0, NULL, NULL, &si, &pi)) {
        DWORD err = GetLastError();
        fwprintf(stderr, L"rtljet-shim: failed to launch '%ls' (winerr=%lu)\n", target_exe, err);
        free(child_cmd);
        free(target_exe);
        free(self_path);
        return 127;
    }

    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD exit_code = 1;
    GetExitCodeProcess(pi.hProcess, &exit_code);
    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);

    free(child_cmd);
    free(target_exe);
    free(self_path);
    return (int)exit_code;
}
