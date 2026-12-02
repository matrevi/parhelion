import Foundation

extension OpsRepository {
    func fetchCANNLabStatus(includeQuota: Bool = true) async throws -> CANNLabStatusResponse {
        var args = ["cannlab", "status", "--json"]
        if !includeQuota {
            args.append("--no-quota")
        }
        return try await decodeCLI(args, timeout: 25.0)
    }

    func fetchCANNLabPolls() async throws -> [CANNLabPollJob] {
        struct Response: SnakeCaseResponse { let polls: [CANNLabPollJob] }
        let response: Response = try await decodeCLI(["cannlab", "poll", "list", "--json"], timeout: 3.0)
        return response.polls
    }

    func addCANNLabAccount(id: String, label: String) async throws -> [String: Any] {
        var args = ["cannlab", "account", "add", "--json"]
        if !id.trimmingCharacters(in: .whitespaces).isEmpty {
            args += ["--id", id.trimmingCharacters(in: .whitespaces)]
        }
        if !label.trimmingCharacters(in: .whitespaces).isEmpty {
            args += ["--label", label.trimmingCharacters(in: .whitespaces)]
        }
        return try await executeJSONObject(args, timeout: 15.0)
    }

    func removeCANNLabAccount(id: String) async throws -> [String: Any] {
        try await executeJSONObject(["cannlab", "account", "remove", id, "--json"], timeout: 15.0)
    }

    func logoutCANNLabAccount(id: String) async throws -> [String: Any] {
        try await executeJSONObject(["cannlab", "account", "logout", id, "--json"], timeout: 15.0)
    }

    func startCANNLabLogin(accountId: String, manual: Bool, noBrowser: Bool, port: Int = 3000) async throws -> [String: Any] {
        var args = ["cannlab", "account", "login", accountId, "--port", "\(port)", "--json"]
        if manual { args.append("--manual") }
        if noBrowser { args.append("--no-browser") }
        return try await executeJSONObject(args, timeout: 15.0)
    }

    func completeCANNLabManualLogin(accountId: String, callbackUrl: String) async throws -> [String: Any] {
        try await executeJSONObject(
            ["cannlab", "account", "login", accountId, "--callback-url", callbackUrl, "--json"],
            timeout: 20.0
        )
    }

    func pollCANNLabLoginState(accountId: String) async throws -> [String: Any] {
        try await executeJSONObject(["cannlab", "account", "login", accountId, "--status-only", "--json"], timeout: 10.0)
    }

    func setCANNLabWebToken(accountId: String, token: String) async throws -> [String: Any] {
        try await executeJSONObject(
            ["cannlab", "account", "web-token", accountId, "--stdin", "--json"],
            stdinString: token,
            timeout: 15.0
        )
    }

    func importCANNLabCredentialsZip(accountId: String, zipPath: String) async throws -> [String: Any] {
        try await executeJSONObject(["cannlab", "account", "import-zip", accountId, zipPath, "--json"], timeout: 20.0)
    }

    func startCANNLabEnvironments(accountId: String, envIds: [String], wait: Bool = true) async throws -> [String: Any] {
        var args = ["cannlab", "env", "start", "--account", accountId, "--json"]
        if !wait { args.append("--no-wait") }
        args.append(contentsOf: envIds)
        return try await executeJSONObject(args, timeout: wait ? 340.0 : 30.0)
    }

    func stopCANNLabEnvironments(accountId: String, envIds: [String], wait: Bool = true) async throws -> [String: Any] {
        var args = ["cannlab", "env", "stop", "--account", accountId, "--json"]
        if !wait { args.append("--no-wait") }
        args.append(contentsOf: envIds)
        return try await executeJSONObject(args, timeout: wait ? 200.0 : 30.0)
    }

    func recoverCANNLabEnvironment(accountId: String, envId: String) async throws -> [String: Any] {
        try await executeJSONObject(["cannlab", "env", "recover", envId, "--account", accountId, "--json"], timeout: 380.0)
    }

    func connectCANNLabEnvironment(
        accountId: String,
        envId: String,
        alias: String = "",
        localPort: Int = 0,
        activate: Bool = false,
        pool: Bool = false,
        cpuPool: Bool = false,
        forceNpuBind: Bool = false,
        startIfStopped: Bool = false
    ) async throws -> [String: Any] {
        var args = ["cannlab", "connect", envId, "--account", accountId, "--json"]
        if !alias.isEmpty { args += ["--alias", alias] }
        if localPort > 0 { args += ["--local-port", "\(localPort)"] }
        if activate { args.append("--activate") }
        if pool { args.append("--pool") }
        if cpuPool { args.append("--cpu-pool") }
        if forceNpuBind { args.append("--force-npu-bind") }
        if startIfStopped { args.append("--start") }
        return try await executeJSONObject(args, timeout: startIfStopped ? 340.0 : 35.0)
    }

    func disconnectCANNLabEnvironment(accountId: String, envId: String) async throws -> [String: Any] {
        try await executeJSONObject(["cannlab", "disconnect", envId, "--account", accountId, "--json"], timeout: 20.0)
    }

    func startCANNLabPoll(
        accountId: String,
        envId: String,
        envName: String,
        intervalSec: Int,
        maxAttempts: Int,
        timeoutSec: Int,
        autoConnect: Bool,
        alias: String,
        localPort: Int,
        activate: Bool,
        pool: Bool,
        cpuPool: Bool = false,
        forceNpuBind: Bool = false
    ) async throws -> [String: Any] {
        var args = [
            "cannlab", "poll", "start", envId,
            "--account", accountId,
            "--env-name", envName,
            "--interval", "\(intervalSec)",
            "--max-attempts", "\(maxAttempts)",
            "--timeout", "\(timeoutSec)",
            "--background",
            "--json",
        ]
        if !autoConnect { args.append("--no-connect") }
        if !alias.isEmpty { args += ["--alias", alias] }
        if localPort > 0 { args += ["--local-port", "\(localPort)"] }
        if activate { args.append("--activate") }
        if pool { args.append("--pool") }
        if cpuPool { args.append("--cpu-pool") }
        if forceNpuBind { args.append("--force-npu-bind") }
        return try await executeJSONObject(args, timeout: 20.0)
    }

    func stopCANNLabPoll(jobId: String) async throws -> [String: Any] {
        try await executeJSONObject(["cannlab", "poll", "stop", jobId, "--json"], timeout: 15.0)
    }

    private func executeJSONObject(
        _ args: [String],
        stdinString: String? = nil,
        timeout: TimeInterval = 20.0
    ) async throws -> [String: Any] {
        let client = ProcessClient()
        let data = try await client.execute(args, stdinString: stdinString, timeout: timeout, allowNonZeroExit: true)
        if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            return obj
        }
        let txt = String(data: data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return ["ok": false, "error": txt.isEmpty ? "Invalid CLI response" : txt]
    }
}
