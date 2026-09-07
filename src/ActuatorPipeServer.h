#pragma once

#include <windows.h>

#include <atomic>
#include <functional>
#include <string>
#include <thread>

// Framing and deadline layer for the actuator's named-pipe protocol.
//
// One client is served at a time. Every blocking wait is bounded: a stalled or
// half-open local client can delay a single request by at most the I/O
// deadline, but it can never wedge the server or prevent a clean stop. The
// wire format (32-bit little-endian length prefix followed by the payload,
// maximum 2048 bytes) is unchanged from the original service.

class ActuatorPipeServer {
public:
    using RequestHandler = std::function<std::string(const std::string&)>;

    ActuatorPipeServer(std::wstring pipeName, RequestHandler handler);
    ~ActuatorPipeServer();

    ActuatorPipeServer(const ActuatorPipeServer&) = delete;
    ActuatorPipeServer& operator=(const ActuatorPipeServer&) = delete;

    bool Start(std::string& error);
    void Stop();

    unsigned long ServedRequests() const { return servedRequests_.load(); }
    unsigned long AbandonedClients() const { return abandonedClients_.load(); }

private:
    void Loop();
    bool HandleClient(HANDLE pipe);

    std::wstring pipeName_;
    RequestHandler handler_;
    PSECURITY_DESCRIPTOR securityDescriptor_ = nullptr;
    std::atomic_bool running_{false};
    std::thread thread_;
    std::atomic<HANDLE> activePipe_{nullptr};
    std::atomic_ulong servedRequests_{0};
    std::atomic_ulong abandonedClients_{0};
};
