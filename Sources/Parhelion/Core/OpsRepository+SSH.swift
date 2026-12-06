import Foundation

extension OpsRepository {
    func listSSHHosts() async throws -> SSHHostListResponse {
        try await decodeCLI(["ssh", "list"])
    }

    func selectSSHHost(_ alias: String) async throws {
        _ = try await client.execute(["ssh", "select", alias])
    }

    /// Adds or removes one device host of the pool; the primary always stays in it.
    func setDevicePool(alias: String, member: Bool) async throws {
        _ = try await client.execute(["ssh", "pool", member ? "--add" : "--remove", alias])
    }

    func setCpuPool(alias: String, member: Bool) async throws {
        _ = try await client.execute(["ssh", "pool", "--cpu", member ? "--add" : "--remove", alias])
    }

    func saveSSHHost(alias: String, hostname: String, port: Int, user: String, identityFile: String, writeConfig: Bool, activate: Bool) async throws {
        var args = ["ssh", "save", "--alias", alias, "--hostname", hostname, "--port", "\(port)", "--user", user, "--identity-file", identityFile]
        if writeConfig { args.append("--write-ssh-config") }
        if activate { args.append("--activate") }
        _ = try await client.execute(args)
    }

    func importSSHCommand(
        command: String,
        alias: String = "",
        keyFile: String = "",
        role: String = "npu",
        activate: Bool = false,
        pool: Bool = true,
        deploy: Bool = true
    ) async throws -> SSHImportResult {
        var args = ["ssh", "import", "--stdin", "--role", role, "--json"]
        if !alias.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            args.append(contentsOf: ["--alias", alias.trimmingCharacters(in: .whitespacesAndNewlines)])
        }
        if !keyFile.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            args.append(contentsOf: ["--key-file", keyFile.trimmingCharacters(in: .whitespacesAndNewlines)])
        }
        if activate { args.append("--activate") }
        if !pool { args.append("--no-pool") }
        if deploy { args.append("--deploy") } else { args.append("--test") }
        let data = try await client.execute(args, stdinString: command, timeout: 35.0, allowNonZeroExit: true)
        return try JSONDecoder().decode(SSHImportResult.self, from: data)
    }

    func deploySSHHost(_ alias: String) async throws -> SSHDeployResult {
        try await decodeCLI(["ssh", "deploy", alias, "--json"], timeout: 30.0, allowNonZeroExit: true)
    }

    func testSSH(_ alias: String) async throws -> SSHTestResult {
        try await decodeCLI(["npu", "test-ssh", "--host", alias, "--json"], timeout: 10.0, allowNonZeroExit: true)
    }

    func deployNpuProbe(_ alias: String) async throws {
        _ = try await client.execute(["npu", "agent-install", "--host", alias, "--json"], timeout: 15.0)
    }
}
