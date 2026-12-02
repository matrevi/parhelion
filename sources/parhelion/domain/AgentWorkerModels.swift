import Foundation

struct AgentWorkerHot: Codable, Identifiable, Hashable {
    var id: String { agentId }
    let agentId: String
    let driver: String
    let model: String?
    let guiAppPath: String
    let nativeSessionId: String
    let deepLink: String
    let resumeCommand: String
    let jumpMode: String
    let roleLabel: String
    let status: String
    let lifecycleMode: String
    let problem: String
    let collabMode: String
    let axis: String
    let worktree: String
    let worktreeMode: String
    let branch: String
    let turnCount: Int
    let noGainStreak: Int
    let unreadCount: Int
    let lastTool: String
    let lastSummary: String
    let contextPercent: Int?
    let lastCommitSha: String
    let error: String
    let elapsedSec: Int
    let lastMsgEpoch: Double
    let lastMsgDir: String
    /// 4.2 K boundary classes this worker tripped (empty when clean); older daemons omit the field.
    let boundaryFlags: [String]
    let cache: AgentCacheUsage?
    /// 4.4 P30 stuck class (build_loop, wa_loop, scale_mismatch, plateau, no_candidate); nil when not stuck.
    let stuck: AgentStuckHot?
    /// 4.4 P32 the seat's active guide card (id, class, status); nil before the first card.
    let guide: AgentGuideHot?

    var isLive: Bool { status == "working" || status == "spawning" || status == "waiting_input" }
    var isSleeping: Bool { status == "sleeping" }
    var isQueued: Bool { status == "queued" }
    /// Sleeping and queued workers still hold their seats.
    var isActive: Bool { status != "stopped" && status != "error" }
    var isStagnated: Bool { noGainStreak >= 6 && isActive }

    enum CodingKeys: String, CodingKey {
        case driver, model, status, problem, axis, worktree, branch, error
        case agentId = "agent_id"
        case guiAppPath = "gui_app_path"
        case nativeSessionId = "native_session_id"
        case deepLink = "deep_link"
        case resumeCommand = "resume_command"
        case jumpMode = "jump_mode"
        case roleLabel = "role_label"
        case lifecycleMode = "lifecycle_mode"
        case collabMode = "collab_mode"
        case worktreeMode = "worktree_mode"
        case turnCount = "turn_count"
        case noGainStreak = "no_gain_streak"
        case unreadCount = "unread_count"
        case lastTool = "last_tool"
        case lastSummary = "last_summary"
        case contextPercent = "context_percent"
        case lastCommitSha = "last_commit_sha"
        case elapsedSec = "elapsed_sec"
        case lastMsgEpoch = "last_msg_epoch"
        case lastMsgDir = "last_msg_dir"
        case boundaryFlags = "boundary_flags"
        case stuck, guide
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        agentId = try c.decode(String.self, forKey: .agentId)
        driver = try c.decodeIfPresent(String.self, forKey: .driver) ?? ""
        let rawModel = try c.decodeIfPresent(String.self, forKey: .model)?.trimmingCharacters(in: .whitespacesAndNewlines)
        model = (rawModel?.isEmpty == false) ? rawModel : nil
        guiAppPath = try c.decodeIfPresent(String.self, forKey: .guiAppPath) ?? ""
        nativeSessionId = try c.decodeIfPresent(String.self, forKey: .nativeSessionId) ?? ""
        deepLink = try c.decodeIfPresent(String.self, forKey: .deepLink) ?? ""
        resumeCommand = try c.decodeIfPresent(String.self, forKey: .resumeCommand) ?? ""
        jumpMode = try c.decodeIfPresent(String.self, forKey: .jumpMode) ?? "deeplink"
        roleLabel = try c.decodeIfPresent(String.self, forKey: .roleLabel) ?? "worker"
        status = try c.decodeIfPresent(String.self, forKey: .status) ?? "idle"
        lifecycleMode = try c.decodeIfPresent(String.self, forKey: .lifecycleMode) ?? "pooled_session"
        problem = try c.decodeIfPresent(String.self, forKey: .problem) ?? ""
        collabMode = try c.decodeIfPresent(String.self, forKey: .collabMode) ?? "solo"
        axis = try c.decodeIfPresent(String.self, forKey: .axis) ?? ""
        worktree = try c.decodeIfPresent(String.self, forKey: .worktree) ?? ""
        worktreeMode = try c.decodeIfPresent(String.self, forKey: .worktreeMode) ?? "isolated"
        branch = try c.decodeIfPresent(String.self, forKey: .branch) ?? ""
        turnCount = try c.decodeIfPresent(Int.self, forKey: .turnCount) ?? 0
        noGainStreak = try c.decodeIfPresent(Int.self, forKey: .noGainStreak) ?? 0
        unreadCount = try c.decodeIfPresent(Int.self, forKey: .unreadCount) ?? 0
        lastTool = try c.decodeIfPresent(String.self, forKey: .lastTool) ?? ""
        lastSummary = try c.decodeIfPresent(String.self, forKey: .lastSummary) ?? ""
        contextPercent = try c.decodeIfPresent(Int.self, forKey: .contextPercent)
        lastCommitSha = try c.decodeIfPresent(String.self, forKey: .lastCommitSha) ?? ""
        error = try c.decodeIfPresent(String.self, forKey: .error) ?? ""
        elapsedSec = try c.decodeIfPresent(Int.self, forKey: .elapsedSec) ?? 0
        lastMsgEpoch = try c.decodeIfPresent(Double.self, forKey: .lastMsgEpoch) ?? 0
        lastMsgDir = try c.decodeIfPresent(String.self, forKey: .lastMsgDir) ?? ""
        boundaryFlags = try c.decodeIfPresent([String].self, forKey: .boundaryFlags) ?? []
        cache = try AgentCacheUsage.decodeIfPresent(from: decoder)
        stuck = try? c.decodeIfPresent(AgentStuckHot.self, forKey: .stuck)
        guide = try? c.decodeIfPresent(AgentGuideHot.self, forKey: .guide)
    }
}

/// 4.4 P30: why the platform thinks a seat is stuck (older daemons omit it).
struct AgentStuckHot: Codable, Hashable {
    let stuckClass: String
    let signal: String
    let since: String?

    enum CodingKeys: String, CodingKey {
        case signal, since
        case stuckClass = "class"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        stuckClass = try c.decodeIfPresent(String.self, forKey: .stuckClass) ?? ""
        signal = try c.decodeIfPresent(String.self, forKey: .signal) ?? ""
        since = try c.decodeIfPresent(String.self, forKey: .since)
    }

    /// Short badge text for the worker card.
    var badge: String {
        switch stuckClass {
        case "build_loop": return "BUILD"
        case "wa_loop": return "WA"
        case "scale_mismatch": return "SCALE"
        case "plateau": return "FLAT"
        case "no_candidate": return "NO CAND"
        default: return stuckClass.uppercased()
        }
    }
}

/// 4.4 P32: the seat's active guide card; the text stays in the dossier and the inbox.
struct AgentGuideHot: Codable, Hashable {
    let cardId: String
    let cardClass: String
    let status: String

    enum CodingKeys: String, CodingKey {
        case status
        case cardId = "card_id"
        case cardClass = "class"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        cardId = try c.decodeIfPresent(String.self, forKey: .cardId) ?? ""
        cardClass = try c.decodeIfPresent(String.self, forKey: .cardClass) ?? ""
        status = try c.decodeIfPresent(String.self, forKey: .status) ?? ""
    }
}
