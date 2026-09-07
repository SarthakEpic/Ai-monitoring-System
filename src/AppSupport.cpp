#include "AppSupport.h"

#include <windows.h>

#include <algorithm>
#include <chrono>
#include <cctype>
#include <fstream>
#include <mutex>
#include <system_error>

using namespace std;

namespace {
mutex g_logMutex;
}

wstring WidenAscii(const string& text) {
    return wstring(text.begin(), text.end());
}

wstring GetExecutableDir() {
    wchar_t path[MAX_PATH];
    DWORD len = GetModuleFileNameW(nullptr, path, MAX_PATH);
    if (len == 0 || len >= MAX_PATH) return L".";
    return filesystem::path(path).parent_path().wstring();
}

wstring ResolveExistingPath(const vector<wstring>& candidates) {
    for (const auto& candidate : candidates) {
        if (!candidate.empty() && filesystem::exists(candidate)) {
            return candidate;
        }
    }
    return candidates.empty() ? L"" : candidates.front();
}

string ResolveExistingPathString(const vector<filesystem::path>& candidates) {
    for (const auto& candidate : candidates) {
        if (!candidate.empty() && filesystem::exists(candidate)) {
            return candidate.string();
        }
    }
    return candidates.empty() ? "" : candidates.front().string();
}

string ToUpperAscii(string text) {
    transform(text.begin(), text.end(), text.begin(), [](unsigned char ch) {
        return static_cast<char>(toupper(ch));
    });
    return text;
}

string JsonEscape(const string& value) {
    string escaped;
    escaped.reserve(value.size());
    for (char ch : value) {
        switch (ch) {
        case '\\': escaped += "\\\\"; break;
        case '"': escaped += "\\\""; break;
        case '\n': escaped += "\\n"; break;
        case '\r': escaped += "\\r"; break;
        case '\t': escaped += "\\t"; break;
        default: escaped.push_back(ch); break;
        }
    }
    return escaped;
}

void AppendRuntimeLog(const string& event, const map<string, string>& fields) {
    lock_guard<mutex> lock(g_logMutex);
    const filesystem::path logPath = filesystem::path(GetExecutableDir()) / L"runtime_events.jsonl";
    // Size-based rotation (runtime_events.jsonl -> .1 -> .2 -> .3): a monitor
    // that runs for weeks on a low-end machine must not grow an unbounded log.
    constexpr unsigned long long kMaxLogBytes = 10ull * 1024 * 1024;
    std::error_code rotateError;
    if (filesystem::exists(logPath, rotateError) && !rotateError &&
        filesystem::file_size(logPath, rotateError) > kMaxLogBytes && !rotateError) {
        auto rotated = [&logPath](const wchar_t* suffix) {
            filesystem::path shifted = logPath;
            shifted += suffix;
            return shifted;
        };
        filesystem::remove(rotated(L".3"), rotateError);
        filesystem::rename(rotated(L".2"), rotated(L".3"), rotateError);
        filesystem::rename(rotated(L".1"), rotated(L".2"), rotateError);
        filesystem::rename(logPath, rotated(L".1"), rotateError);
    }
    ofstream file(logPath, ios::app);
    if (!file) return;

    const auto now = chrono::system_clock::to_time_t(chrono::system_clock::now());
    file << "{\"ts\":" << now << ",\"event\":\"" << JsonEscape(event) << "\"";
    for (const auto& [key, value] : fields) {
        file << ",\"" << JsonEscape(key) << "\":\"" << JsonEscape(value) << "\"";
    }
    file << "}\n";
}
