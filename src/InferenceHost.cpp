#include "InferenceHost.h"

#include <algorithm>
#include <filesystem>
#include <fstream>
#include <thread>

#include "AppSupport.h"

using namespace std;
namespace fs = std::filesystem;

namespace {
constexpr int AI_MODEL_RETRY_COUNT = 1;
constexpr int AI_MODEL_RETRY_DELAY_MS = 60;
constexpr int DEFAULT_AI_MODEL_TIMEOUT_MS = 8000;

string ResolvePerformanceMode(const AppConfig& config) {
    string mode = ToUpperAscii(config.GetString("PERFORMANCE_MODE", "LOW_END"));
    if (mode != "HIGH_PERFORMANCE" && mode != "BALANCED") {
        mode = "LOW_END";
    }
    return mode;
}
}  // namespace

bool UseNativeBundleInference(const AppConfig& config) {
    return ToUpperAscii(config.GetString("AI_INFERENCE_MODE", "SERVICE")) == "NATIVE_BUNDLE";
}

bool UsePersistentInferenceService(const AppConfig& config) {
    string mode = ToUpperAscii(config.GetString("AI_INFERENCE_MODE", "SERVICE"));
    return mode == "SERVICE" || mode == "PERSISTENT_SERVICE";
}

int InferenceServiceHost::DefaultTimeoutMs(const string& mode) {
    if (mode == "HIGH_PERFORMANCE") return 5000;
    if (mode == "BALANCED") return 6500;
    return DEFAULT_AI_MODEL_TIMEOUT_MS;
}

InferenceServiceHost::~InferenceServiceHost() {
    StopService();
}

bool InferenceServiceHost::IsServiceRunning() {
    if (!active_) return false;

    DWORD exitCode = 1;
    if (!GetExitCodeProcess(process_.hProcess, &exitCode)) {
        active_ = false;
        return false;
    }

    if (exitCode == STILL_ACTIVE) return true;

    CloseHandle(process_.hThread);
    CloseHandle(process_.hProcess);
    process_ = PROCESS_INFORMATION{};
    active_ = false;
    return false;
}

bool InferenceServiceHost::StartService(const AppConfig& config, const RuntimeEventSink& log) {
    if (!UsePersistentInferenceService(config)) return false;
    if (IsServiceRunning()) return true;

    const fs::path exeDir = GetExecutableDir();
    const wstring scriptPath = ResolveExistingPath({
        (exeDir / L"inference_service.py").wstring(),
        (exeDir.parent_path() / L"inference_service.py").wstring(),
        (exeDir.parent_path().parent_path() / L"inference_service.py").wstring(),
        L"inference_service.py",
        L"..\\inference_service.py",
        L"..\\..\\inference_service.py",
    });
    const wstring modelPath = ResolveExistingPath({
        (exeDir / L"ai_model.joblib").wstring(),
        (exeDir.parent_path() / L"ai_model.joblib").wstring(),
        (exeDir.parent_path().parent_path() / L"ai_model.joblib").wstring(),
        L"ai_model.joblib",
        L"..\\ai_model.joblib",
    });
    const wstring inputPath = (exeDir / L"runtime_features.json").wstring();
    const wstring outputPath = (exeDir / L"ai_prediction_service.json").wstring();

    if (scriptPath.empty() || modelPath.empty() || !fs::exists(scriptPath) || !fs::exists(modelPath)) {
        if (log) {
            log("inference_service_unavailable", {
                {"script", fs::path(scriptPath).string()},
                {"model", fs::path(modelPath).string()},
            });
        }
        return false;
    }

    const wstring pythonExe = WidenAscii(config.GetString("PYTHON_EXE", "python"));
    const int pollMs = max(200, config.GetInt("AI_SERVICE_POLL_MS", 1000));
    const wstring command =
        L"\"" + pythonExe +
        L"\" \"" + scriptPath +
        L"\" --input \"" + inputPath +
        L"\" --model \"" + modelPath +
        L"\" --output \"" + outputPath +
        L"\" --poll-ms " + to_wstring(pollMs);

    vector<wchar_t> cmdBuffer(command.begin(), command.end());
    cmdBuffer.push_back(L'\0');

    STARTUPINFOW si{};
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESHOWWINDOW;
    si.wShowWindow = SW_HIDE;

    PROCESS_INFORMATION pi{};
    const BOOL ok = CreateProcessW(
        nullptr,
        cmdBuffer.data(),
        nullptr,
        nullptr,
        FALSE,
        CREATE_NO_WINDOW,
        nullptr,
        nullptr,
        &si,
        &pi
    );

    if (!ok) {
        if (log) {
            log("inference_service_start_failed", {
                {"script", fs::path(scriptPath).string()},
                {"model", fs::path(modelPath).string()},
            });
        }
        return false;
    }

    process_ = pi;
    active_ = true;
    if (log) {
        log("inference_service_started", {
            {"script", fs::path(scriptPath).filename().string()},
            {"poll_ms", to_string(pollMs)},
        });
    }
    return true;
}

