import Foundation

struct CANNLabStatusResponse: SnakeCaseResponse {
    let ok: Bool
    let activeHost: String
    let pool: [String]
    let cpuPool: [String]?
    var accounts: [CANNLabAccount]
    var polls: [CANNLabPollJob]
    let externalSshHosts: [SSHHostEntry]
    let generatedAt: String?
}

struct CANNLabAccount: Decodable, Identifiable {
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
}

struct CANNLabLoginSession: Decodable {
    let accountId: String
    let status: String
    let mode: String?
    let authUrl: String?
    let user: String?
    let error: String?
}

struct CANNLabQuota: Decodable {
    let quotaStatus: String
    let points: Double?
    let items: [CANNLabQuotaItem]
    let providers: [CANNLabProviderCount]?
    let fetchedAt: String?
    let error: String?
}

struct CANNLabQuotaItem: Decodable, Identifiable {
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
}

struct CANNLabProviderCount: Decodable {
    let name: String
    let runningCount: Int
}

struct CANNLabObservedUsage: Decodable {
    let observedCardHours: Double?
    let observedCoreHours: Double?
}

struct CANNLabEnvironment: Decodable, Identifiable {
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
}

struct CANNLabTunnel: Decodable {
    let id: String
    let status: String
    let envId: String
    let envName: String?
    let localPort: Int?
    let workerPid: Int?
    let startedAt: String?
}

struct CANNLabPollJob: Decodable, Identifiable {
    struct Connection: Decodable {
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
}
