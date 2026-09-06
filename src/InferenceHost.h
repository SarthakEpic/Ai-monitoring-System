#pragma once

#include <windows.h>

#include <functional>
#include <map>
#include <string>

#include "AppConfig.h"
#include "InferenceProtocol.h"

// Owns the local research inference worker (persistent service or one-shot
// fallback) and the mode selection for native bundle inference. Extracted
// from main.cpp; this module is the single seam where the future signed
// native IPC inference path will replace the JSON file bridge. Model output
// is research-only and can never authorize an action.

using RuntimeEventSink = std::function<void(const std::string&, const std::map<std::string, std::string>&)>;

bool UseNativeBundleInference(const AppConfig& config);
bool UsePersistentInferenceService(const AppConfig& config);
ModelPrediction ReadServicePrediction();
ModelPrediction RunOneShotModelPrediction(const AppConfig& config, const RuntimeEventSink& log);

class InferenceServiceHost {
public:
    InferenceServiceHost() = default;
    ~InferenceServiceHost();
    InferenceServiceHost(const InferenceServiceHost&) = delete;
    InferenceServiceHost& operator=(const InferenceServiceHost&) = delete;

    bool IsServiceRunning();
    bool StartService(const AppConfig& config, const RuntimeEventSink& log);
    void StopService();

    static int DefaultTimeoutMs(const std::string& performanceMode);

private:
    PROCESS_INFORMATION process_{};
    bool active_ = false;
};
