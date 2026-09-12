cmake_minimum_required(VERSION 3.20)
project(PredictiveAutoHeal VERSION 0.2.0 LANGUAGES C CXX)
set(APP_VERSION "${CMAKE_PROJECT_VERSION}-dev")
configure_file(src/version.h.in ${CMAKE_BINARY_DIR}/generated/version.h @ONLY)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# Sources use flat includes ("Component.h"); tests need this to resolve them.
include_directories(${CMAKE_SOURCE_DIR}/src)
include_directories(${CMAKE_BINARY_DIR}/generated)

if(MSVC)
    # Serialize MSVC program database writes for all targets on clean builds.
    add_compile_options(/FS)
endif()

# Bundled SQLite amalgamation, compiled once as a static library and reused by
# every target that needs persistence.
add_library(sqlite_amalgamation STATIC third_party/sqlite/sqlite3.c)
set_source_files_properties(third_party/sqlite/sqlite3.c PROPERTIES LANGUAGE C COMPILE_OPTIONS "/W0")
target_include_directories(sqlite_amalgamation PUBLIC ${CMAKE_SOURCE_DIR}/third_party/sqlite)

add_executable(PredictiveAutoHeal
    src/AdaptiveSampling.cpp
    src/MonitoringScheduler.cpp
    src/ModernDashboardUI.cpp
    src/ObserverEffectGovernor.cpp
    src/RuntimeFoundation.cpp
    src/RuntimeOrchestrator.cpp
    src/RuntimeStateStore.cpp
    src/ThreadedRuntimeComponent.cpp
    src/RollingFeatureCache.cpp
    src/main.cpp
    src/AppSupport.cpp
    src/InferenceHost.cpp
    src/ActionVerification.cpp
    src/AdaptiveBaseline.cpp
    src/AppConfig.cpp
    src/AutoHealPlanner.cpp
    src/BackgroundAgent.cpp
    src/BenchmarkProof.cpp
    src/BrowserIntegrationBridge.cpp
    src/CausalChecksum.cpp
    src/DatabaseMigrations.cpp
    src/EpisodeTelemetryStore.cpp
    src/CooperativeIntegrations.cpp
    src/DecisionEngine.cpp
    src/DashboardCommandController.cpp
    src/HealingVerifier.cpp
    src/ImpactLearning.cpp
    src/InferenceProtocol.cpp
    src/LowEndAutopilot.cpp
    src/MetricsPipeline.cpp
    src/MetricsStorage.cpp
    src/PerformanceIntelligence.cpp
    src/RuntimeHealth.cpp
    src/ReliabilityGate.cpp
    src/ReliabilityBudget.cpp
    src/ReliabilityCascade.cpp
    src/SafeOnlinePolicy.cpp
    src/SafetyPolicy.cpp
    src/SecureActuation.cpp
    src/ProcessClassifier.cpp
    src/ProcessGenome.cpp
    src/ProcessTelemetry.cpp
    src/ResourceOrchestrator.cpp
    src/SystemMetrics.cpp
    src/UserIntent.cpp
    src/NativeModelBundle.cpp
    src/NativeFeatureEngine.cpp
)
target_link_libraries(PredictiveAutoHeal PRIVATE sqlite_amalgamation Bcrypt Wintrust)

add_executable(Aegis99ActuatorService
    src/ActuatorServiceMain.cpp
    src/ActuatorPipeServer.cpp
    src/SecureActuation.cpp
    src/ProofLedger.cpp
    src/ReliabilityGate.cpp
    src/RuntimeFoundation.cpp
)
target_link_libraries(Aegis99ActuatorService PRIVATE sqlite_amalgamation)
target_compile_definitions(Aegis99ActuatorService PRIVATE UNICODE _UNICODE NOMINMAX)
target_link_libraries(Aegis99ActuatorService PRIVATE Advapi32 Bcrypt)
add_executable(PredictiveAutoHealBrowserHost src/BrowserNativeHost.cpp)
target_compile_definitions(PredictiveAutoHealBrowserHost PRIVATE UNICODE _UNICODE NOMINMAX)
add_dependencies(PredictiveAutoHeal PredictiveAutoHealBrowserHost)

