import Foundation

struct FastAlert: Decodable, Identifiable, Hashable {
    var id: String { "\(code)-\(message)" }
    let code: String
    let severity: String
    let metric: String?
    let value: Double?
    let threshold: Double?
    let message: String
    let suggestedKbTags: [String]?
}

struct ElfGuardMetrics: Decodable, Hashable {
    let kernelOCount: Int?
    let kernelOMaxBytes: Int?
    let kernelOSumBytes: Int?
    let kernelOMaxTextBytes: Int?
    let phaseACpuSec: Double?
    let templateInstantiationCount: Int?
    let templateSource: String?
    let hasTelemetry: Bool
}

struct ElfGuardResult: SnakeCaseResponse, Identifiable, Hashable {
    var id: String { title }
    let title: String
    let sha: String
    let status: String
    let metrics: ElfGuardMetrics
    let alerts: [FastAlert]
}

struct Cold3SpikeCase: Decodable, Identifiable, Hashable {
    var id: String { caseName }
    let caseName: String
    let run1Us: Double
    let run2Us: Double
    let run3Us: Double
    let ratio: Double
    let diffUs: Double

    enum CodingKeys: String, CodingKey {
        case ratio
        case caseName = "case"
        case run1Us, run2Us, run3Us, diffUs
    }
}

struct Cold3Metrics: Decodable, Hashable {
    let firstIterUs: Double?
    let cold3RunMeanUs: Double?
    let warmMedianUs: Double?
    let coldTaxUs: Double?
    let coldSpreadMedianUs: Double?
    let bimodalSpikeDetected: Bool
    let explicitCold3Cases: Int
    let spikeCases: [Cold3SpikeCase]
    let hasTelemetry: Bool

    enum CodingKeys: String, CodingKey {
        case firstIterUs
        case cold3RunMeanUs = "cold_3run_mean_us"
        case warmMedianUs, coldTaxUs, coldSpreadMedianUs
        case bimodalSpikeDetected, explicitCold3Cases, spikeCases, hasTelemetry
    }
}

struct Cold3Result: SnakeCaseResponse, Identifiable, Hashable {
    var id: String { title }
    let title: String
    let sha: String
    let status: String
    let metrics: Cold3Metrics
    let alerts: [FastAlert]
}

struct PmuSummaryMetrics: Decodable, Hashable {
    let aivVecRatio: Double?
    let aivMte2Ratio: Double?
    let aivMte3Ratio: Double?
    let aivScalarRatio: Double?
    let bankConflictRatio: Double?
    let aivUbBankConflict: Double?
    let samples: Int
}

struct PmuBucketRow: Decodable, Identifiable, Hashable {
    var id: String { bucket }
    let bucket: String
    let stratum: String
    let oursUs: Double
    let torchUs: Double?
    let ratioVsTorch: Double?
    let wHat: Double?
    let headroomScore: Double
}

struct PmuSubGuard<M: Decodable & Hashable>: Decodable, Hashable {
    let status: String
    let metrics: M
    let alerts: [FastAlert]
}

struct PmuTorchCard: SnakeCaseResponse, Hashable {
    let title: String
    let sha: String
    let runtimeSoc: String?
    let dominantBottleneck: String
    let pmu: PmuSummaryMetrics
    let buckets: [PmuBucketRow]
    let topBuckets: [PmuBucketRow]
    let elfGuard: PmuSubGuard<ElfGuardMetrics>?
    let cold3: PmuSubGuard<Cold3Metrics>?
    let suggestedKbTags: [String]
    let markdownCard: String
}
