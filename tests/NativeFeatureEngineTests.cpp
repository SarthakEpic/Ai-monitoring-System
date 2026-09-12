// Golden test: the C++ native scorer must reproduce the Python-computed
// features and probability for the deterministic fixture exactly (within
// 1e-6).  This pins the native_linear_v1 contract between the exporter,
// the trainer's native head, and the runtime engine.

#include "NativeFeatureEngine.h"
#include "InferenceProtocol.h"

#include <cmath>
#include <deque>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <vector>

namespace {

std::deque<double> ParseSeries(const std::string& csv) {
    std::deque<double> values;
    std::stringstream stream(csv);
    std::string item;
    while (std::getline(stream, item, ',')) {
        if (!item.empty()) values.push_back(std::stod(item));
    }
    return values;
}

}  // namespace

int main() {
    std::ifstream fixtureStream;
    std::string modelPath;
    // CTest may run from the build directory; try the repo-root-relative
    // paths used both by direct runs and by CTest.
    for (const char* base : {"tests/golden", "../tests/golden", "../../tests/golden"}) {
        std::string candidate = std::string(base) + "/native_golden.fixture";
        fixtureStream.open(candidate);
        if (fixtureStream) {
            modelPath = std::string(base) + "/native_golden.model";
            break;
        }
    }
    if (!fixtureStream) {
        std::cerr << "FAIL: golden fixture not found (run from repo root)\n";
        return 1;
    }

    RuntimeFeaturePacket packet;
    std::deque<double> expectedFeatures;
    double expectedProbability = 0.0;
    std::string schemaHash;
    std::string line;
    while (std::getline(fixtureStream, line)) {
        const auto equals = line.find('=');
        if (equals == std::string::npos) continue;
        const std::string key = line.substr(0, equals);
        const std::string value = line.substr(equals + 1);
        if (key == "cpu_history") packet.cpuHistory = ParseSeries(value);
        else if (key == "mem_history") packet.memoryHistory = ParseSeries(value);
        else if (key == "disk_history") packet.diskHistory = ParseSeries(value);
        else if (key == "net_history") packet.networkHistory = ParseSeries(value);
        else if (key == "process_history") packet.processHistory = ParseSeries(value);
        else if (key == "top_process_cpu_history") packet.topProcessCpuHistory = ParseSeries(value);
        else if (key == "top_process_mem_history") packet.topProcessMemoryHistory = ParseSeries(value);
        else if (key == "input_latency_history") packet.inputLatencyHistory = ParseSeries(value);
        else if (key == "io_history") packet.ioHistory = ParseSeries(value);
        else if (key == "cpu_threshold") packet.cpuThreshold = std::stoi(value);
        else if (key == "mem_threshold") packet.memoryThreshold = std::stoi(value);
        else if (key == "disk_threshold") packet.diskThreshold = std::stoi(value);
        else if (key == "expected_features") expectedFeatures = ParseSeries(value);
        else if (key == "expected_probability") expectedProbability = std::stod(value);
        else if (key == "feature_schema_hash") schemaHash = value;
    }

    if (expectedFeatures.size() != static_cast<size_t>(NativeFeatureEngine::kFeatureCount)) {
        std::cerr << "FAIL: fixture feature count mismatch\n";
        return 1;
    }
    if (schemaHash != NativeFeatureEngine::kFeatureSchemaHash) {
        std::cerr << "FAIL: feature schema hash mismatch between exporter and engine\n";
        return 1;
    }

    NativeLinearModel model;
    if (!model.Load(modelPath)) {
        std::cerr << "FAIL: native model failed to load\n";
        return 1;
    }
    model.cpuThreshold = packet.cpuThreshold;
    model.memThreshold = packet.memoryThreshold;
    model.diskThreshold = packet.diskThreshold;

    const std::vector<double> features = NativeFeatureEngine::ComputeFeatures(packet, model);
    const std::vector<double> expected(expectedFeatures.begin(), expectedFeatures.end());
    if (features.size() != expected.size()) {
        std::cerr << "FAIL: engine produced " << features.size() << " features\n";
        return 1;
    }
    for (size_t index = 0; index < features.size(); ++index) {
        if (std::abs(features[index] - expected[index]) > 1e-6) {
            std::cerr << "FAIL: feature " << index << " mismatch: "
                      << features[index] << " vs " << expected[index] << "\n";
            return 1;
        }
    }

    const double probability = NativeFeatureEngine::Score(features, model);
    if (std::abs(probability - expectedProbability) > 1e-6) {
        std::cerr << "FAIL: probability mismatch: " << probability
                  << " vs " << expectedProbability << "\n";
        return 1;
    }

    std::cout << "NativeFeatureEngineTests: features and score match the golden fixture\n";
    return 0;
}
