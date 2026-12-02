import Foundation

struct DieLockInfo: Codable, Identifiable {
    var id: Int { die }
    let die: Int
    let lockPath: String
    let state: String
    let holderPid: Int?
    let problem: String?
    let sha: String?
    let shortSha: String?
    let stage: String?
    let elapsedSec: Int?

    enum CodingKeys: String, CodingKey {
        case die, state, problem, sha, stage
        case lockPath = "lock_path"
        case holderPid = "holder_pid"
        case shortSha = "short_sha"
        case elapsedSec = "elapsed_sec"
    }
}

struct NpuCaseProgress: Codable, Hashable {
    let index: Int
    let total: Int
    let phase: String?
    let repetition: Int?
    let repeats: Int?
    let part: Int?
    let parts: Int?
    var startedEpoch: Double?
    var timeoutSec: Int?

    enum CodingKeys: String, CodingKey {
        case index, total, phase, repeats, part, parts
        case repetition = "repeat"
        case startedEpoch = "started_epoch"
        case timeoutSec = "timeout_sec"
    }
}

struct NpuTaskItem: Codable, Identifiable {
    let runId: String?
    let caseProgress: NpuCaseProgress?
    /// Device host the task runs on, filled in by the client when it merges several hosts' tasks.
    var host: String? = nil
    var id: String { "\(host ?? "")#\(pid)-\(state)-\(problem ?? "")" }
    let pid: Int
    let die: Int?
    let state: String
    let stage: String
    let lane: String?
    let isBackfill: Bool?
    let problem: String?
    let sha: String?
    let shortSha: String?
    let difficulty: Int?
    let wsptPriority: Double?
    let wsptTag: String?
    let elapsedSec: Int?
    let estimatedWaitSec: Int?
    let boosted: Bool?
    let detail: String
    let subprocesses: Int

    var isBackfillTask: Bool {
        if isBackfill == true { return true }
        if lane?.uppercased() == "B0" { return true }
        return stage.uppercased().hasPrefix("BACKFILL")
    }

    enum CodingKeys: String, CodingKey {
        case pid, die, state, stage, lane, problem, sha, difficulty, boosted, detail, subprocesses
        case runId = "run_id"
        case caseProgress = "case_progress"
        case isBackfill = "is_backfill"
        case shortSha = "short_sha"
        case wsptPriority = "wspt_priority"
        case wsptTag = "wspt_tag"
        case elapsedSec = "elapsed_sec"
        case estimatedWaitSec = "estimated_wait_sec"
    }
}
