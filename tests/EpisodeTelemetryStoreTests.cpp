#include <cassert>
#include <filesystem>
#include <fstream>
#include <string>

#include "EpisodeTelemetryStore.h"
#include "sqlite3.h"

namespace {
int Count(sqlite3* database, const char* sql) {
    sqlite3_stmt* statement = nullptr;
    assert(sqlite3_prepare_v2(database, sql, -1, &statement, nullptr) == SQLITE_OK);
    assert(sqlite3_step(statement) == SQLITE_ROW);
    const int value = sqlite3_column_int(statement, 0);
    sqlite3_finalize(statement);
    return value;
}

EpisodeTelemetryInput Input(long long timestampMs, WorkloadPhase workload, bool captured = true) {
    EpisodeTelemetryInput input;
    input.snapshot.timestamp = timestampMs / 1000;
    input.snapshot.cpuUsage = 42.0;
    input.snapshot.memoryUsage = 53.0;
    input.snapshot.diskFree = 17.0;
    input.snapshot.netDownKBps = 4.0;
    input.snapshot.netUpKBps = 2.0;
    input.snapshot.processCount = 80;
    input.snapshot.intent.foregroundPid = 99;
    input.snapshot.intent.appKind = "BROWSER";
    input.qoe.timestampMs = timestampMs;
    input.qoe.collectionOverheadMs = 0.4;
    input.qoe.withinOverheadBudget = true;
    input.workload = workload;
    input.qoeCaptured = captured;
    input.collectorReady = true;
    return input;
}

EpisodeTelemetryInput ImpactInput(long long timestampMs, WorkloadPhase workload) {
    EpisodeTelemetryInput input = Input(timestampMs, workload);
    input.qoe.inputAvailable = true;
    input.qoe.inputResponseMs = 400.0;
    return input;
}
}  // namespace

int main() {
    const std::filesystem::path databasePath = std::filesystem::temp_directory_path() / "aegis_episode_telemetry_test.db";
    const std::filesystem::path exportPath = std::filesystem::temp_directory_path() / "aegis_episode_telemetry_test.csv";
    std::filesystem::remove(databasePath);
    std::filesystem::remove(exportPath);

    DeviceSupportDescriptor descriptor;
    descriptor.deviceId = EpisodeTelemetryStore::PseudonymizeLocalIdentifier("test-device");
    descriptor.hardwareFingerprint = EpisodeTelemetryStore::PseudonymizeLocalIdentifier("test-hardware");
    descriptor.windowsBuildFamily = "Windows 11";
    descriptor.cpuCoreTier = "4_LOGICAL";
    descriptor.ramTier = "4GB";
    descriptor.storageTier = "UNKNOWN";
    descriptor.gpuTier = "UNKNOWN";
    descriptor.powerMode = "AC";

    EpisodeTelemetryStore store;
    std::string error;
    assert(store.Open(databasePath.string(), descriptor, error));
    assert(store.Record(Input(1000, WorkloadPhase::ActiveInteraction), error));
    assert(store.Record(ImpactInput(3500, WorkloadPhase::ActiveInteraction), error));
    assert(store.Record(Input(6000, WorkloadPhase::ActiveInteraction, false), error));
    assert(store.Record(Input(11000, WorkloadPhase::Compilation), error));
    assert(store.ExportTelemetryCsv(exportPath.string(), error));

    sqlite3* database = nullptr;
    assert(sqlite3_open(databasePath.string().c_str(), &database) == SQLITE_OK);
    assert(Count(database, "SELECT COUNT(*) FROM devices;") == 1);
    assert(Count(database, "SELECT COUNT(*) FROM sessions;") == 1);
    assert(Count(database, "SELECT COUNT(*) FROM workload_episodes;") == 2);
    assert(Count(database, "SELECT COUNT(*) FROM telemetry_summaries;") == 3);
    assert(Count(database, "SELECT COUNT(*) FROM collector_health_samples;") == 3);
    assert(Count(database, "SELECT COUNT(*) FROM telemetry_robust_baselines;") == 3);
    // One measured outcome per captured-and-ready tick: 1000, 3500, 11000.
    // The 6000 tick was not captured and must not fabricate an outcome.
    assert(Count(database, "SELECT COUNT(*) FROM qoe_outcomes;") == 3);
    assert(Count(database, "SELECT COUNT(*) FROM qoe_outcomes WHERE input_latency_ms IS NULL;") == 2);
    assert(Count(database, "SELECT COUNT(*) FROM qoe_outcomes WHERE ui_stall_ratio IS NOT NULL;") == 0);
    assert(Count(database, "SELECT COUNT(*) FROM qoe_outcomes WHERE user_impact_event = 1;") == 1);
    // Episode one closed on the phase change at 11000 with measured impact;
    // episode two is still open and must have no label yet.
    assert(Count(database, "SELECT COUNT(*) FROM label_provenance;") == 1);
    assert(Count(database, "SELECT COUNT(*) FROM label_provenance WHERE label = 'USER_IMPACT_EVENT' AND provenance = 'MEASURED_QOE' AND certification_eligible = 1;") == 1);
    sqlite3_close(database);
    assert(std::filesystem::file_size(exportPath) > 100);

    store.Close();

    sqlite3* databaseAfterClose = nullptr;
    assert(sqlite3_open(databasePath.string().c_str(), &databaseAfterClose) == SQLITE_OK);
    // Closing the store ends episode two, which had a measured sample without
    // impact, so it earns a NO_USER_IMPACT_EVENT label rather than silence.
    assert(Count(databaseAfterClose, "SELECT COUNT(*) FROM label_provenance;") == 2);
    assert(Count(databaseAfterClose, "SELECT COUNT(*) FROM label_provenance WHERE label = 'NO_USER_IMPACT_EVENT' AND certification_eligible = 1;") == 1);
    sqlite3_close(databaseAfterClose);

    assert(store.Open(databasePath.string(), descriptor, error));
    assert(store.EnforceRetention(10000, error));
    assert(store.DeleteDeviceData(error));
    assert(sqlite3_open(databasePath.string().c_str(), &database) == SQLITE_OK);
    assert(Count(database, "SELECT COUNT(*) FROM devices;") == 0);
    assert(Count(database, "SELECT COUNT(*) FROM workload_episodes;") == 0);
    assert(Count(database, "SELECT COUNT(*) FROM telemetry_robust_baselines;") == 0);
    assert(Count(database, "SELECT COUNT(*) FROM qoe_outcomes;") == 0);
    assert(Count(database, "SELECT COUNT(*) FROM label_provenance;") == 0);
    sqlite3_close(database);
    store.Close();
    std::filesystem::remove(databasePath);
    std::filesystem::remove(exportPath);
    return 0;
}
