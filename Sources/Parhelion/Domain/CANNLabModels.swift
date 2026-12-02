import Foundation

struct CANNLabStatusResponse: Codable {
    let ok: Bool
    let activeHost: String
    let pool: [String]
    let cpuPool: [String]?
    var accounts: [CANNLabAccount]
    var polls: [CANNLabPollJob]
    let externalSshHosts: [SSHHostEntry]
    let generatedAt: String?

    enum CodingKeys: String, CodingKey {
        case ok, pool, accounts, polls
        case cpuPool = "cpu_pool"
        case activeHost = "active_host"
        case externalSshHosts = "external_ssh_hosts"
        case generatedAt = "generated_at"
    }
}

struct CANNLabAccount: Codable, Identifiable {
    let id: String
    let label: String
    let useSystemHome: Bool
    let profileDir: String
    let portBase: Int
    let hasWebToken: Bool
    let authenticated: Bool
    let username: String?
    let loginSession: CANNLabLoginSession?
    let quota: CANNLabQuota?
    let observedUsage: CANNLabObservedUsage?
    var environments: [CANNLabEnvironment]
    let envError: String?

    enum CodingKeys: String, CodingKey {
        case id, label, authenticated, username, quota, environments
        case useSystemHome = "use_system_home"
        case profileDir = "profile_dir"
        case portBase = "port_base"
        case hasWebToken = "has_web_token"
        case loginSession = "login_session"
        case observedUsage = "observed_usage"
        case envError = "env_error"
    }
}

struct CANNLabLoginSession: Codable {
    let accountId: String
    let status: String
    let mode: String?
    let authUrl: String?
    let user: String?
    let error: String?

    enum CodingKeys: String, CodingKey {
        case status, mode, user, error
        case accountId = "account_id"
        case authUrl = "auth_url"
    }
}

struct CANNLabQuota: Codable {
    let quotaStatus: String
    let points: Double?
    let items: [CANNLabQuotaItem]
    let providers: [CANNLabProviderCount]?
    let fetchedAt: String?
    let error: String?

    enum CodingKeys: String, CodingKey {
        case points, items, providers, error
        case quotaStatus = "quota_status"
        case fetchedAt = "fetched_at"
    }
}

struct CANNLabQuotaItem: Codable, Identifiable {
    var id: String { key }
    let key: String
    let type: String
    let unitKind: String
    let unitLabel: String
    let label: String
    let remaining: Double?
    let used: Double?
    let total: Double?
    let percent: Double
    let status: String

    enum CodingKeys: String, CodingKey {
        case key, type, label, remaining, used, total, percent, status
        case unitKind = "unit_kind"
        case unitLabel = "unit_label"
    }
}

struct CANNLabProviderCount: Codable {
    let name: String
    let runningCount: Int

    enum CodingKeys: String, CodingKey {
        case name
        case runningCount = "running_count"
    }
}

struct CANNLabObservedUsage: Codable {
    let observedCardHours: Double?
    let observedCoreHours: Double?

    enum CodingKeys: String, CodingKey {
        case observedCardHours = "observed_card_hours"
        case observedCoreHours = "observed_core_hours"
    }
}

struct CANNLabEnvironment: Codable, Identifiable {
    let id: String
    let name: String
    let username: String
    let workspaceFolder: String
    let statusCode: Int?
    let status: String
    let desc: String
    var isNPU: Bool { computeType.uppercased() == "NPU" }
    let computeType: String
    let deploymentMode: String
    let npuCount: Int
    let npuModel: String
    let createTime: String
    let errorCode: String?
    let errorKind: String?
    let errorMessage: String?
    let tunnel: CANNLabTunnel?
    let sshAlias: String?
    let isPrimary: Bool
    let inPool: Bool
    let inCpuPool: Bool?
    let observedHours: Double
    let runningSince: String?

    enum CodingKeys: String, CodingKey {
        case id, name, username, status, desc, tunnel
        case workspaceFolder = "workspace_folder"
        case statusCode = "status_code"
        case computeType = "compute_type"
        case deploymentMode = "deployment_mode"
        case npuCount = "npu_count"
        case npuModel = "npu_model"
        case createTime = "create_time"
        case errorCode = "error_code"
        case errorKind = "error_kind"
        case errorMessage = "error_message"
        case sshAlias = "ssh_alias"
        case isPrimary = "is_primary"
        case inPool = "in_pool"
        case inCpuPool = "in_cpu_pool"
        case observedHours = "observed_hours"
        case runningSince = "running_since"
    }
}

struct CANNLabTunnel: Codable {
    let id: String
    let status: String
    let envId: String
    let envName: String?
    let localPort: Int?
    let workerPid: Int?
    let startedAt: String?

    enum CodingKeys: String, CodingKey {
        case id, status
        case envId = "env_id"
        case envName = "env_name"
        case localPort = "local_port"
        case workerPid = "worker_pid"
        case startedAt = "started_at"
    }
}

struct CANNLabPollJob: Codable, Identifiable {
    struct Connection: Codable {
        let ok: Bool
    }

    let connectResult: Connection?
    let id: String
    let accountId: String
    let envId: String
    let envName: String
    let state: String
    let attempt: Int
    let phase: String?
    let phaseMessage: String?
    let envStatus: String?
    let bootRollbacks: Int?
    let intervalSec: Int
    let maxAttempts: Int
    let timeoutSec: Int
    let autoConnect: Bool
    let alias: String?
    let localPort: Int?
    let activate: Bool?
    let pool: Bool?
    let cpuPool: Bool?
    let startedAt: String?
    let lastAttemptAt: String?
    let nextAttemptAt: String?
    let finishedAt: String?
    let lastError: String?
    let lastErrorKind: String?
    let lastHint: String?

    enum CodingKeys: String, CodingKey {
        case id, state, attempt, phase, alias, activate, pool
        case phaseMessage = "phase_message"
        case envStatus = "env_status"
        case bootRollbacks = "boot_rollbacks"
        case cpuPool = "cpu_pool"
        case connectResult = "connect_result"
        case accountId = "account_id"
        case envId = "env_id"
        case envName = "env_name"
        case intervalSec = "interval_sec"
        case maxAttempts = "max_attempts"
        case timeoutSec = "timeout_sec"
        case autoConnect = "auto_connect"
        case localPort = "local_port"
        case startedAt = "started_at"
        case lastAttemptAt = "last_attempt_at"
        case nextAttemptAt = "next_attempt_at"
        case finishedAt = "finished_at"
        case lastError = "last_error"
        case lastErrorKind = "last_error_kind"
        case lastHint = "last_hint"
    }
}
