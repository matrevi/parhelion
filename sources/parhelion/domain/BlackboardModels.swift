import SwiftUI

struct BoardMessage: Decodable, Identifiable, Equatable {
    let seq: Int
    let scope: String
    let authorId: String
    let authorRole: String
    let tag: String
    let mentions: [String]
    let body: String
    let meta: BoardMessageMeta?
    let createdAt: String?
    let epoch: Double?

    var id: Int { seq }
    var hasDriftAlert: Bool {
        !(meta?.driftAlerts ?? []).isEmpty || (meta?.perCase?.contains { $0.driftAlert == true } ?? false)
    }

    enum CodingKeys: String, CodingKey {
        case seq, scope, tag, mentions, body, meta, epoch
        case authorId = "author_id"
        case authorRole = "author_role"
        case createdAt = "created_at"
    }
}

struct BoardMessageMeta: Decodable, Equatable {
    let sha: String?
    let decision: String?
    let status: String?
    let score: Double?
    let submissionId: BoardSubmissionID?
    let suiteVersion: Int?
    let driftAlerts: [String]?
    let perCase: [BoardCaseComparison]?

    enum CodingKeys: String, CodingKey {
        case sha, decision, status, score
        case submissionId = "submission_id"
        case suiteVersion = "suite_version"
        case driftAlerts = "drift_alerts"
        case perCase = "per_case"
    }

    // Custom metadata on manually posted cards may use different value shapes.
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        sha = try? c.decode(String.self, forKey: .sha)
        decision = try? c.decode(String.self, forKey: .decision)
        status = try? c.decode(String.self, forKey: .status)
        score = try? c.decode(Double.self, forKey: .score)
        submissionId = try? c.decode(BoardSubmissionID.self, forKey: .submissionId)
        suiteVersion = try? c.decode(Int.self, forKey: .suiteVersion)
        driftAlerts = try? c.decode([String].self, forKey: .driftAlerts)
        perCase = try? c.decode([BoardCaseComparison].self, forKey: .perCase)
    }
}

struct BoardSubmissionID: Decodable, Equatable {
    let text: String

    init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if let id = try? c.decode(Int.self) {
            text = String(id)
        } else {
            text = try c.decode(String.self)
        }
    }
}

struct BoardCaseComparison: Decodable, Identifiable, Equatable {
    let caseId: String
    let onlineUs: Double?
    let sameShaLocalUs: Double?
    let driftRatio: Double?
    let boardBestUs: Double?
    let tbestUs: Double?
    let driftAlert: Bool?

    var id: String { caseId }

    enum CodingKeys: String, CodingKey {
        case caseId = "case_id"
        case onlineUs = "online_us"
        case sameShaLocalUs = "same_sha_local_us"
        case driftRatio = "drift_ratio"
        case boardBestUs = "board_best_us"
        case tbestUs = "tbest_us"
        case driftAlert = "drift_alert"
    }
}

struct BoardMessagesResponse: Decodable {
    let ok: Bool
    let messages: [BoardMessage]
    let latestSeq: Int

    enum CodingKeys: String, CodingKey {
        case ok, messages
        case latestSeq = "latest_seq"
    }
}

struct BoardPostResponse: Decodable {
    let ok: Bool
    let seq: Int
    let message: BoardMessage
    let wokenTargets: [String]
    let queuedTargets: [String]

    enum CodingKeys: String, CodingKey {
        case ok, seq, message
        case wokenTargets = "woken_targets"
        case queuedTargets = "queued_targets"
    }
}

enum BoardTagStyle: String, CaseIterable, Identifiable {
    case submitRequest = "SUBMIT_REQ"
    case gateDecision = "GATE_DECISION"
    case receipt = "RECEIPT"
    case benchUpdate = "BENCH_UPDATE"
    case escape = "ESCAPE"
    case breakthrough = "BREAKTHROUGH"
    case insight = "INSIGHT"
    case directive = "DIRECTIVE"

    var id: String { rawValue }

    var icon: String {
        switch self {
        case .submitRequest: "paperplane"
        case .gateDecision: "checkmark.shield"
        case .receipt: "checkmark.seal"
        case .benchUpdate: "speedometer"
        case .escape: "exclamationmark.lock"
        case .breakthrough: "bolt"
        case .insight: "lightbulb"
        case .directive: "megaphone"
        }
    }

    var tint: Color {
        switch self {
        case .submitRequest: .blue
        case .gateDecision: .teal
        case .receipt: .green
        case .benchUpdate: .cyan
        case .escape: .red
        case .breakthrough: .purple
        case .insight: .yellow
        case .directive: .orange
        }
    }

    func title(_ lang: AppLanguage) -> String {
        switch self {
        case .submitRequest: lang.tr("提交请求", "Request")
        case .gateDecision: lang.tr("评审", "Review")
        case .receipt: lang.tr("回执", "Receipt")
        case .benchUpdate: lang.tr("套件更新", "Suite")
        case .escape: lang.tr("逃逸", "Escape")
        case .breakthrough: lang.tr("突破", "Breakthrough")
        case .insight: lang.tr("发现", "Insight")
        case .directive: lang.tr("指令", "Directive")
        }
    }
}
