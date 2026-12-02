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

    func testSSH(_ alias: String) async throws -> SSHTestResult {
        try await decodeCLI(["npu", "test-ssh", "--host", alias, "--json"], timeout: 10.0, allowNonZeroExit: true)
    }

    func deployNpuProbe(_ alias: String) async throws {
        _ = try await client.execute(["npu", "agent-install", "--host", alias, "--json"], timeout: 15.0)
    }
}
