import Foundation

struct ConcurrencyBucketHot: Codable, Equatable, Identifiable {
    var id: String { key }
    let key: String
    let driver: String
    let model: String
    let active: Int
    let queued: Int
    let limit: Int
    let maxLimit: Int
    let cooldownRemainingSec: Double
    let rateLimitHits: Int

    enum CodingKeys: String, CodingKey {
        case key, driver, model, active, queued, limit
        case maxLimit = "max_limit"
        case cooldownRemainingSec = "cooldown_remaining_sec"
        case rateLimitHits = "rate_limit_hits"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        driver = try c.decodeIfPresent(String.self, forKey: .driver) ?? ""
        model = try c.decodeIfPresent(String.self, forKey: .model) ?? ""
        key = try c.decodeIfPresent(String.self, forKey: .key) ?? "\(driver):\(model)"
        active = try c.decodeIfPresent(Int.self, forKey: .active) ?? 0
        queued = try c.decodeIfPresent(Int.self, forKey: .queued) ?? 0
        limit = try c.decodeIfPresent(Int.self, forKey: .limit) ?? 0
        maxLimit = try c.decodeIfPresent(Int.self, forKey: .maxLimit) ?? limit
        cooldownRemainingSec = try c.decodeIfPresent(Double.self, forKey: .cooldownRemainingSec) ?? 0
        rateLimitHits = try c.decodeIfPresent(Int.self, forKey: .rateLimitHits) ?? 0
    }
}

struct ConcurrencyPoolHot: Codable, Equatable {
    let totalActive: Int
    let totalQueued: Int
    let totalLimit: Int
    let buckets: [ConcurrencyBucketHot]

    enum CodingKeys: String, CodingKey {
        case totalActive = "total_active"
        case totalQueued = "total_queued"
        case totalLimit = "total_limit"
        case buckets
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        totalActive = try c.decodeIfPresent(Int.self, forKey: .totalActive) ?? 0
        totalQueued = try c.decodeIfPresent(Int.self, forKey: .totalQueued) ?? 0
        totalLimit = try c.decodeIfPresent(Int.self, forKey: .totalLimit) ?? 0
        buckets = try c.decodeIfPresent([ConcurrencyBucketHot].self, forKey: .buckets) ?? []
    }
}

struct OutboxEventModel: Decodable, Identifiable {
    var id: Int { seq }
    var isAcked: Bool { acknowledgedAt?.isEmpty == false }

    let seq: Int
    let severity: String
    let category: String
    let problem: String
    let title: String
    let body: String
    let acknowledgedAt: String?
    let createdAt: String

    enum CodingKeys: String, CodingKey {
        case seq, severity, category, problem, title, body
        case acknowledgedAt = "acknowledged_at"
        case createdAt = "created_at"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        seq = try c.decodeIfPresent(Int.self, forKey: .seq) ?? 0
        severity = try c.decodeIfPresent(String.self, forKey: .severity) ?? "info"
        category = try c.decodeIfPresent(String.self, forKey: .category) ?? ""
        problem = try c.decodeIfPresent(String.self, forKey: .problem) ?? ""
        title = try c.decodeIfPresent(String.self, forKey: .title) ?? ""
        body = try c.decodeIfPresent(String.self, forKey: .body) ?? ""
        acknowledgedAt = try c.decodeIfPresent(String.self, forKey: .acknowledgedAt)
        createdAt = try c.decodeIfPresent(String.self, forKey: .createdAt) ?? ""
    }
}

struct OutboxResponse: Decodable {
    let ok: Bool
    let events: [OutboxEventModel]
    let unackedCount: Int
    let latestSeq: Int

    enum CodingKeys: String, CodingKey {
        case ok, events
        case unackedCount = "unacked_count"
        case latestSeq = "latest_seq"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        events = try c.decodeIfPresent([OutboxEventModel].self, forKey: .events) ?? []
        unackedCount = try c.decodeIfPresent(Int.self, forKey: .unackedCount) ?? 0
        latestSeq = try c.decodeIfPresent(Int.self, forKey: .latestSeq) ?? 0
    }
}

struct PendingApprovalModel: Decodable, Identifiable {
    var id: String { approvalId }

    let approvalId: String
    let problem: String
    let sha: String
    let action: String
    let riskCode: String
    let summary: String
    let options: [String]
    let status: String
    let decision: String
    let requestedBy: String
    let createdAt: String

    enum CodingKeys: String, CodingKey {
        case problem, sha, action, summary, options, status, decision
        case approvalId = "approval_id"
        case riskCode = "risk_code"
        case requestedBy = "requested_by"
        case createdAt = "created_at"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        approvalId = try c.decodeIfPresent(String.self, forKey: .approvalId) ?? ""
        problem = try c.decodeIfPresent(String.self, forKey: .problem) ?? ""
        sha = try c.decodeIfPresent(String.self, forKey: .sha) ?? ""
        action = try c.decodeIfPresent(String.self, forKey: .action) ?? ""
        riskCode = try c.decodeIfPresent(String.self, forKey: .riskCode) ?? ""
        summary = try c.decodeIfPresent(String.self, forKey: .summary) ?? ""
        options = try c.decodeIfPresent([String].self, forKey: .options) ?? ["APPROVE", "REJECT"]
        status = try c.decodeIfPresent(String.self, forKey: .status) ?? "pending"
        decision = try c.decodeIfPresent(String.self, forKey: .decision) ?? ""
        requestedBy = try c.decodeIfPresent(String.self, forKey: .requestedBy) ?? ""
        createdAt = try c.decodeIfPresent(String.self, forKey: .createdAt) ?? ""
    }
}

