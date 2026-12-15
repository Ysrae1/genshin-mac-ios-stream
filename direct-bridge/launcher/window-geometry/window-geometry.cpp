// Codex, 2026-11-07. Read-only Win64 geometry inventory; never changes the target.
#define WIN32_LEAN_AND_MEAN
#define _WIN32_WINNT 0x0600
#include <windows.h>
#include <stdint.h>

static char output[4096];
static unsigned used;
static void text(const char* value) { while (*value && used + 1 < sizeof output) output[used++] = *value++; }
static void number(uint64_t value) {
    char digits[24]; unsigned count = 0;
    do { digits[count++] = char('0' + value % 10); value /= 10; } while (value);
    while (count && used + 1 < sizeof output) output[used++] = digits[--count];
}
static void signed_number(LONG value) {
    if (value < 0) { text("-"); number(uint64_t(-int64_t(value))); }
    else number(uint64_t(value));
}
static void hex(uintptr_t value) {
    char digits[16]; unsigned count = 0;
    text("\"0x");
    do { digits[count++] = "0123456789abcdef"[value & 15]; value >>= 4; } while (value);
    while (count && used + 1 < sizeof output) output[used++] = digits[--count];
    text("\"");
}
static void rect(const RECT& value) {
    text("["); signed_number(value.left); text(","); signed_number(value.top);
    text(","); signed_number(value.right); text(","); signed_number(value.bottom); text("]");
}
static bool equal(const WCHAR* a, const WCHAR* b, bool ignore_case = false) {
    for (;;) {
        WCHAR x = *a++, y = *b++;
        if (ignore_case) {
            if (x >= L'A' && x <= L'Z') x += L'a' - L'A';
            if (y >= L'A' && y <= L'Z') y += L'a' - L'A';
        }
        if (x != y) return false;
        if (!x) return true;
    }
}
struct Inventory { HWND hwnd; DWORD pid; unsigned matches; unsigned unresolved; DWORD error; };
static BOOL CALLBACK enumerate(HWND hwnd, LPARAM parameter) {
    Inventory& state = *reinterpret_cast<Inventory*>(parameter);
    if (!IsWindowVisible(hwnd)) return TRUE;
    WCHAR klass[128];
    if (!GetClassNameW(hwnd, klass, 128) || !equal(klass, L"UnityWndClass")) return TRUE;
    DWORD pid = 0;
    if (!GetWindowThreadProcessId(hwnd, &pid) || !pid) {
        ++state.unresolved; state.error = GetLastError(); return TRUE;
    }
    HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!process) { ++state.unresolved; state.error = GetLastError(); return TRUE; }
    static WCHAR image[32768];
    DWORD size = 32768;
    BOOL ok = QueryFullProcessImageNameW(process, 0, image, &size);
    DWORD error = ok ? ERROR_SUCCESS : GetLastError();
    CloseHandle(process);
    if (!ok || !size || size >= 32768) { ++state.unresolved; state.error = error; return TRUE; }
    image[size] = 0;
    const WCHAR* basename = image;
    for (DWORD i = 0; i < size; ++i) if (image[i] == L'\\' || image[i] == L'/') basename = image + i + 1;
    if (!equal(basename, L"YuanShen.exe", true)) return TRUE;
    ++state.matches; state.hwnd = hwnd; state.pid = pid;
    return TRUE;
}
static int failure(const char* message, DWORD error, const Inventory& state) {
    text("{\"schema\":1,\"read_only\":true,\"ok\":false,\"error\":\""); text(message);
    text("\",\"win32_error\":"); number(error); text(",\"matches\":"); number(state.matches);
    text(",\"unresolved_unity_windows\":"); number(state.unresolved); text("}\n"); return 1;
}
static int run() {
    Inventory state = {};
    if (!SetProcessDPIAware() && !IsProcessDPIAware()) return failure("dpi_awareness_failed", GetLastError(), state);
    SetLastError(ERROR_SUCCESS);
    if (!EnumWindows(enumerate, reinterpret_cast<LPARAM>(&state))) return failure("enumeration_failed", GetLastError(), state);
    if (state.unresolved) return failure("process_identity_unresolved", state.error, state);
    if (state.matches != 1) return failure(state.matches ? "multiple_matching_windows" : "no_matching_window", 0, state);
    DWORD current_pid = 0; WCHAR klass[128];
    if (!IsWindowVisible(state.hwnd) || !GetWindowThreadProcessId(state.hwnd, &current_pid) || current_pid != state.pid ||
        !GetClassNameW(state.hwnd, klass, 128) || !equal(klass, L"UnityWndClass"))
        return failure("window_changed_during_query", GetLastError(), state);
    RECT window, client; POINT origin = {0, 0};
    if (!GetWindowRect(state.hwnd, &window) || !GetClientRect(state.hwnd, &client) || !ClientToScreen(state.hwnd, &origin))
        return failure("geometry_query_failed", GetLastError(), state);
    SetLastError(ERROR_SUCCESS);
    LONG_PTR style = GetWindowLongPtrW(state.hwnd, GWL_STYLE);
    if (!style && GetLastError()) return failure("style_query_failed", GetLastError(), state);
    SetLastError(ERROR_SUCCESS);
    LONG_PTR exstyle = GetWindowLongPtrW(state.hwnd, GWL_EXSTYLE);
    if (!exstyle && GetLastError()) return failure("exstyle_query_failed", GetLastError(), state);
    text("{\"schema\":1,\"read_only\":true,\"ok\":true,\"matches\":1,\"dpi_aware\":true,\"pid\":"); number(state.pid);
    text(",\"hwnd\":"); hex(reinterpret_cast<uintptr_t>(state.hwnd));
    text(",\"image_basename\":\"YuanShen.exe\",\"class_name\":\"UnityWndClass\",\"style\":"); number(DWORD(style));
    text(",\"exstyle\":"); number(DWORD(exstyle)); text(",\"frame\":"); rect(window);
    text(",\"client\":"); rect(client); text(",\"client_origin\":["); signed_number(origin.x);
    text(","); signed_number(origin.y); text("],\"visible\":true,\"minimized\":"); text(IsIconic(state.hwnd) ? "true" : "false"); text("}\n");
    return 0;
}
extern "C" void probe_entry() {
    int result = run(); DWORD written = 0;
    if (!WriteFile(GetStdHandle(STD_OUTPUT_HANDLE), output, used, &written, nullptr) || written != used) result = 2;
    ExitProcess(result);
}
