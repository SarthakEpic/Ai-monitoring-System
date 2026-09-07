#include "ActuatorPipeServer.h"

#include <sddl.h>

namespace {
constexpr DWORD kMaximumMessageBytes = 2048;
constexpr DWORD kConnectTimeoutMs = 1000;
constexpr DWORD kRequestTimeoutMs = 5000;
constexpr DWORD kLoopIdleMs = 250;

// Returns true only when the overlapped operation completed within the
// remaining budget. On timeout the pending I/O is cancelled and drained so
// the OVERLAPPED is safe to release before the handle is closed.
bool WaitOverlapped(HANDLE pipe, OVERLAPPED& overlapped, DWORD timeoutMs) {
    if (WaitForSingleObject(overlapped.hEvent, timeoutMs) == WAIT_OBJECT_0) {
        return true;
    }
    CancelIoEx(pipe, &overlapped);
    WaitForSingleObject(overlapped.hEvent, 1000);
    return false;
}

DWORD RemainingMs(unsigned long long deadlineTick) {
    const unsigned long long now = GetTickCount64();
    return now >= deadlineTick ? 0 : static_cast<DWORD>(deadlineTick - now);
}

// A byte-mode pipe completes ReadFile as soon as ANY bytes arrive, so the
// exact transfer loops over partial chunks. The whole request shares one
// absolute deadline, so a slow-trickle client cannot extend it forever.
bool ReadExactly(HANDLE pipe, void* buffer, DWORD length, HANDLE event, unsigned long long deadlineTick) {
    char* cursor = static_cast<char*>(buffer);
    DWORD remaining = length;
    while (remaining > 0) {
        const DWORD budget = RemainingMs(deadlineTick);
        if (budget == 0) return false;
        ResetEvent(event);
        OVERLAPPED overlapped{};
        overlapped.hEvent = event;
        if (!ReadFile(pipe, cursor, remaining, nullptr, &overlapped)) {
            if (GetLastError() != ERROR_IO_PENDING) return false;
            if (!WaitOverlapped(pipe, overlapped, budget)) return false;
        }
        DWORD read = 0;
        if (!GetOverlappedResult(pipe, &overlapped, &read, FALSE) || read == 0) {
            return false;
        }
        cursor += read;
        remaining -= read;
    }
    return true;
}

bool WriteExactly(HANDLE pipe, const void* buffer, DWORD length, HANDLE event, unsigned long long deadlineTick) {
    const char* cursor = static_cast<const char*>(buffer);
    DWORD remaining = length;
    while (remaining > 0) {
        const DWORD budget = RemainingMs(deadlineTick);
        if (budget == 0) return false;
        ResetEvent(event);
        OVERLAPPED overlapped{};
        overlapped.hEvent = event;
        if (!WriteFile(pipe, cursor, remaining, nullptr, &overlapped)) {
            if (GetLastError() != ERROR_IO_PENDING) return false;
            if (!WaitOverlapped(pipe, overlapped, budget)) return false;
        }
        DWORD written = 0;
        if (!GetOverlappedResult(pipe, &overlapped, &written, FALSE) || written == 0) {
            return false;
        }
        cursor += written;
        remaining -= written;
    }
    return true;
}
}  // namespace

ActuatorPipeServer::ActuatorPipeServer(std::wstring pipeName, RequestHandler handler)
    : pipeName_(std::move(pipeName)), handler_(std::move(handler)) {}

ActuatorPipeServer::~ActuatorPipeServer() {
    Stop();
}

bool ActuatorPipeServer::Start(std::string& error) {
    if (running_.load()) {
        return true;
    }
    // SYSTEM and LocalService own the server; local authenticated users may
    // only submit the bounded protocol. Remote pipe clients are rejected by
    // the creation flags.
    if (!ConvertStringSecurityDescriptorToSecurityDescriptorW(
            L"D:P(A;;GA;;;SY)(A;;GA;;;LS)(A;;GRGW;;;AU)", SDDL_REVISION_1,
            &securityDescriptor_, nullptr)) {
        error = "cannot build pipe security descriptor";
        return false;
    }
    running_.store(true);
    thread_ = std::thread(&ActuatorPipeServer::Loop, this);
    error.clear();
    return true;
}

void ActuatorPipeServer::Stop() {
    if (!running_.exchange(false)) {
        return;
    }
    // Cancel any pending I/O so the loop notices the shutdown quickly; the
    // loop thread owns and closes the handle.
    if (HANDLE active = activePipe_.load()) {
        CancelIoEx(active, nullptr);
    }
    if (thread_.joinable()) {
        thread_.join();
    }
    activePipe_.store(nullptr);
    if (securityDescriptor_) {
        LocalFree(securityDescriptor_);
        securityDescriptor_ = nullptr;
    }
}

void ActuatorPipeServer::Loop() {
    SECURITY_ATTRIBUTES security{};
    security.nLength = sizeof(security);
    security.lpSecurityDescriptor = securityDescriptor_;

    while (running_.load()) {
        HANDLE pipe = CreateNamedPipeW(
            pipeName_.c_str(),
            PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            1,
            kMaximumMessageBytes,
            kMaximumMessageBytes,
            0,
            &security);
        if (pipe == INVALID_HANDLE_VALUE) {
            Sleep(kLoopIdleMs);
            continue;
        }
        activePipe_.store(pipe);

        OVERLAPPED connect{};
        connect.hEvent = CreateEventW(nullptr, TRUE, FALSE, nullptr);
        if (!connect.hEvent) {
            CloseHandle(pipe);
            activePipe_.store(nullptr);
            continue;
        }

        const BOOL connected = ConnectNamedPipe(pipe, &connect);
        const DWORD connectError = connected ? ERROR_SUCCESS : GetLastError();
        bool haveClient = false;
        if (connectError == ERROR_IO_PENDING) {
            haveClient = WaitOverlapped(pipe, connect, kConnectTimeoutMs);
        } else if (connectError == ERROR_PIPE_CONNECTED) {
            haveClient = true;
        }

        if (!running_.load()) {
            CloseHandle(connect.hEvent);
            DisconnectNamedPipe(pipe);
            CloseHandle(pipe);
            break;
        }

        if (haveClient) {
            if (HandleClient(pipe)) {
                ++servedRequests_;
            } else {
                ++abandonedClients_;
            }
        }

        CloseHandle(connect.hEvent);
        FlushFileBuffers(pipe);
        DisconnectNamedPipe(pipe);
        CloseHandle(pipe);
        activePipe_.store(nullptr);
    }
}

bool ActuatorPipeServer::HandleClient(HANDLE pipe) {
    HANDLE event = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    if (!event) {
        return false;
    }
    const unsigned long long deadlineTick = GetTickCount64() + kRequestTimeoutMs;

    DWORD length = 0;
    bool requestValid = ReadExactly(pipe, &length, sizeof(length), event, deadlineTick) &&
        length > 0 && length <= kMaximumMessageBytes;
    std::string response;
    if (requestValid) {
        std::string payload(length, '\0');
        requestValid = ReadExactly(pipe, payload.data(), length, event, deadlineTick);
        if (requestValid) {
            response = handler_(payload);
        }
    } else {
        response = "REJECT:malformed_framing";
    }

    if (!response.empty()) {
        const DWORD responseLength = static_cast<DWORD>(response.size());
        // Best effort: a client that walked away after sending garbage simply
        // gets an abandoned write, never a blocked server.
        WriteExactly(pipe, &responseLength, sizeof(responseLength), event, deadlineTick);
        WriteExactly(pipe, response.data(), responseLength, event, deadlineTick);
    }

    CloseHandle(event);
    return requestValid;
}
