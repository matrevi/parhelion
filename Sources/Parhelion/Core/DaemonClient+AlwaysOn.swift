import Foundation

extension DaemonClient {
    func fetchOutbox(
        workspace: String, host: String, unackedOnly: Bool = true, limit: Int = 40
    ) async throws -> OutboxResponse {
        let data = try await requestAuthedData(
            method: "GET", path: "/v1/outbox",
            queryItems: [
                URLQueryItem(name: "since_seq", value: "0"),
                URLQueryItem(name: "unacked_only", value: unackedOnly ? "1" : "0"),
                URLQueryItem(name: "limit", value: String(limit)),
            ],
            workspace: workspace, host: host
        )
        let response = try await Self.decodeOffMain(OutboxResponse.self, from: data)
        try Self.requireAlwaysOnSuccess(response.ok)
        return response
    }

    func ackOutbox(
        workspace: String, host: String, seqs: [Int] = [], ackAll: Bool = false
    ) async throws {
        let body: [String: Any] = ackAll ? ["ack_all": true] : ["seqs": seqs]
        let data = try await requestAuthedData(
            method: "POST", path: "/v1/outbox/ack", body: body,
            workspace: workspace, host: host
        )
        let response = try await Self.decodeOffMain(OutboxAckResponse.self, from: data)
        try Self.requireAlwaysOnSuccess(response.ok)
    }

    func fetchApprovals(
        workspace: String, host: String, status: String = "pending", problem: String = ""
    ) async throws -> ApprovalsResponse {
        let data = try await requestAuthedData(
            method: "GET", path: "/v1/approvals",
            queryItems: [
                URLQueryItem(name: "status", value: status),
                URLQueryItem(name: "problem", value: problem),
            ],
            workspace: workspace, host: host
        )
        let response = try await Self.decodeOffMain(ApprovalsResponse.self, from: data)
        try Self.requireAlwaysOnSuccess(response.ok)
        return response
    }

    func resolveApproval(
        workspace: String, host: String, approvalId: String, decision: String, note: String = ""
    ) async throws {
        let segmentCharacters = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-._~"))
        guard !approvalId.isEmpty,
              let encoded = approvalId.addingPercentEncoding(withAllowedCharacters: segmentCharacters) else {
            throw DaemonClientError.daemonUnavailable("Missing approval ID")
        }
        let data = try await requestAuthedData(
            method: "POST", path: "/v1/approvals/\(encoded)/resolve",
            body: ["decision": decision, "note": note],
            workspace: workspace, host: host
        )
        let response = try await Self.decodeOffMain(ApprovalResolutionResponse.self, from: data)
        try Self.requireAlwaysOnSuccess(response.ok)
        if let actual = response.approval?.decision, !actual.isEmpty, actual != decision {
            throw DaemonClientError.daemonUnavailable("Approval already resolved as \(actual)")
        }
    }

    func fetchWarRoom(workspace: String, host: String, problem: String) async throws -> WarRoomResponse {
        let data = try await requestAuthedData(
            method: "GET", path: "/v1/war-room",
            queryItems: [URLQueryItem(name: "problem", value: problem)],
            workspace: workspace, host: host
        )
        let response = try await Self.decodeOffMain(WarRoomResponse.self, from: data)
        try Self.requireAlwaysOnSuccess(response.ok)
        return response
    }

    func triggerDream(
        workspace: String, host: String, problem: String, reason: String = "manual"
    ) async throws -> DreamRunResponse {
        let data = try await requestAuthedData(
            method: "POST", path: "/v1/dream", body: ["problem": problem, "reason": reason],
            workspace: workspace, host: host
        )
        let response = try await Self.decodeOffMain(DreamRunResponse.self, from: data)
        try Self.requireAlwaysOnSuccess(response.ok)
        return response
    }

    private static func requireAlwaysOnSuccess(_ ok: Bool) throws {
        guard ok else {
            throw DaemonClientError.daemonUnavailable("Daemon returned ok=false for the Always-On request")
        }
    }
}

private struct OutboxAckResponse: Decodable {
    let ok: Bool
    let acked: Int

    enum CodingKeys: String, CodingKey { case ok, acked }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        acked = try c.decodeIfPresent(Int.self, forKey: .acked) ?? 0
    }
}

private struct ApprovalResolutionResponse: Decodable {
    let ok: Bool
    let approval: PendingApprovalModel?

    enum CodingKeys: String, CodingKey { case ok, approval }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        ok = try c.decodeIfPresent(Bool.self, forKey: .ok) ?? false
        approval = try c.decodeIfPresent(PendingApprovalModel.self, forKey: .approval)
    }
}
