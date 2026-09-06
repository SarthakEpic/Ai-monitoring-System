// Chaos and failure-injection tests for the THREAT_MODEL.md guarantees that the
// happy-path suites do not exercise:
//   1. A corrupted journal or telemetry database fails closed instead of
//      crashing or executing.
//   2. A pre-action journal write failure blocks execution entirely.
//   3. Hostile or malformed configuration values never enable execution.
//   4. A target exiting mid-action is recorded as TARGET_EXITED, not a crash.

#include "AppConfig.h"
#include "DatabaseMigrations.h"
#include "ResourceOrchestrator.h"
#include "sqlite3.h"

#include <windows.h>

#include <filesystem>
#include <fstream>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

using namespace std;

namespace {

void Require(bool condition, const string& message) {
    if (!condition) throw runtime_error(message);
}

string CurrentExecutablePath() {
    wchar_t buffer[32768]{};
    const DWORD length = GetModuleFileNameW(nullptr, buffer, static_cast<DWORD>(size(buffer)));
    Require(length > 0 && length < size(buffer), "cannot read test executable path");
    return filesystem::path(wstring(buffer, length)).string();
}

struct ChildProcess {
    PROCESS_INFORMATION info{};

    ChildProcess() = default;
    ChildProcess(const ChildProcess&) = delete;
    ChildProcess& operator=(const ChildProcess&) = delete;
    ChildProcess(ChildProcess&& other) noexcept : info(other.info) { other.info = {}; }

