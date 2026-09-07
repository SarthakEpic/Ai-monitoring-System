// Pipe-layer tests for the actuator server. The guarantees under test:
//   1. A well-formed framed request is answered.
//   2. A stalled or half-open client delays at most one bounded request, then
//      the server recovers and serves the next client. The original blocking
//      implementation could be wedged forever by any local process.
//   3. Oversized or malformed framing is rejected without dropping the server.
//   4. Stop() completes promptly even while the server waits for clients.

#include "ActuatorPipeServer.h"

#include <windows.h>

#include <chrono>
#include <cstdint>
#include <iostream>
#include <stdexcept>
#include <string>

using namespace std;

namespace {

void Require(bool condition, const string& message) {
    if (!condition) throw runtime_error(message);
}

wstring PipeName() {
    return L"\\\\.\\pipe\\Aegis99PipeTest" + to_wstring(GetCurrentProcessId());
}

HANDLE Connect() {
    for (int attempt = 0; attempt < 200; ++attempt) {
        HANDLE pipe = CreateFileW(
            PipeName().c_str(), GENERIC_READ | GENERIC_WRITE, 0, nullptr,
            OPEN_EXISTING, 0, nullptr);
        if (pipe != INVALID_HANDLE_VALUE) {
            return pipe;
        }
        const DWORD error = GetLastError();
        Require(error == ERROR_PIPE_BUSY || error == ERROR_FILE_NOT_FOUND,
                "unexpected pipe connect error " + to_string(error));
        Sleep(50);
    }
    throw runtime_error("could not connect to the test pipe");
}

void WriteAll(HANDLE pipe, const void* data, DWORD size) {
    DWORD written = 0;
    Require(WriteFile(pipe, data, size, &written, nullptr) && written == size,
            "client write failed");
}

void ReadAll(HANDLE pipe, void* data, DWORD size) {
    DWORD read = 0;
    Require(ReadFile(pipe, data, size, &read, nullptr) && read == size,
            "client read failed");
}

string Exchange(HANDLE pipe, const string& payload) {
    const DWORD length = static_cast<DWORD>(payload.size());
    WriteAll(pipe, &length, sizeof(length));
    WriteAll(pipe, payload.data(), length);
    DWORD responseLength = 0;
    ReadAll(pipe, &responseLength, sizeof(responseLength));
    Require(responseLength > 0 && responseLength <= 2048,
            "response length out of range: " + to_string(responseLength));
    string response(responseLength, '\0');
    ReadAll(pipe, response.data(), responseLength);
    return response;
}

void VerifyEchoRoundTrip(ActuatorPipeServer& server) {
    HANDLE pipe = Connect();
    const string response = Exchange(pipe, "ping");
    CloseHandle(pipe);
    Require(response == "echo:ping", "unexpected echo response: " + response);
    Require(server.ServedRequests() >= 1, "server did not count the served request");
}

// A client that connects and then goes silent mid-request must not wedge the
// server: within a bounded time the server abandons it and serves the next
// client. The original blocking implementation could be stalled forever.
void VerifyStalledClientDoesNotWedgeServer(ActuatorPipeServer& server) {
    HANDLE stalled = Connect();
    const DWORD partialLength = 0;
    WriteAll(stalled, &partialLength, 2);  // half of a 4-byte length prefix

    const unsigned long long startedMs = GetTickCount64();
    HANDLE client = INVALID_HANDLE_VALUE;
    while (GetTickCount64() - startedMs < 16000) {
        client = CreateFileW(PipeName().c_str(), GENERIC_READ | GENERIC_WRITE, 0,
                             nullptr, OPEN_EXISTING, 0, nullptr);
        if (client != INVALID_HANDLE_VALUE) break;
        Sleep(100);
    }
    Require(client != INVALID_HANDLE_VALUE,
            "server never recovered from the stalled client");
    const unsigned long long elapsedMs = GetTickCount64() - startedMs;
    Require(elapsedMs < 16000, "recovery took too long: " + to_string(elapsedMs));

    const string response = Exchange(client, "after-stall");
    CloseHandle(client);
    Require(response == "echo:after-stall",
            "unexpected response after stall: " + response);
    Require(server.AbandonedClients() >= 1,
            "stalled client was not counted as abandoned");
    CloseHandle(stalled);  // still held open on purpose during recovery
}

void VerifyOversizedFramingIsRejected(ActuatorPipeServer& server) {
    HANDLE pipe = Connect();
    const DWORD oversized = 2049;
    WriteAll(pipe, &oversized, sizeof(oversized));
    DWORD responseLength = 0;
    ReadAll(pipe, &responseLength, sizeof(responseLength));
    string response(responseLength, '\0');
    ReadAll(pipe, response.data(), responseLength);
    Require(response.rfind("REJECT:", 0) == 0,
            "oversized framing was not rejected: " + response);
    CloseHandle(pipe);
    VerifyEchoRoundTrip(server);
}

}  // namespace

int main() {
    try {
        ActuatorPipeServer server(PipeName(), [](const string& payload) {
            return "echo:" + payload;
        });
        string error;
        Require(server.Start(error), "server failed to start: " + error);

        VerifyEchoRoundTrip(server);
        VerifyOversizedFramingIsRejected(server);
        VerifyStalledClientDoesNotWedgeServer(server);

        const unsigned long long stopStartedMs = GetTickCount64();
        server.Stop();
        const unsigned long long stopElapsedMs = GetTickCount64() - stopStartedMs;
        Require(stopElapsedMs < 5000,
                "stop took too long: " + to_string(stopElapsedMs));

        cout << "ActuatorPipeServerTests passed\n";
        return 0;
    } catch (const exception& ex) {
        cerr << "ActuatorPipeServerTests failed: " << ex.what() << '\n';
        return 1;
    }
}
