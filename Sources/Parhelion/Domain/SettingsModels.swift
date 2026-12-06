import Foundation

struct AuthStatus: Codable {
    let judge: JudgeAuth
    let judgeAccounts: [JudgeAccountSlot]?
    let gitcode: GitCodeAuth

    enum CodingKeys: String, CodingKey {
        case judge, gitcode
        case judgeAccounts = "judge_accounts"
    }
}

struct JudgeAccountSlot: Codable, Identifiable, Hashable {
    let id: String
    let label: String
    let accountHint: String?
    let enabled: Bool
    let isPrimary: Bool
    let loggedIn: Bool
    let sessionFile: String
    let userId: String?
    let remainingHours: Double?
    let hasSavedPassword: Bool?
    let lastRefreshError: String?

    enum CodingKeys: String, CodingKey {
        case id, label, enabled
        case accountHint = "account_hint"
        case isPrimary = "is_primary"
        case loggedIn = "logged_in"
        case sessionFile = "session_file"
        case userId = "user_id"
        case remainingHours = "remaining_hours"
        case hasSavedPassword = "has_saved_password"
        case lastRefreshError = "last_refresh_error"
    }
}

struct JudgeAuth: Codable {
    let loggedIn: Bool
    let sessionFile: String
    let baseUrl: String
    let userId: String?
    let loggedInAt: String?
    let expiresAt: String?
    let remainingHours: Double?
    let error: String?

    enum CodingKeys: String, CodingKey {
        case error
        case loggedIn = "logged_in"
        case sessionFile = "session_file"
        case baseUrl = "base_url"
        case userId = "user_id"
        case loggedInAt = "logged_in_at"
        case expiresAt = "expires_at"
        case remainingHours = "remaining_hours"
    }
}

struct GitCodeAuth: Codable {
    let loggedIn: Bool
    let cliPath: String
    let username: String?
    let protocolName: String?
    let error: String?

    enum CodingKeys: String, CodingKey {
        case username, error
        case loggedIn = "logged_in"
        case cliPath = "cli_path"
        case protocolName = "protocol"
    }
}

struct SkillsStatus: Codable {
    let mode: String
    let availableSkills: [String]
    let allowedTargets: [String]
    let targets: [String: SkillTargetState]

    enum CodingKeys: String, CodingKey {
        case mode, targets
        case availableSkills = "available_skills"
        case allowedTargets = "allowed_targets"
    }
}

struct SkillTargetState: Codable {
    let target: String
    let skillsDir: String
    let installedSkills: [String]
    let allInstalled: Bool

    enum CodingKeys: String, CodingKey {
        case target
        case skillsDir = "skills_dir"
        case installedSkills = "installed_skills"
        case allInstalled = "all_installed"
    }
}

struct SSHHostListResponse: Codable {
    let activeHost: String
    let hosts: [SSHHostEntry]
    /// The device pool (`npu_ssh_hosts`), primary included; absent from older CLIs.
    let pool: [String]?
    let cpuPool: [String]?

    enum CodingKeys: String, CodingKey {
        case activeHost = "active_host"
        case hosts, pool
        case cpuPool = "cpu_pool"
    }
}

struct SSHHostEntry: Codable, Identifiable, Hashable {
    var id: String { alias }
    var alias: String
    var hostname: String
    var port: Int
    var user: String
    var identityFile: String
    var source: String?
    var isActive: Bool?
    var inPool: Bool?
    var inCpuPool: Bool?
    var hostRole: String?

    enum CodingKeys: String, CodingKey {
        case alias, hostname, port, user, source
        case identityFile = "identity_file"
        case isActive = "is_active"
        case inPool = "in_pool"
        case inCpuPool = "in_cpu_pool"
        case hostRole = "host_role"
    }
}

struct SSHTestResult: Codable {
    let ok: Bool
    let host: String
    let latencyMs: Double
    let info: String

    enum CodingKeys: String, CodingKey {
        case ok, host, info
        case latencyMs = "latency_ms"
    }
}

struct SSHDeployResult: Codable {
    let ok: Bool
    let host: String
    let sshLatencyMs: Double?
    let probeInstalled: Bool?
    let runtimeSynced: Bool?
    let runtimeFilesCount: Int?
    let socName: String?
    let hbmTotalMib: Int?
    let sdkVersion: String?
    let hostCpus: Int?
    let cgroupVcpus: Int?
    let cgroupMemGib: Double?
    let toolchainEnv: String?
    let workRoot: String?
    let pythonVersion: String?
    let error: String?

    enum CodingKeys: String, CodingKey {
        case ok, host, error
        case sshLatencyMs = "ssh_latency_ms"
        case probeInstalled = "probe_installed"
        case runtimeSynced = "runtime_synced"
        case runtimeFilesCount = "runtime_files_count"
        case socName = "soc_name"
        case hbmTotalMib = "hbm_total_mib"
        case sdkVersion = "sdk_version"
        case hostCpus = "host_cpus"
        case cgroupVcpus = "cgroup_vcpus"
        case cgroupMemGib = "cgroup_mem_gib"
        case toolchainEnv = "toolchain_env"
        case workRoot = "work_root"
        case pythonVersion = "python_version"
    }
}

struct SSHImportResult: Codable {
    let ok: Bool
    let alias: String?
    let role: String?
    let provider: String?
    let keyInstalledFrom: String?
    let activeHost: String?
    let pool: [String]?
    let cpuPool: [String]?
    let sshTest: SSHTestResult?
    let deploy: SSHDeployResult?
    let error: String?

    enum CodingKeys: String, CodingKey {
        case ok, alias, role, provider, pool, deploy, error
        case keyInstalledFrom = "key_installed_from"
        case activeHost = "active_host"
        case cpuPool = "cpu_pool"
        case sshTest = "ssh_test"
    }
}

struct CollabInviteResponse: Codable {
    let ok: Bool
    let username: String
    let owner: String
    let permission: String
    let results: [CollabRepoResult]
}

struct CollabRepoResult: Codable, Identifiable {
    var id: String { repo }
    let problem: String
    let repo: String
    let status: String
    let detail: String
}

struct WorkspaceListResponse: Codable {
    let activeWorkspace: String?
    let workspaces: [WorkspaceEntry]

    enum CodingKeys: String, CodingKey {
        case activeWorkspace = "active_workspace"
        case workspaces
    }
}

struct WorkspaceEntry: Codable, Identifiable, Hashable {
    var id: String { workspace }
    let workspace: String
    let title: String
    let layout: String
    let active: Bool
}