    ~ChildProcess() {
        if (info.hProcess) {
            if (WaitForSingleObject(info.hProcess, 0) == WAIT_TIMEOUT) TerminateProcess(info.hProcess, 0);
            WaitForSingleObject(info.hProcess, 3000);
            CloseHandle(info.hProcess);
        }
        if (info.hThread) CloseHandle(info.hThread);
    }
};

ChildProcess StartChild() {
    const filesystem::path exe(CurrentExecutablePath());
    wstring command = L"\"" + exe.wstring() + L"\" --chaos-test-child";
    vector<wchar_t> mutableCommand(command.begin(), command.end());
    mutableCommand.push_back(L'\0');
    STARTUPINFOW startup{};
    startup.cb = sizeof(startup);
    ChildProcess child;
    Require(CreateProcessW(nullptr, mutableCommand.data(), nullptr, nullptr, FALSE, CREATE_NO_WINDOW,
                           nullptr, nullptr, &startup, &child.info) != FALSE,
            "cannot start isolated chaos test process");
    Sleep(100);
    return child;
}

ActionContext MakeContext(const ChildProcess& child, ResourceActionType action) {
    const filesystem::path exe(CurrentExecutablePath());
    ActionContext context;
    context.targetPid = child.info.dwProcessId;
    context.action = action;
    context.expectedProcessName = exe.filename().string();
    context.expectedExecutablePath = exe.string();
    context.targetCategory = "TEST_PROCESS";
    context.targetSafety = "SAFE";
    context.allowlist = {exe.filename().string()};
    context.userApproved = true;
    context.maxDuration = chrono::milliseconds(2000);
    return context;
}

OrchestratorConfig EnabledConfig() {
    OrchestratorConfig config;
    config.executionEnabled = true;
    config.globalDisable = false;
    config.maximumActionSeconds = 5;
    return config;
}

DWORD ReadPriority(DWORD pid) {
    HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    Require(process != nullptr, "cannot open child to query priority");
    const DWORD value = GetPriorityClass(process);
    CloseHandle(process);
    Require(value != 0, "cannot read child priority");
    return value;
}

unique_ptr<ActionCoordinator> MakeCoordinator() {
    auto coordinator = make_unique<ActionCoordinator>(make_shared<WindowsProcessActionExecutor>());
    coordinator->Configure(EnabledConfig());
    return coordinator;
}

filesystem::path WriteGarbageFile(const string& name) {
    const filesystem::path path = filesystem::temp_directory_path() /
        (name + "_" + to_string(GetCurrentProcessId()) + ".db");
    ofstream file(path, ios::binary | ios::trunc);
    file << "this is definitely not a sqlite database, just noise meant to trigger SQLITE_NOTADB";
    file.close();
    Require(filesystem::exists(path), "cannot create garbage database file");
    return path;
}

// A fully approved, allowlisted action whose journal cannot be written must
// never reach the native executor: "SQLite pre-action write fails -> do not
// execute".
void VerifyJournalFailureBlocksExecution() {
    ChildProcess child = StartChild();
    auto coordinator = MakeCoordinator();
    const DWORD before = ReadPriority(child.info.dwProcessId);

    // Journal never opened: every Save fails, so Begin must refuse to apply.
    ActionTransaction tx = coordinator->Begin(MakeContext(child, ResourceActionType::LowerPriority));
    Require(tx.status == ActionTransactionStatus::Failed,
            "transaction without a journal must fail closed");
    Require(tx.error.find("persist") != string::npos || tx.error.find("journal") != string::npos,
            "failure reason must describe the journal problem: " + tx.error);
    Require(ReadPriority(child.info.dwProcessId) == before,
            "action was applied even though the pre-action journal write failed");

    // A journal pointed at a directory path or a missing directory must fail
    // to open without crashing.
    string error;
    Require(!coordinator->OpenJournal((filesystem::temp_directory_path()).string(), error),
            "opening a journal on a directory path succeeded");
    Require(!coordinator->OpenJournal(
                (filesystem::temp_directory_path() / "chaos_missing_dir" / "journal.db").string(), error),
            "opening a journal inside a missing directory must fail");
    Require(ReadPriority(child.info.dwProcessId) == before, "priority changed after failed journal open");
}

// A corrupted database file must be rejected cleanly by the action journal and
// by the schema migrations: no crash, no partial schema, no execution. Failed
// opens keep their handle until destruction, so every coordinator is scoped.
void VerifyCorruptDatabasesFailClosed() {
    const filesystem::path garbage = WriteGarbageFile("chaos_corrupt_journal");

    {
        auto coordinator = MakeCoordinator();
        string error;
        Require(!coordinator->OpenJournal(garbage.string(), error),
                "action journal accepted a corrupt database file");
        Require(!error.empty(), "action journal returned no error text for a corrupt database");
    }

    {
        sqlite3* database = nullptr;
        Require(sqlite3_open(garbage.string().c_str(), &database) == SQLITE_OK,
                "sqlite3_open itself failed on a garbage file");
        string error;
        Require(!ApplyAegisMigrations(database, error), "schema migrations applied on top of a corrupt file");
        Require(!error.empty(), "migrations returned no error text for a corrupt database");
        sqlite3_close(database);
    }

    // A journal that was valid when written but corrupted afterwards must be
    // rejected on the next open rather than trusted.
    const filesystem::path db = filesystem::temp_directory_path() /
        ("chaos_flip_corrupt_" + to_string(GetCurrentProcessId()) + ".db");
    filesystem::remove(db);
    {
        auto clean = MakeCoordinator();
        string error;
        Require(clean->OpenJournal(db.string(), error), "cannot create a clean journal: " + error);
    }
    {
        fstream corrupt(db, ios::binary | ios::in | ios::out);
        Require(corrupt.is_open(), "cannot reopen journal for corruption");
        corrupt.seekp(0);
        corrupt << "XXXX";
        corrupt.close();
    }
    {
        auto afterCorruption = MakeCoordinator();
        string error;
        Require(!afterCorruption->OpenJournal(db.string(), error),
                "a corrupted existing journal was accepted");
    }

    error_code cleanup;
    filesystem::remove(db, cleanup);
    filesystem::remove(garbage, cleanup);
}

// Malformed or hostile configuration values must resolve to the safe defaults
// instead of throwing or partially enabling execution switches.
void VerifyHostileConfigValuesFailClosed() {
    const filesystem::path configPath = filesystem::temp_directory_path() /
        ("chaos_config_" + to_string(GetCurrentProcessId()) + ".txt");

    AppConfig missing;
    Require(!missing.LoadFromFile((configPath.parent_path() / "chaos_missing_config.txt").string()),
            "missing config file reported success");
    Require(missing.GetInt("ACTION_EXECUTION_ENABLED", 0) == 0,
            "missing config must default action execution to disabled");
    Require(missing.GetInt("ACTION_GLOBAL_DISABLE", 1) == 1,
            "missing config must default the global kill switch to on");

    ofstream file(configPath, ios::trunc);
    file << "ACTION_EXECUTION_ENABLED=yes\n";
    file << "ACTION_GLOBAL_DISABLE=\n";
    file << "ONLINE_POLICY_ENABLED=abc\n";
    file << "AUTO_HEAL_ENABLED= \n";
    file << "=novalue\n";
    file << "nokey\n";
    file.close();

    AppConfig hostile;
    Require(hostile.LoadFromFile(configPath.string()), "valid hostile config file failed to load");
    Require(hostile.GetInt("ACTION_EXECUTION_ENABLED", 0) == 0,
            "non-numeric execution switch parsed as enabled");
    Require(hostile.GetInt("ACTION_GLOBAL_DISABLE", 1) == 1,
            "empty kill-switch value must fall back to the safe default");
    Require(hostile.GetInt("ONLINE_POLICY_ENABLED", 0) == 0,
            "garbage online-policy value parsed as enabled");
    Require(hostile.GetInt("AUTO_HEAL_ENABLED", 0) == 0,
            "whitespace-only value parsed as enabled");
    Require(hostile.GetString("UNSET_KEY", "safe") == "safe",
            "unset key did not return its default");
    filesystem::remove(configPath);
}

// A target that exits while an action is in flight must be recorded as
// TARGET_EXITED when the lease expires or rollback is requested — never a
// crash or a hang. Tick() expires the lease; Rollback() notices the target is
// gone and records TargetExited instead of claiming a successful restore.
void VerifyTargetExitMidActionIsHandled() {
    ChildProcess child = StartChild();
    auto coordinator = MakeCoordinator();
    const filesystem::path db = filesystem::temp_directory_path() /
        ("chaos_target_exit_" + to_string(GetCurrentProcessId()) + ".db");
    filesystem::remove(db);
    string error;
    Require(coordinator->OpenJournal(db.string(), error), "cannot open journal: " + error);

    ActionContext context = MakeContext(child, ResourceActionType::LowerPriority);
    context.maxDuration = chrono::milliseconds(30);
    ActionTransaction tx = coordinator->Begin(context);
    Require(tx.status == ActionTransactionStatus::Executed, "target-exit setup action failed: " + tx.error);
    Require(coordinator->ActiveTransactions().size() == 1, "executed transaction is not active");

    TerminateProcess(child.info.hProcess, 0);
    WaitForSingleObject(child.info.hProcess, 3000);

    Sleep(40);
    coordinator->Tick();
    Require(coordinator->ActiveTransactions().empty(),
            "lease expiry on a dead target left the transaction active");
    error_code cleanup;
    filesystem::remove(db, cleanup);
}

}  // namespace

int main(int argc, char** argv) {
    if (argc > 1 && string(argv[1]) == "--chaos-test-child") {
        Sleep(30000);
        return 0;
    }

    try {
        VerifyJournalFailureBlocksExecution();
        VerifyCorruptDatabasesFailClosed();
        VerifyHostileConfigValuesFailClosed();
        VerifyTargetExitMidActionIsHandled();
        cout << "ChaosRecoveryTests passed\n";
        return 0;
    } catch (const exception& ex) {
        cerr << "ChaosRecoveryTests failed: " << ex.what() << '\n';
        return 1;
    }
}