void InferenceServiceHost::StopService() {
    if (!active_) return;

    DWORD exitCode = 1;
    if (GetExitCodeProcess(process_.hProcess, &exitCode) && exitCode == STILL_ACTIVE) {
        TerminateProcess(process_.hProcess, 0);
        WaitForSingleObject(process_.hProcess, 1000);
    }

    CloseHandle(process_.hThread);
    CloseHandle(process_.hProcess);
    process_ = PROCESS_INFORMATION{};
    active_ = false;
}

ModelPrediction ReadServicePrediction() {
    ModelPrediction failed;
    const fs::path outputPath = fs::path(GetExecutableDir()) / L"ai_prediction_service.json";
    if (!fs::exists(outputPath)) return failed;

    ifstream file(outputPath);
    if (!file) return failed;

    string text((istreambuf_iterator<char>(file)), istreambuf_iterator<char>());
    return ParseModelPredictionText(text);
}

ModelPrediction RunOneShotModelPrediction(const AppConfig& config, const RuntimeEventSink& log) {
    ModelPrediction failed;

    for (int attempt = 0; attempt < AI_MODEL_RETRY_COUNT; ++attempt) {
        const fs::path exeDir = GetExecutableDir();
        const wstring scriptPath = ResolveExistingPath({
            (exeDir / L"predict_model.py").wstring(),
            (exeDir.parent_path() / L"predict_model.py").wstring(),
            (exeDir.parent_path().parent_path() / L"predict_model.py").wstring(),
            L"predict_model.py",
            L"..\\predict_model.py",
            L"..\\..\\predict_model.py",
        });
        const wstring modelPath = ResolveExistingPath({
            (exeDir / L"ai_model.joblib").wstring(),
            (exeDir.parent_path() / L"ai_model.joblib").wstring(),
            (exeDir.parent_path().parent_path() / L"ai_model.joblib").wstring(),
            L"ai_model.joblib",
            L"..\\ai_model.joblib",
        });
        const wstring inputPath = ResolveExistingPath({
            (exeDir / L"runtime_features.json").wstring(),
            (exeDir.parent_path() / L"runtime_features.json").wstring(),
            L"runtime_features.json",
        });
        const wstring outputPath = (exeDir / L"ai_prediction.txt").wstring();
        const wstring pythonExe = WidenAscii(config.GetString("PYTHON_EXE", "python"));

        const wstring command =
            L"cmd.exe /S /C \"\"" + pythonExe +
            L"\" \"" + scriptPath +
            L"\" --input \"" + inputPath +
            L"\" --model \"" + modelPath +
            L"\" > \"" + outputPath + L"\"\"";

        vector<wchar_t> cmdBuffer(command.begin(), command.end());
        cmdBuffer.push_back(L'\0');

        STARTUPINFOW si{};
        si.cb = sizeof(si);
        si.dwFlags = STARTF_USESHOWWINDOW;
        si.wShowWindow = SW_HIDE;

        PROCESS_INFORMATION pi{};
        const BOOL ok = CreateProcessW(
            nullptr,
            cmdBuffer.data(),
            nullptr,
            nullptr,
            FALSE,
            CREATE_NO_WINDOW,
            nullptr,
            nullptr,
            &si,
            &pi
        );
        if (!ok) continue;

        const string performanceMode = ResolvePerformanceMode(config);
        const DWORD timeoutMs = static_cast<DWORD>(max(
            1000, config.GetInt("AI_MODEL_TIMEOUT_MS", InferenceServiceHost::DefaultTimeoutMs(performanceMode))));
        const DWORD waitResult = WaitForSingleObject(pi.hProcess, timeoutMs);
        if (waitResult == WAIT_TIMEOUT) {
            TerminateProcess(pi.hProcess, 1);
            CloseHandle(pi.hThread);
            CloseHandle(pi.hProcess);
            fs::remove(outputPath);
            continue;
        }

        DWORD exitCode = 1;
        GetExitCodeProcess(pi.hProcess, &exitCode);
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);

        if (exitCode != 0) {
            fs::remove(outputPath);
            continue;
        }

        ifstream file(outputPath);
        const string text((istreambuf_iterator<char>(file)), istreambuf_iterator<char>());
        fs::remove(outputPath);
        return ParseModelPredictionText(text);
    }

    if (log) {
        log("inference_oneshot_failed", {});
    }
    return failed;
}
