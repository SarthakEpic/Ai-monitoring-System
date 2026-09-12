#include "NativeFeatureEngine.h"

#include "InferenceProtocol.h"

#include "NativeModelBundle.h"

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <fstream>
#include <numeric>

namespace {
double SafeMean(const std::deque<double>& values) {
    if (values.empty()) return 0.0;
    double sum = 0.0;
    for (double value : values) sum += value;
    return sum / static_cast<double>(values.size());
}

double SafeStd(const std::deque<double>& values) {
    if (values.size() < 2) return 0.0;
    const double mean = SafeMean(values);
    double squares = 0.0;
    for (double value : values) squares += (value - mean) * (value - mean);
    return std::sqrt(squares / static_cast<double>(values.size()));
}

double Last(const std::deque<double>& values) {
    return values.empty() ? 0.0 : values.back();
}

double MaxValue(const std::deque<double>& values) {
    if (values.empty()) return 0.0;
    return *std::max_element(values.begin(), values.end());
}

double MinValue(const std::deque<double>& values) {
    if (values.empty()) return 0.0;
    return *std::min_element(values.begin(), values.end());
}

double Sigmoid(double value) {
    if (value >= 0.0) {
        const double expNeg = std::exp(-value);
        return 1.0 / (1.0 + expNeg);
    }
    const double expPos = std::exp(value);
    return expPos / (1.0 + expPos);
}

double ApplyCalibration(const NativeLinearModel& model, double probability) {
    probability = std::min(1.0 - 1e-6, std::max(1e-6, probability));
    if (model.calibrationMethod == "temperature") {
        const double logit = std::log(probability / (1.0 - probability));
        return Sigmoid(logit / model.calibrationParameter1);
    }
    if (model.calibrationMethod == "sigmoid") {
        const double logit = std::log(probability / (1.0 - probability));
        return Sigmoid(model.calibrationParameter1 * logit + model.calibrationParameter2);
    }
    return probability;
}
}  // namespace

bool NativeLinearModel::Load(const std::filesystem::path& modelFile) {
    std::ifstream stream(modelFile, std::ios::binary);
    if (!stream) return false;

    char magic[4] = {};
    stream.read(magic, 4);
    if (!stream || std::string(magic, 4) != "NLV1") return false;

    std::uint32_t count = 0;
    stream.read(reinterpret_cast<char*>(&count), sizeof(count));
    if (!stream || count == 0 || count > 4096) return false;

    scalerMean.resize(count);
    scalerScale.resize(count);
    weights.resize(count);
    stream.read(reinterpret_cast<char*>(scalerMean.data()), static_cast<std::streamsize>(sizeof(double) * count));
    stream.read(reinterpret_cast<char*>(scalerScale.data()), static_cast<std::streamsize>(sizeof(double) * count));
    stream.read(reinterpret_cast<char*>(weights.data()), static_cast<std::streamsize>(sizeof(double) * count));
    stream.read(reinterpret_cast<char*>(&bias), sizeof(bias));
    if (!stream) return false;

    std::uint8_t methodCode = 0;
    stream.read(reinterpret_cast<char*>(&methodCode), sizeof(methodCode));
    stream.read(reinterpret_cast<char*>(&calibrationParameter1), sizeof(calibrationParameter1));
    stream.read(reinterpret_cast<char*>(&calibrationParameter2), sizeof(calibrationParameter2));
    if (!stream) return false;
    switch (methodCode) {
        case 1: calibrationMethod = "temperature"; break;
        case 2: calibrationMethod = "sigmoid"; break;
        default: calibrationMethod = "identity"; break;
    }

    for (double scale : scalerScale) {
        if (!(std::isfinite(scale)) || scale <= 0.0) return false;
    }
    for (double weight : weights) {
        if (!std::isfinite(weight)) return false;
    }
    return true;
}

std::vector<double> NativeFeatureEngine::ComputeFeatures(const RuntimeFeaturePacket& packet, const NativeLinearModel& model) {
    const std::deque<double>& cpu = packet.cpuHistory;
    const std::deque<double>& mem = packet.memoryHistory;
    const std::deque<double>& disk = packet.diskHistory;
    const std::deque<double>& net = packet.networkHistory;
    const std::deque<double>& process = packet.processHistory;
    const std::deque<double>& topCpu = packet.topProcessCpuHistory;
    const std::deque<double>& topMem = packet.topProcessMemoryHistory;
    const std::deque<double>& inputLatency = packet.inputLatencyHistory;
    const std::deque<double>& io = packet.ioHistory;

    std::size_t window = cpu.size();
    window = std::min(window, mem.size());
    window = std::min(window, disk.size());
    window = std::min(window, net.size());
    window = std::min(window, process.size());
    window = std::min(window, topCpu.size());
    window = std::min(window, topMem.size());
    if (window == 0) return {};

    int cpuBreaches = 0;
    for (double value : cpu) {
        if (value >= static_cast<double>(model.cpuThreshold)) ++cpuBreaches;
    }

    return {
        Last(cpu), SafeMean(cpu), MaxValue(cpu), SafeStd(cpu),
        Last(mem), SafeMean(mem), MaxValue(mem),
        Last(disk), MinValue(disk),
        Last(net), MaxValue(net),
        Last(process), MaxValue(process),
        Last(topCpu), MaxValue(topCpu),
        Last(topMem), MaxValue(topMem),
        inputLatency.empty() ? 0.0 : Last(inputLatency),
        io.empty() ? 0.0 : Last(io),
        static_cast<double>(cpuBreaches),
    };
}

bool NativeFeatureEngine::LoadBundle(
    const std::filesystem::path& manifestPath,
    bool requireSignature,
    NativeLinearModel& model,
    std::string& modelId,
    std::string& reason) {
    NativeModelBundlePolicy policy;
    policy.expectedFeatureSchemaHash = kFeatureSchemaHash;
    policy.expectedFeatureCount = kFeatureCount;
    policy.requireAuthenticodeSignature = requireSignature;
    const NativeModelBundleValidator validator;
    const NativeModelBundleResult result = validator.Validate(manifestPath, policy);
    if (!result.accepted) {
        reason = result.reason;
        return false;
    }
    modelId = result.modelId;

    // Thresholds live in the manifest as simple key=value lines.
    std::ifstream manifestStream(manifestPath);
    if (!manifestStream) {
        reason = "manifest_unreadable";
        return false;
    }
    std::string line;
    while (std::getline(manifestStream, line)) {
        const auto equals = line.find('=');
        if (equals == std::string::npos) continue;
        const std::string key = line.substr(0, equals);
        const std::string value = line.substr(equals + 1);
        try {
            if (key == "cpu_threshold") model.cpuThreshold = std::stoi(value);
            else if (key == "mem_threshold") model.memThreshold = std::stoi(value);
            else if (key == "disk_threshold") model.diskThreshold = std::stoi(value);
        } catch (...) {
            reason = "invalid_manifest_threshold";
            return false;
        }
    }

    if (!model.Load(manifestPath.parent_path() / result.modelFile)) {
        reason = "model_file_unreadable";
        return false;
    }
    reason = "native_bundle_verified";
    return true;
}

double NativeFeatureEngine::Score(const std::vector<double>& features, const NativeLinearModel& model) {
    if (features.size() != model.weights.size() || features.empty()) return -1.0;
    double logit = model.bias;
    for (std::size_t index = 0; index < features.size(); ++index) {
        const double standardized = (features[index] - model.scalerMean[index]) / model.scalerScale[index];
        logit += model.weights[index] * standardized;
    }
    return ApplyCalibration(model, Sigmoid(logit));
}
