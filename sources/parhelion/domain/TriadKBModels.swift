import Foundation

enum TriadKBPillar: String, CaseIterable, Identifiable {
    case breakthrough
    case snippets
    case hardware
    case community
    case bugs
    case evolution

    var id: String { rawValue }

    func label(_ lang: AppLanguage) -> String {
        switch self {
        case .breakthrough: return lang.tr("突破档案", "Breakthroughs")
        case .snippets: return lang.tr("代码积木", "Snippets")
        case .hardware: return lang.tr("硬件规律", "Hardware")
        case .community: return lang.tr("社区方案", "Community")
        case .bugs: return lang.tr("Bug 档案", "Bugs")
        case .evolution: return lang.tr("进化日志", "Evolution Log")
        }
    }

    var symbol: String {
        switch self {
        case .breakthrough: return "flame.fill"
        case .snippets: return "chevron.left.forwardslash.chevron.right"
        case .hardware: return "cpu.fill"
        case .community: return "books.vertical.fill"
        case .bugs: return "ladybug.fill"
        case .evolution: return "clock.arrow.2.circlepath"
        }
    }
}

enum TriadPortabilityFilter: String, CaseIterable, Identifiable {
    case all
    case nativeAccel = "native-accel"
    case portable
    case remapToAccel = "remap-to-accel"
    case antiPattern = "anti-pattern"

    var id: String { rawValue }

    func label(_ lang: AppLanguage) -> String {
        switch self {
        case .all: return lang.tr("全部来源", "All")
        case .nativeAccel: return "native-accel"
        case .portable: return "portable"
        case .remapToAccel: return "remap-to-accel"
        case .antiPattern: return "anti-pattern"
        }
    }
}

struct TriadKBEvidence: Decodable, Identifiable, Hashable {
    var id: String { "\(problem)-\(sha)-\(verdict)-\(recordedAt ?? "")" }
    let workspace: String?
    let problem: String
    let sha: String
    let deltaRaw: Double?
    let deltaUs: Double?
    let speedup: Double?
    let verdict: String
    let note: String?
    let recordedAt: String?
    // 4.3 (P28) evidence level: `local` (default) / `paired` / `online_receipt`.
    let evidenceClass: String
    let nDraws: Int
    let sigmaPts: Double
    let repro: String

    enum CodingKeys: String, CodingKey {
        case workspace, problem, sha, speedup, verdict, note, repro
        case deltaRaw, deltaUs, recordedAt
        case evidenceClass, nDraws, sigmaPts
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        problem = try c.decode(String.self, forKey: .problem)
        sha = try c.decode(String.self, forKey: .sha)
        verdict = try c.decode(String.self, forKey: .verdict)
        workspace = try c.decodeIfPresent(String.self, forKey: .workspace)
        deltaRaw = try c.decodeIfPresent(Double.self, forKey: .deltaRaw)
        deltaUs = try c.decodeIfPresent(Double.self, forKey: .deltaUs)
        speedup = try c.decodeIfPresent(Double.self, forKey: .speedup)
        note = try c.decodeIfPresent(String.self, forKey: .note)
        recordedAt = try c.decodeIfPresent(String.self, forKey: .recordedAt)
        evidenceClass = try c.decodeIfPresent(String.self, forKey: .evidenceClass) ?? "local"
        nDraws = try c.decodeIfPresent(Int.self, forKey: .nDraws) ?? 1
        sigmaPts = try c.decodeIfPresent(Double.self, forKey: .sigmaPts) ?? 0
        repro = try c.decodeIfPresent(String.self, forKey: .repro) ?? ""
    }
}

struct TriadKBEntry: Decodable, Identifiable, Hashable {
    let id: String
    let legacyId: String?
    let pillar: String
    let title: String
    let summary: String
    let category: String
    let tags: [String]
    let bottlenecks: [String]
    let regimes: [String]
    let dtypes: [String]
    let portability: String
    let status: String
    let priorAlpha: Double?
    let priorBeta: Double?
    let confidence: Double
    let wins: Int
    let fails: Int
    let evidence: [TriadKBEvidence]
    let relatedSnippets: [String]
    let docPath: String
    let absDocPath: String?
    let content: String?

    // Optional breakthrough metadata
    let problem: String?
    let difficulty: Int?
    let sha: String?
    let baselineSha: String?
    let timestamp: String?
    let scoreBefore: Double?
    let scoreAfter: Double?
    let deltaRaw: Double?
    let deltaWeighted: Double?

    // Optional query scoring metadata
    let queryScore: Double?
    let overlapScore: Double?
    let matchedReasons: [String]?

    // 4.3 (P28) knowledge v2: mechanism confirmation and failure domain.
    let mechanismConfirmed: String
    let trigger: String
    let cost: String
    let failureDomain: String
    let applicableProblems: [String]
    let retractedBy: String?

    var evidenceClassChips: [String] {
        ["local", "paired", "online_receipt"].map { cls in "\(cls)×\(evidence.filter { $0.evidenceClass == cls }.count)" }
    }

    var shortSha: String? {
        guard let sha, !sha.isEmpty else { return nil }
        return String(sha.prefix(7))
    }

    var confidencePercent: Int {
        Int((min(1.0, max(0.0, confidence)) * 100.0).rounded())
    }

    var isAntiPattern: Bool {
        status == "anti-pattern" || portability == "anti-pattern"
    }

