import Foundation

struct BreakthroughEntry: Decodable, Identifiable, Hashable {
    let id: String
    let problem: String
    let difficulty: Int
    let sha: String
    let baselineSha: String?
    let timestamp: String
    let scoreBefore: Double
    let scoreAfter: Double
    let deltaRaw: Double
    let deltaWeighted: Double
    let status: String
    let category: String
    let tags: [String]
    let title: String
    let bottleneck: String
    let mechanisms: [String]
    let precisionGuard: String
    let transferableRule: String
    let docPath: String
    let absDocPath: String?
    let markdown: String?

    var shortSha: String { String(sha.prefix(7)) }
}

struct BreakthroughCatalogResponse: SnakeCaseResponse {
    let threshold: Double
    let directory: String
    let entries: [BreakthroughEntry]
}