target_compile_definitions(PredictiveAutoHeal PRIVATE UNICODE _UNICODE NOMINMAX)
target_link_libraries(PredictiveAutoHeal PRIVATE Advapi32 User32 Gdi32 Iphlpapi Psapi Pdh Dwmapi Bcrypt Bits Ole32 Wintrust Crypt32 Shell32)

add_custom_command(TARGET PredictiveAutoHeal POST_BUILD
    COMMAND ${CMAKE_COMMAND} -E copy_if_different
        "${CMAKE_SOURCE_DIR}/config.txt"
        "${CMAKE_SOURCE_DIR}/scripts/predict_model.py"
        "${CMAKE_SOURCE_DIR}/scripts/inference_service.py"
        "${CMAKE_SOURCE_DIR}/scripts/model_features.py"
        "${CMAKE_SOURCE_DIR}/scripts/feature_engineering_v3.py"
        "${CMAKE_SOURCE_DIR}/scripts/labeling.py"
        "${CMAKE_SOURCE_DIR}/scripts/set_training_label.py"
        "${CMAKE_SOURCE_DIR}/scripts/training_data_summary.py"
        "${CMAKE_SOURCE_DIR}/scripts/process_genome_summary.py"
        "${CMAKE_SOURCE_DIR}/scripts/user_intent_summary.py"
        "${CMAKE_SOURCE_DIR}/scripts/decision_audit_summary.py"
        "${CMAKE_SOURCE_DIR}/scripts/heal_plan_summary.py"
        "${CMAKE_SOURCE_DIR}/scripts/heal_verification_summary.py"
        "${CMAKE_SOURCE_DIR}/scripts/safety_policy_summary.py"
        "${CMAKE_SOURCE_DIR}/scripts/runtime_health_summary.py"
        "${CMAKE_SOURCE_DIR}/scripts/runtime_performance_summary.py"
        "${CMAKE_SOURCE_DIR}/scripts/adaptive_baseline_summary.py"
        "${CMAKE_SOURCE_DIR}/scripts/autopilot_summary.py"
        "${CMAKE_SOURCE_DIR}/install_startup.ps1"
        "${CMAKE_SOURCE_DIR}/install_browser_integration.ps1"
        "${CMAKE_SOURCE_DIR}/training_label.txt"
        "${CMAKE_SOURCE_DIR}/docs/design/PROCESS_GENOME.md"
        "${CMAKE_SOURCE_DIR}/docs/design/USER_INTENT.md"
        "${CMAKE_SOURCE_DIR}/docs/design/DECISION_ENGINE.md"
        "${CMAKE_SOURCE_DIR}/docs/design/AUTO_HEAL_PLANNER.md"
        "${CMAKE_SOURCE_DIR}/docs/design/HEALING_VERIFIER.md"
        "${CMAKE_SOURCE_DIR}/docs/design/SAFETY_POLICY.md"
        "${CMAKE_SOURCE_DIR}/docs/design/RUNTIME_OBSERVABILITY.md"
        "${CMAKE_SOURCE_DIR}/docs/design/ADAPTIVE_BASELINE.md"
        "${CMAKE_SOURCE_DIR}/docs/design/LOW_END_AUTOPILOT.md"
        "${CMAKE_SOURCE_DIR}/docs/design/BACKGROUND_AGENT.md"
        "${CMAKE_SOURCE_DIR}/docs/design/BENCHMARK_PROOF.md"
        "${CMAKE_SOURCE_DIR}/docs/design/DATA_COLLECTION.md"
        "${CMAKE_SOURCE_DIR}/requirements.txt"
        "$<TARGET_FILE_DIR:PredictiveAutoHeal>"
    COMMAND ${CMAKE_COMMAND} -E copy_directory
        "${CMAKE_SOURCE_DIR}/integrations"
        "$<TARGET_FILE_DIR:PredictiveAutoHeal>/integrations"
    COMMAND ${CMAKE_COMMAND} -E copy_if_different
        "$<TARGET_FILE:PredictiveAutoHealBrowserHost>"
        "$<TARGET_FILE_DIR:PredictiveAutoHeal>"
)

