import Foundation

struct SubmissionQueueItem: Codable, Identifiable, Hashable {
    let id: String
    let kind: String
    let title: String
    let difficulty: Int
    let sha: String
    let shortSha: String
    let note: String
    let detail: String?
    let submissionId: String?
    let queuedAt: String
    let finishedAt: String?
    let badge: String
    let rawStatus: String
    let currentScore: Double
    let priorScore: Double?
    let estimatedScore: Double?
    let actualScore: Double?
    let scoreUpperBound: Double?
    let scoreSource: String?
    let deltaScore: Double?
    let breakthroughDelta: Double?
    let isBreakthrough: Bool?
    let experienceId: String?
    let wsptPriority: Double
    let gates: GateBreakdown
    let canApprove: Bool
    let canSkip: Bool
    let canRestore: Bool
    /// Rejected uploads: the judge's own message, and the last line of the local error (4.1 #11).
    let judgeMessage: String?
    let localError: String?
    /// Escape-lock next step from the gate (4.1 #12).
    let nextStep: String?
    /// Rank in the problem's top-3 candidate archive (R12), when the SHA is in it.
    let archiveRank: Int?

    /// What a card shows: the judge's message, else the local error's last line, else the note.
    var displayNote: String {
        if let msg = judgeMessage, !msg.isEmpty { return msg }
        if let err = localError, !err.isEmpty { return err }
        return note
    }

    var cardDisplayNote: String {
        displayNote.components(separatedBy: " · [S2:").first ?? displayNote
    }

    enum CodingKeys: String, CodingKey {
        case id, kind, title, difficulty, sha, note, detail, badge, gates
        case shortSha = "short_sha"
        case submissionId = "submission_id"
        case queuedAt = "queued_at"
        case finishedAt = "finished_at"
        case rawStatus = "raw_status"
        case currentScore = "current_score"
        case priorScore = "prior_score"
        case estimatedScore = "estimated_score"
        case actualScore = "actual_score"
        case scoreUpperBound = "score_upper_bound"
        case scoreSource = "score_source"
        case deltaScore = "delta_score"
        case breakthroughDelta = "breakthrough_delta"
        case isBreakthrough = "is_breakthrough"
        case experienceId = "experience_id"
        case wsptPriority = "wspt_priority"
        case canApprove = "can_approve"
        case canSkip = "can_skip"
        case canRestore = "can_restore"
        case judgeMessage = "judge_message"
        case localError = "local_error"
        case nextStep = "next_step"
        case archiveRank = "archive_rank"
    }
}

struct JumpSubmitResult: Sendable {
    let ok: Bool
    let message: String
    let isDuplicateOrMutex: Bool

    static func parse(from data: Data, problem: String, sha: String) -> JumpSubmitResult {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return JumpSubmitResult(ok: false, message: "提交启动失败", isDuplicateOrMutex: false)
        }
        let ok = (obj["ok"] as? Bool) ?? false
        let err = (obj["error"] as? String) ?? "已启动提交"
        let dupFlags = [
            "duplicate_inflight",
            "duplicate_terminal",
            "duplicate_recent_outcome",
            "duplicate_sync_error",
            "operator_inflight",
            "operator_inflight_mutex",
        ]
        let isDup = dupFlags.contains { (obj[$0] as? Bool) == true }
        return JumpSubmitResult(
            ok: ok,
            message: ok ? "已提交 \(problem) (\(String(sha.prefix(7)))) 至发送通道" : err,
            isDuplicateOrMutex: isDup
        )
    }
}