    enum CodingKeys: String, CodingKey {
        case id, pillar, title, summary, category, tags, bottlenecks, regimes, dtypes
        case portability, status, confidence, wins, fails, evidence, content
        case problem, difficulty, sha, timestamp
        case priorAlpha, priorBeta, legacyId, relatedSnippets, docPath, absDocPath
        case baselineSha, scoreBefore, scoreAfter, deltaRaw, deltaWeighted
        case queryScore, overlapScore, matchedReasons
        case mechanismConfirmed, trigger, cost
        case failureDomain, applicableProblems, retractedBy
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        legacyId = try c.decodeIfPresent(String.self, forKey: .legacyId)
        pillar = try c.decodeIfPresent(String.self, forKey: .pillar) ?? "community"
        title = try c.decodeIfPresent(String.self, forKey: .title) ?? id
        summary = try c.decodeIfPresent(String.self, forKey: .summary) ?? ""
        category = try c.decodeIfPresent(String.self, forKey: .category) ?? "general"
        tags = try c.decodeIfPresent([String].self, forKey: .tags) ?? []
        bottlenecks = try c.decodeIfPresent([String].self, forKey: .bottlenecks) ?? []
        regimes = try c.decodeIfPresent([String].self, forKey: .regimes) ?? []
        dtypes = try c.decodeIfPresent([String].self, forKey: .dtypes) ?? []
        portability = try c.decodeIfPresent(String.self, forKey: .portability) ?? "portable"
        status = try c.decodeIfPresent(String.self, forKey: .status) ?? "unverified"
        priorAlpha = try c.decodeIfPresent(Double.self, forKey: .priorAlpha)
        priorBeta = try c.decodeIfPresent(Double.self, forKey: .priorBeta)
        confidence = try c.decodeIfPresent(Double.self, forKey: .confidence) ?? 0.5
        wins = try c.decodeIfPresent(Int.self, forKey: .wins) ?? 0
        fails = try c.decodeIfPresent(Int.self, forKey: .fails) ?? 0
        evidence = try c.decodeIfPresent([TriadKBEvidence].self, forKey: .evidence) ?? []
        relatedSnippets = try c.decodeIfPresent([String].self, forKey: .relatedSnippets) ?? []
        docPath = try c.decodeIfPresent(String.self, forKey: .docPath) ?? ""
        absDocPath = try c.decodeIfPresent(String.self, forKey: .absDocPath)
        content = try c.decodeIfPresent(String.self, forKey: .content)
        problem = try c.decodeIfPresent(String.self, forKey: .problem)
        difficulty = try c.decodeIfPresent(Int.self, forKey: .difficulty)
        sha = try c.decodeIfPresent(String.self, forKey: .sha)
        baselineSha = try c.decodeIfPresent(String.self, forKey: .baselineSha)
        timestamp = try c.decodeIfPresent(String.self, forKey: .timestamp)
        scoreBefore = try c.decodeIfPresent(Double.self, forKey: .scoreBefore)
        scoreAfter = try c.decodeIfPresent(Double.self, forKey: .scoreAfter)
        deltaRaw = try c.decodeIfPresent(Double.self, forKey: .deltaRaw)
        deltaWeighted = try c.decodeIfPresent(Double.self, forKey: .deltaWeighted)
        queryScore = try c.decodeIfPresent(Double.self, forKey: .queryScore)
        overlapScore = try c.decodeIfPresent(Double.self, forKey: .overlapScore)
        matchedReasons = try c.decodeIfPresent([String].self, forKey: .matchedReasons)
        mechanismConfirmed = try c.decodeIfPresent(String.self, forKey: .mechanismConfirmed) ?? "no"
        trigger = try c.decodeIfPresent(String.self, forKey: .trigger) ?? ""
        cost = try c.decodeIfPresent(String.self, forKey: .cost) ?? ""
        failureDomain = try c.decodeIfPresent(String.self, forKey: .failureDomain) ?? ""
        applicableProblems = try c.decodeIfPresent([String].self, forKey: .applicableProblems) ?? []
        retractedBy = try c.decodeIfPresent(String.self, forKey: .retractedBy)
    }
}

struct TriadKBListResponse: SnakeCaseResponse {
    let ok: Bool
    let parhelionHome: String?
    let pillar: String?
    let count: Int
    let entries: [TriadKBEntry]
}

struct TriadKBShowResponse: SnakeCaseResponse {
    let ok: Bool
    let entry: TriadKBEntry?
    let error: String?
}

struct TriadKBQueryResponse: SnakeCaseResponse {
    let ok: Bool
    let parhelionHome: String?
    let totalScanned: Int?
    let pillarCounts: [String: Int]?
    let resultCount: Int?
    let antiPatternCount: Int?
    let results: [TriadKBEntry]?
    let entries: [TriadKBEntry]?
    let antiPatterns: [TriadKBEntry]?

    var resolvedEntries: [TriadKBEntry] {
        results ?? entries ?? []
    }
}

struct TriadKBFeedbackResponse: SnakeCaseResponse {
    let ok: Bool
    let entry: TriadKBEntry?
    let action: String?
    let transition: String?
    let createdSnippetId: String?
    let error: String?
}

struct KBEvolutionEvent: Decodable, Identifiable, Hashable {
    var id: String { eventId }
    let eventId: String
    let timestamp: String
    let action: String
    let transition: String?
    let pillar: String
    let entryId: String
    let reverted: Bool?
    let revertedEventId: String?
    let createdSnippetId: String?
    let evidence: TriadKBEvidence?
}

struct KBEvolutionHistoryResponse: SnakeCaseResponse {
    let ok: Bool
    let logPath: String
    let totalEvents: Int
    let events: [KBEvolutionEvent]
}

struct KBRollbackResponse: SnakeCaseResponse {
    let ok: Bool
    let revertedEventId: String?
    let entryId: String?
    let pillar: String?
    let error: String?
}