set(OPTIONAL_MODEL_FILES
    "${CMAKE_BINARY_DIR}/ai_model.joblib"
    "${CMAKE_BINARY_DIR}/ai_model_meta.json"
)

foreach(OPTIONAL_MODEL_FILE IN LISTS OPTIONAL_MODEL_FILES)
    if(EXISTS "${OPTIONAL_MODEL_FILE}")
        add_custom_command(TARGET PredictiveAutoHeal POST_BUILD
            COMMAND ${CMAKE_COMMAND} -E copy_if_different
                "${OPTIONAL_MODEL_FILE}"
                "$<TARGET_FILE_DIR:PredictiveAutoHeal>"
        )
    endif()
endforeach()

include(CTest)

if(BUILD_TESTING)
    add_executable(StageAutopilotTests
        tests/StageAutopilotTests.cpp
        src/BackgroundAgent.cpp
        src/BenchmarkProof.cpp
        src/LowEndAutopilot.cpp
    )
    target_compile_definitions(StageAutopilotTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME StageAutopilotTests COMMAND StageAutopilotTests)

    add_executable(RuntimeFoundationTests
        tests/RuntimeFoundationTests.cpp
        src/RuntimeFoundation.cpp
        src/RuntimeOrchestrator.cpp
        src/RuntimeStateStore.cpp
        src/ThreadedRuntimeComponent.cpp
    )
    target_compile_definitions(RuntimeFoundationTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME RuntimeFoundationTests COMMAND RuntimeFoundationTests)

    add_executable(ThreadedRuntimeComponentTests
        tests/ThreadedRuntimeComponentTests.cpp
        src/ThreadedRuntimeComponent.cpp
        src/RuntimeFoundation.cpp
        src/RuntimeOrchestrator.cpp
        src/RuntimeStateStore.cpp
    )
    target_compile_definitions(ThreadedRuntimeComponentTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME ThreadedRuntimeComponentTests COMMAND ThreadedRuntimeComponentTests)

    add_executable(AdaptiveSamplingTests
        tests/AdaptiveSamplingTests.cpp
        src/AdaptiveSampling.cpp
    )
    target_compile_definitions(AdaptiveSamplingTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME AdaptiveSamplingTests COMMAND AdaptiveSamplingTests)
    add_executable(MonitoringSchedulerTests
        tests/MonitoringSchedulerTests.cpp
        src/MonitoringScheduler.cpp
    )
    target_compile_definitions(MonitoringSchedulerTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME MonitoringSchedulerTests COMMAND MonitoringSchedulerTests)
    add_executable(DecisionEngineTests
        tests/DecisionEngineTests.cpp
        src/DecisionEngine.cpp
    )
    target_compile_definitions(DecisionEngineTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME DecisionEngineTests COMMAND DecisionEngineTests)
    add_executable(DashboardCommandControllerTests
        tests/DashboardCommandControllerTests.cpp
        src/DashboardCommandController.cpp
    )
    target_compile_definitions(DashboardCommandControllerTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME DashboardCommandControllerTests COMMAND DashboardCommandControllerTests)
    add_executable(ReliabilityGateTests
        tests/ReliabilityGateTests.cpp
        src/ReliabilityGate.cpp
        src/RuntimeFoundation.cpp
    )
    target_compile_definitions(ReliabilityGateTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME ReliabilityGateTests COMMAND ReliabilityGateTests)
    add_executable(CausalChecksumTests
        tests/CausalChecksumTests.cpp
        src/CausalChecksum.cpp
    )
    target_compile_definitions(CausalChecksumTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME CausalChecksumTests COMMAND CausalChecksumTests)
    add_executable(ReliabilityBudgetTests
        tests/ReliabilityBudgetTests.cpp
        src/ReliabilityBudget.cpp
    )
    target_compile_definitions(ReliabilityBudgetTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME ReliabilityBudgetTests COMMAND ReliabilityBudgetTests)
    add_executable(ReliabilityCascadeTests
        tests/ReliabilityCascadeTests.cpp
        src/ReliabilityCascade.cpp
        src/CausalChecksum.cpp
    )
    target_compile_definitions(ReliabilityCascadeTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME ReliabilityCascadeTests COMMAND ReliabilityCascadeTests)
    add_executable(SecureActuationTests
        tests/SecureActuationTests.cpp
        src/SecureActuation.cpp
        src/ProofLedger.cpp
        src/ReliabilityGate.cpp
        src/RuntimeFoundation.cpp
    )
    target_link_libraries(SecureActuationTests PRIVATE sqlite_amalgamation)
    target_compile_definitions(SecureActuationTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME SecureActuationTests COMMAND SecureActuationTests)
    add_executable(SecureProtocolFuzzTests
        tests/SecureProtocolFuzzTests.cpp
        src/SecureActuation.cpp
        src/ReliabilityGate.cpp
        src/RuntimeFoundation.cpp
    )
    target_compile_definitions(SecureProtocolFuzzTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME SecureProtocolFuzzTests COMMAND SecureProtocolFuzzTests)
    add_executable(NativeModelBundleTests
        tests/NativeModelBundleTests.cpp
        src/NativeModelBundle.cpp
    )

    add_executable(NativeFeatureEngineTests
        tests/NativeFeatureEngineTests.cpp
        src/NativeFeatureEngine.cpp
        src/NativeModelBundle.cpp
        src/InferenceProtocol.cpp
    )
    target_compile_definitions(NativeFeatureEngineTests PRIVATE UNICODE _UNICODE NOMINMAX)
    target_link_libraries(NativeFeatureEngineTests PRIVATE Bcrypt Wintrust)
    add_test(NAME NativeFeatureEngineTests COMMAND NativeFeatureEngineTests)
    target_compile_definitions(NativeModelBundleTests PRIVATE UNICODE _UNICODE NOMINMAX)
    target_link_libraries(NativeModelBundleTests PRIVATE Bcrypt Wintrust Crypt32)
    add_test(NAME NativeModelBundleTests COMMAND NativeModelBundleTests)
    add_executable(InferenceProtocolTests
        tests/InferenceProtocolTests.cpp
        src/InferenceProtocol.cpp
    )
    target_compile_definitions(InferenceProtocolTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME InferenceProtocolTests COMMAND InferenceProtocolTests)
    set_tests_properties(InferenceProtocolTests PROPERTIES TIMEOUT 10)
    add_executable(RollingFeatureCacheTests
        tests/RollingFeatureCacheTests.cpp
        src/RollingFeatureCache.cpp
    )
    target_compile_definitions(RollingFeatureCacheTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME RollingFeatureCacheTests COMMAND RollingFeatureCacheTests)
    add_executable(ObserverEffectGovernorTests
        tests/ObserverEffectGovernorTests.cpp
        src/ObserverEffectGovernor.cpp
    )
    target_compile_definitions(ObserverEffectGovernorTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME ObserverEffectGovernorTests COMMAND ObserverEffectGovernorTests)
    add_executable(DatabaseMigrationsTests
        tests/DatabaseMigrationsTests.cpp
        src/DatabaseMigrations.cpp
    )
    target_link_libraries(DatabaseMigrationsTests PRIVATE sqlite_amalgamation)
    target_compile_definitions(DatabaseMigrationsTests PRIVATE UNICODE _UNICODE NOMINMAX)
    add_test(NAME DatabaseMigrationsTests COMMAND DatabaseMigrationsTests)
    add_executable(EpisodeTelemetryStoreTests
        tests/EpisodeTelemetryStoreTests.cpp
        src/EpisodeTelemetryStore.cpp
        src/DatabaseMigrations.cpp
        src/PerformanceIntelligence.cpp
    )
    target_link_libraries(EpisodeTelemetryStoreTests PRIVATE sqlite_amalgamation)
    target_compile_definitions(EpisodeTelemetryStoreTests PRIVATE UNICODE _UNICODE NOMINMAX)
    target_link_libraries(EpisodeTelemetryStoreTests PRIVATE Bcrypt Psapi Pdh Dwmapi User32)
    add_test(NAME EpisodeTelemetryStoreTests COMMAND EpisodeTelemetryStoreTests)
    add_executable(ResourceOrchestratorTests
        tests/ResourceOrchestratorTests.cpp
        src/ActionVerification.cpp
        src/ResourceOrchestrator.cpp
    )
    target_link_libraries(ResourceOrchestratorTests PRIVATE sqlite_amalgamation)
    target_compile_definitions(ResourceOrchestratorTests PRIVATE UNICODE _UNICODE NOMINMAX)
    target_link_libraries(ResourceOrchestratorTests PRIVATE Psapi User32)
    add_test(NAME ResourceOrchestratorTests COMMAND ResourceOrchestratorTests)

    add_executable(ActionVerificationTests
        tests/ActionVerificationTests.cpp
        src/ActionVerification.cpp
        src/ResourceOrchestrator.cpp
    )
    target_link_libraries(ActionVerificationTests PRIVATE sqlite_amalgamation)
    target_compile_definitions(ActionVerificationTests PRIVATE UNICODE _UNICODE NOMINMAX)
    target_link_libraries(ActionVerificationTests PRIVATE Psapi User32)
    add_test(NAME ActionVerificationTests COMMAND ActionVerificationTests)
    add_executable(PerformanceIntelligenceTests
        tests/PerformanceIntelligenceTests.cpp
        src/PerformanceIntelligence.cpp
    )
    target_link_libraries(PerformanceIntelligenceTests PRIVATE sqlite_amalgamation)
    target_compile_definitions(PerformanceIntelligenceTests PRIVATE UNICODE _UNICODE NOMINMAX)
    target_link_libraries(PerformanceIntelligenceTests PRIVATE Psapi Pdh Dwmapi User32)
    add_test(NAME PerformanceIntelligenceTests COMMAND PerformanceIntelligenceTests)
    add_executable(ImpactLearningTests
        tests/ImpactLearningTests.cpp
        src/ImpactLearning.cpp
        src/ActionVerification.cpp
        src/ResourceOrchestrator.cpp
        src/PerformanceIntelligence.cpp
    )
    target_link_libraries(ImpactLearningTests PRIVATE sqlite_amalgamation)
    target_compile_definitions(ImpactLearningTests PRIVATE UNICODE _UNICODE NOMINMAX)
    target_link_libraries(ImpactLearningTests PRIVATE Bcrypt Psapi Pdh Dwmapi User32)
    add_test(NAME ImpactLearningTests COMMAND ImpactLearningTests)
    add_executable(SafeOnlinePolicyTests
        tests/SafeOnlinePolicyTests.cpp
        src/SafeOnlinePolicy.cpp
        src/ImpactLearning.cpp
        src/ActionVerification.cpp
        src/ResourceOrchestrator.cpp
        src/PerformanceIntelligence.cpp
        src/SafetyPolicy.cpp
        src/SecureActuation.cpp
        src/AutoHealPlanner.cpp
        src/HealingVerifier.cpp
    )
    target_link_libraries(SafeOnlinePolicyTests PRIVATE sqlite_amalgamation)
    target_compile_definitions(SafeOnlinePolicyTests PRIVATE UNICODE _UNICODE NOMINMAX)
    target_link_libraries(SafeOnlinePolicyTests PRIVATE Bcrypt Psapi Pdh Dwmapi User32)
    add_test(NAME SafeOnlinePolicyTests COMMAND SafeOnlinePolicyTests)
    add_executable(CooperativeIntegrationsTests
        tests/CooperativeIntegrationsTests.cpp
        src/CooperativeIntegrations.cpp
        src/PerformanceIntelligence.cpp
    )
    target_link_libraries(CooperativeIntegrationsTests PRIVATE sqlite_amalgamation)
    target_compile_definitions(CooperativeIntegrationsTests PRIVATE UNICODE _UNICODE NOMINMAX)
    target_link_libraries(CooperativeIntegrationsTests PRIVATE Bits Ole32 Psapi Pdh Dwmapi User32)
    add_test(NAME CooperativeIntegrationsTests COMMAND CooperativeIntegrationsTests)
    add_executable(BrowserIntegrationBridgeTests
        tests/BrowserIntegrationBridgeTests.cpp
        src/BrowserIntegrationBridge.cpp
        src/CooperativeIntegrations.cpp
        src/PerformanceIntelligence.cpp
    )
    target_link_libraries(BrowserIntegrationBridgeTests PRIVATE sqlite_amalgamation)
    target_compile_definitions(BrowserIntegrationBridgeTests PRIVATE UNICODE _UNICODE NOMINMAX)
    target_link_libraries(BrowserIntegrationBridgeTests PRIVATE Bits Ole32 Psapi Pdh Dwmapi User32)
    add_test(NAME BrowserIntegrationBridgeTests COMMAND BrowserIntegrationBridgeTests)
    add_executable(ChaosRecoveryTests
        tests/ChaosRecoveryTests.cpp
        src/AppConfig.cpp
        src/ActionVerification.cpp
        src/ResourceOrchestrator.cpp
        src/DatabaseMigrations.cpp
    )
    target_link_libraries(ChaosRecoveryTests PRIVATE sqlite_amalgamation)
    target_compile_definitions(ChaosRecoveryTests PRIVATE UNICODE _UNICODE NOMINMAX)
    target_link_libraries(ChaosRecoveryTests PRIVATE Psapi User32)
    add_test(NAME ChaosRecoveryTests COMMAND ChaosRecoveryTests)
    add_executable(ActuatorPipeServerTests
        tests/ActuatorPipeServerTests.cpp
        src/ActuatorPipeServer.cpp
    )
    target_compile_definitions(ActuatorPipeServerTests PRIVATE UNICODE _UNICODE NOMINMAX)
    target_link_libraries(ActuatorPipeServerTests PRIVATE Advapi32)
    add_test(NAME ActuatorPipeServerTests COMMAND ActuatorPipeServerTests)
    set_tests_properties(ActuatorPipeServerTests PROPERTIES TIMEOUT 90)
endif()

if(MSVC)
    set(PROJECT_WARNING_TARGETS
        PredictiveAutoHeal
        PredictiveAutoHealBrowserHost
        StageAutopilotTests
        RuntimeFoundationTests
        AdaptiveSamplingTests
        ResourceOrchestratorTests
        ActionVerificationTests
        PerformanceIntelligenceTests
        ImpactLearningTests
        SafeOnlinePolicyTests
        CooperativeIntegrationsTests
        BrowserIntegrationBridgeTests
    )
    foreach(WARNING_TARGET IN LISTS PROJECT_WARNING_TARGETS)
        if(TARGET ${WARNING_TARGET})
            target_compile_options(${WARNING_TARGET} PRIVATE /W4 /permissive- /Zc:__cplusplus /FS)
        endif()
    endforeach()
endif()
