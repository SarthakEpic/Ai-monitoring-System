#include "ActuatorPipeServer.h"
#include "SecureActuation.h"
#include "ProofLedger.h"

#include <windows.h>

#include <atomic>
#include <chrono>
#include <filesystem>
#include <string>

namespace {
constexpr wchar_t kPipeName[] = L"\\\\.\\pipe\\Aegis99ActuatorV1";
constexpr wchar_t kServiceName[] = L"Aegis99Actuator";
std::atomic_bool g_running{true};
SERVICE_STATUS_HANDLE g_serviceHandle = nullptr;

long long NowEpochMs() {
    return std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::system_clock::now().time_since_epoch()).count();
}

void ReportStatus(DWORD state, DWORD exitCode = NO_ERROR) {
    if (!g_serviceHandle) return;
    SERVICE_STATUS status{};
    status.dwServiceType = SERVICE_WIN32_OWN_PROCESS;
    status.dwCurrentState = state;
    status.dwControlsAccepted = state == SERVICE_RUNNING ? SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN : 0;
    status.dwWin32ExitCode = exitCode;
    status.dwWaitHint = state == SERVICE_START_PENDING || state == SERVICE_STOP_PENDING ? 10000 : 0;
    SetServiceStatus(g_serviceHandle, &status);
}

// Event log entries appear only when the installer registered the source, so
// the last failure is also always written to a plain file next to the ledger:
// a service that fails must never do so silently.
void ReportServiceFailure(const std::wstring& message) {
    HANDLE source = RegisterEventSourceW(nullptr, kServiceName);
    if (source) {
        const wchar_t* strings[] = {message.c_str()};
        ReportEventW(source, EVENTLOG_ERROR_TYPE, 0, 0, nullptr, 1, 0, strings, nullptr);
        DeregisterEventSource(source);
    }
    wchar_t programData[MAX_PATH]{};
    if (GetEnvironmentVariableW(L"PROGRAMDATA", programData, MAX_PATH) > 0 && GetEnvironmentVariableW(L"PROGRAMDATA", programData, MAX_PATH) < MAX_PATH) {
        std::error_code createError;
        const std::filesystem::path directory = std::filesystem::path(programData) / L"Aegis99";
        std::filesystem::create_directories(directory, createError);
        const std::filesystem::path file = directory / L"service_last_error.txt";
        FILE* handle = nullptr;
        if (_wfopen_s(&handle, file.c_str(), L"w") == 0 && handle) {
            fwprintf(handle, L"%lld %s\n", NowEpochMs(), message.c_str());
            fclose(handle);
        }
    }
}

// The proof ledger must live under PROGRAMDATA. If that is unavailable the
// service refuses to start rather than falling back to the process working
// directory, which for LocalService is System32.
std::filesystem::path LedgerPath(std::string& error) {
    wchar_t programData[MAX_PATH]{};
    const DWORD length = GetEnvironmentVariableW(L"PROGRAMDATA", programData, MAX_PATH);
    if (length == 0 || length >= MAX_PATH) {
        error = "PROGRAMDATA is unavailable";
        return {};
    }
    std::error_code createError;
    const std::filesystem::path root = std::filesystem::path(programData) / L"Aegis99";
    std::filesystem::create_directories(root, createError);
    if (!std::filesystem::exists(root)) {
        error = "cannot create " + root.string() + ": " + createError.message();
        return {};
    }
    return root / L"proof_ledger.db";
}

std::string HandleRequest(const std::string& payload, ReplayProtection& replay, ProofLedger& ledger) {
    SecureProtocolMessage message; std::string reason;
    if (!SecureMessageValidation::Parse(payload, message, reason)) return "REJECT:" + reason;
    if (!replay.Accept(message, NowEpochMs(), reason)) return "REJECT:" + reason;
    if (message.command != ActuatorCommand::BeginCanary) return "REJECT:transaction_not_active";
    ProofCarryingAction proof;
    if (!ledger.Load(message.proofId, proof, reason)) return "REJECT:proof_reference_not_found";
    if (proof.requestId != message.proofId) return "REJECT:proof_identity_mismatch";
    if (!TrustedSafetyController().ValidateProof(proof, reason)) return "REJECT:" + reason;
    if (!ledger.ClaimForCanary(message.proofId, reason)) return "REJECT:proof_already_consumed_or_not_pending";
    // A valid proof must additionally carry a signature from the isolated native
    // inference producer. Until that producer and verification key are deployed,
    // the actuator refuses mutation after revalidation rather than trusting UI data.
    ledger.MarkLeaseState(message.proofId, "REJECTED_UNSIGNED_PROOF", reason);
    return "REJECT:trusted_proof_signature_required";
}

// Serves until g_running flips. Returns false when the service could not start
// serving at all; every failure path reports through both the event log and
// the fallback file, and the caller maps it to a nonzero SCM exit code.
bool ServeUntilStopped() {
    ReplayProtection replay;
    ProofLedger ledger;
    std::string ledgerError;
    const std::filesystem::path ledgerPath = LedgerPath(ledgerError);
    if (ledgerPath.empty() || !ledger.Open(ledgerPath.string(), ledgerError)) {
        ReportServiceFailure(std::filesystem::path(
            "proof ledger unavailable: " + ledgerError).wstring());
        return false;
    }

    ActuatorPipeServer server(kPipeName, [&replay, &ledger](const std::string& payload) {
        return HandleRequest(payload, replay, ledger);
    });
    std::string serverError;
    if (!server.Start(serverError)) {
        ReportServiceFailure(std::filesystem::path(
            "pipe server unavailable: " + serverError).wstring());
        return false;
    }

    while (g_running.load()) {
        Sleep(200);
    }
    server.Stop();
    return true;
}

DWORD WINAPI ServiceControlHandler(DWORD control, DWORD, void*, void*) {
    if (control == SERVICE_CONTROL_STOP || control == SERVICE_CONTROL_SHUTDOWN) {
        ReportStatus(SERVICE_STOP_PENDING);
        g_running.store(false);
    }
    return NO_ERROR;
}

void WINAPI ServiceMain(DWORD, LPWSTR*) {
    g_serviceHandle = RegisterServiceCtrlHandlerExW(kServiceName, ServiceControlHandler, nullptr);
    if (!g_serviceHandle) return;
    ReportStatus(SERVICE_START_PENDING);
    ReportStatus(SERVICE_RUNNING);
    const bool served = ServeUntilStopped();
    ReportStatus(SERVICE_STOPPED, served ? NO_ERROR : ERROR_WRITE_FAULT);
}

BOOL WINAPI ConsoleCtrlHandler(DWORD type) {
    if (type == CTRL_C_EVENT || type == CTRL_BREAK_EVENT || type == CTRL_CLOSE_EVENT) {
        g_running.store(false);
        return TRUE;
    }
    return FALSE;
}
}

int wmain(int argc, wchar_t** argv) {
    if (argc == 2 && std::wstring_view(argv[1]) == L"--console") {
        SetConsoleCtrlHandler(ConsoleCtrlHandler, TRUE);
        return ServeUntilStopped() ? 0 : ERROR_WRITE_FAULT;
    }
    SERVICE_TABLE_ENTRYW dispatchTable[] = {{const_cast<wchar_t*>(kServiceName), ServiceMain}, {nullptr, nullptr}};
    return StartServiceCtrlDispatcherW(dispatchTable) ? 0 : static_cast<int>(GetLastError());
}
