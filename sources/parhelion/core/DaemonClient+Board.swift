import Foundation

extension DaemonClient {
    func fetchBoardMessages(
        workspace: String, host: String, scope: String, tag: String? = nil,
        before: Int? = nil, limit: Int = 40
    ) async throws -> BoardMessagesResponse {
        var query = [
            URLQueryItem(name: "scope", value: scope),
            URLQueryItem(name: "tail", value: "true"),
            URLQueryItem(name: "limit", value: String(limit)),
        ]
        if let tag { query.append(URLQueryItem(name: "tags", value: tag)) }
        if let before { query.append(URLQueryItem(name: "before", value: String(before))) }
        let data = try await requestAuthedData(
            method: "GET", path: "/v1/board/messages", queryItems: query,
            workspace: workspace, host: host, timeout: 6
        )
        return try await Self.decodeOffMain(BoardMessagesResponse.self, from: data)
    }

    func postBoardMessage(
        workspace: String, host: String, scope: String, tag: String, body: String, mentions: [String]
    ) async throws -> BoardPostResponse {
        let data = try await requestAuthedData(
            method: "POST", path: "/v1/board/post",
            body: ["scope": scope, "tag": tag, "body": body, "mentions": mentions],
            workspace: workspace, host: host, timeout: 8
        )
        return try await Self.decodeOffMain(BoardPostResponse.self, from: data)
    }
}