struct ApprovalsResponse: Decodable {
    let ok: Bool
    let approvals: [PendingApprovalModel]
    let pendingCount: Int

    enum CodingKeys: String, CodingKey {
        case ok, approvals
        case pendingCount = "pending_count"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        approvals = try c.decodeIfPresent([PendingApprovalModel].self, forKey: .approvals) ?? []
        pendingCount = try c.decodeIfPresent(Int.self, forKey: .pendingCount) ?? 0
    }
}

struct WarRoomResponse: Decodable {
    let ok: Bool
    let problem: String
    let redlines: String
    let warRoom: String
    let redlinesLines: Int
    let warRoomLines: Int
    let pareto: ParetoEnvelope?
    let lastDreamAt: String?

    enum CodingKeys: String, CodingKey {
        case ok, problem, redlines, pareto
        case warRoom = "war_room"
        case redlinesLines = "redlines_lines"
        case warRoomLines = "war_room_lines"
        case lastDreamAt = "last_dream_at"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        problem = try c.decodeIfPresent(String.self, forKey: .problem) ?? ""
        redlines = try c.decodeIfPresent(String.self, forKey: .redlines) ?? ""
        warRoom = try c.decodeIfPresent(String.self, forKey: .warRoom) ?? ""
        redlinesLines = try c.decodeIfPresent(Int.self, forKey: .redlinesLines) ?? 0
        warRoomLines = try c.decodeIfPresent(Int.self, forKey: .warRoomLines) ?? 0
        pareto = try c.decodeIfPresent(ParetoEnvelope.self, forKey: .pareto)
        lastDreamAt = try c.decodeIfPresent(String.self, forKey: .lastDreamAt)
    }
}

struct ParetoEnvelope: Decodable {
    let problem: String
    let cases: [CaseResult]
    let uniqueWinners: [String]
    let splitOpportunity: Bool

    enum CodingKeys: String, CodingKey {
        case problem, cases
        case uniqueWinners = "unique_winners"
        case splitOpportunity = "split_opportunity"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        problem = try c.decodeIfPresent(String.self, forKey: .problem) ?? ""
        cases = try c.decodeIfPresent([CaseResult].self, forKey: .cases) ?? []
        uniqueWinners = try c.decodeIfPresent([String].self, forKey: .uniqueWinners) ?? []
        splitOpportunity = try c.decodeIfPresent(Bool.self, forKey: .splitOpportunity) ?? false
    }

    struct CaseResult: Decodable {
        let caseId: String
        let bestSha: String
        let bestUs: Double?
        let tbestUs: Double?
        let ratio: Double?

        enum CodingKeys: String, CodingKey {
            case caseId = "case"
            case bestSha = "best_sha"
            case bestUs = "best_us"
            case tbestUs = "tbest_us"
            case ratio
        }

        init(from decoder: Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            do {
                caseId = try c.decodeIfPresent(String.self, forKey: .caseId) ?? ""
            } catch DecodingError.typeMismatch {
                caseId = try c.decodeIfPresent(Int.self, forKey: .caseId).map(String.init) ?? ""
            }
            bestSha = try c.decodeIfPresent(String.self, forKey: .bestSha) ?? ""
            bestUs = try c.decodeIfPresent(Double.self, forKey: .bestUs)
            tbestUs = try c.decodeIfPresent(Double.self, forKey: .tbestUs)
            ratio = try c.decodeIfPresent(Double.self, forKey: .ratio)
        }
    }
}

struct DreamRunResponse: Decodable {
    let ok: Bool
    let summary: String
    let refutedCount: Int
    let splitOpportunity: Bool
    let warRoomLines: Int

    enum CodingKeys: String, CodingKey { case ok, dream }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        let dream = try c.decodeIfPresent(Details.self, forKey: .dream)
        summary = dream?.summary ?? ""
        refutedCount = dream?.refutedCount ?? 0
        splitOpportunity = dream?.splitOpportunity ?? false
        warRoomLines = dream?.warRoomLines ?? 0
    }

    private struct Details: Decodable {
        let summary: String?
        let refutedCount: Int?
        let splitOpportunity: Bool?
        let warRoomLines: Int?

        enum CodingKeys: String, CodingKey {
            case summary
            case refutedCount = "refuted_count"
            case splitOpportunity = "split_opportunity"
            case warRoomLines = "war_room_lines"
        }

        init(from decoder: Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            summary = try c.decodeIfPresent(String.self, forKey: .summary)
            refutedCount = try c.decodeIfPresent(Int.self, forKey: .refutedCount)
            splitOpportunity = try c.decodeIfPresent(Bool.self, forKey: .splitOpportunity)
            warRoomLines = try c.decodeIfPresent(Int.self, forKey: .warRoomLines)
        }
    }
}
