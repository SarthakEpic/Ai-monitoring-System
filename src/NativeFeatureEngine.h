#pragma once

#include <filesystem>
#include <string>
#include <vector>

struct RuntimeFeaturePacket;

struct NativeLinearModel {
    std::vector<double> scalerMean;
    std::vector<double> scalerScale;
    std::vector<double> weights;
    double bias = 0.0;
    std::string calibrationMethod = "identity";
    double calibrationParameter1 = 0.0;
    double calibrationParameter2 = 0.0;
    int cpuThreshold = 80;
    int memThreshold = 85;
    int diskThreshold = 10;

    [[nodiscard]] bool Load(const std::filesystem::path& modelFile);
};

// Distilled linear scorer for the signed native bundle path
// (format=native_linear_v1).  Features are recomputed natively from the same
// runtime packet the Python bridge consumes; the 20-feature subset and its
// schema hash must match scripts/export_native_bundle.py exactly (pinned by
// the golden test).
class NativeFeatureEngine {
public:
    static constexpr int kFeatureCount = 20;
    // sha256 of the canonical JSON array of feature names; keep in sync with
    // the exporter (verified by NativeFeatureEngineTests golden fixtures).
    static constexpr const char* kFeatureSchemaHash =
        "ba1090940237756b794398be9c2857fd8039b2111f52bf510b3a401b1701c795";

    [[nodiscard]] static std::vector<double> ComputeFeatures(const RuntimeFeaturePacket& packet, const NativeLinearModel& model);
    [[nodiscard]] static double Score(const std::vector<double>& features, const NativeLinearModel& model);

    // Validate the manifest, read thresholds, and load the binary weights.
    // Returns false with a reason on any failure (fail closed).
    static bool LoadBundle(
        const std::filesystem::path& manifestPath,
        bool requireSignature,
        NativeLinearModel& model,
        std::string& modelId,
        std::string& reason);
};
