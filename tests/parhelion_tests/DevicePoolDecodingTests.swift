import XCTest
@testable import Parhelion

final class DevicePoolDecodingTests: XCTestCase {
    func testSameHarnessResponsesDecodeAcrossCLIVersions() async throws {
        let legacy = Data(#"{"active_driver":"codex","diagnostics":null}"#.utf8)
        let old = try await DaemonClient.decodeOffMain(DriverDoctorResponse.self, from: legacy)
        XCTAssertFalse(old.allowSameHarnessWorkers)
        XCTAssertTrue(old.diagnostics.isEmpty)

        let current = Data("""
        {"active_driver":"codex","allow_same_harness_workers":true,
         "diagnostics":[{"kind":"codex","protocol":"app-server","available":false}]}
        """.utf8)
        let new = try await DaemonClient.decodeOffMain(DriverDoctorResponse.self, from: current)
        XCTAssertTrue(new.allowSameHarnessWorkers)
        XCTAssertEqual(new.diagnostics.first?.protocolName, "app-server")
        XCTAssertEqual(new.diagnostics.first?.available, false)

        let disabled = Data(#"{"ok":true,"allow_same_harness_workers":false}"#.utf8)
        let result = try await DaemonClient.decodeOffMain(DriverSameHarnessResponse.self, from: disabled)
        XCTAssertEqual(result.allowSameHarnessWorkers, false)
        let rejected = Data(#"{"ok":false,"error":"not saved"}"#.utf8)
        let failure = try await DaemonClient.decodeOffMain(DriverSameHarnessResponse.self, from: rejected)
        XCTAssertNil(failure.allowSameHarnessWorkers)
        XCTAssertEqual(failure.error, "not saved")
    }

    func testJudgeAccountSlotDecodesWithOrWithoutKeychainStatus() throws {
        let decoder = JSONDecoder()
        let status: [String: Any] = [
            "id": "teammate-3", "label": "Teammate", "enabled": true, "is_primary": false,
            "logged_in": false, "session_file": "teammate-3.json"
        ]
        let legacy = try decoder.decode(JudgeAccountSlot.self, from: JSONSerialization.data(withJSONObject: status))
        XCTAssertNil(legacy.hasSavedPassword)
        XCTAssertNil(legacy.lastRefreshError)

        let updated = status.merging(
            ["has_saved_password": true, "last_refresh_error": "Sign in manually."], uniquingKeysWith: { _, new in new }
        )
        let current = try decoder.decode(JudgeAccountSlot.self, from: JSONSerialization.data(withJSONObject: updated))
        XCTAssertEqual(current.hasSavedPassword, true)
        XCTAssertEqual(current.lastRefreshError, "Sign in manually.")
    }

    func testHotFramesDecodeWithOrWithoutHostRole() throws {
        let decoder = JSONDecoder()
        let legacy = Data(#"{"host":"device-one","primary":true,"stream_connected":true}"#.utf8)
        let current = Data(#"{"host":"compute-one","host_role":"cpu","primary":false,"stream_connected":true}"#.utf8)
        XCTAssertNil(try decoder.decode(DeviceHostFrame.self, from: legacy).hostRole)
        XCTAssertEqual(try decoder.decode(DeviceHostFrame.self, from: current).hostRole, "cpu")
    }

    func testSSHAndCANNLabDecodeLegacyAndCPUPools() async throws {
        let legacy = Data(#"{"active_host":"device-one","hosts":[]}"#.utf8)
        let current = Data("""
        {"active_host":"device-one","cpu_pool":["compute-one"],"hosts":[
          {"alias":"compute-one","hostname":"compute.example.invalid","port":22,"user":"developer",
           "identity_file":"","host_role":"cpu","in_cpu_pool":true}
        ]}
        """.utf8)
        let oldSSH = try await DaemonClient.decodeOffMain(SSHHostListResponse.self, from: legacy)
        XCTAssertNil(oldSSH.cpuPool)
        let decoded = try await DaemonClient.decodeOffMain(SSHHostListResponse.self, from: current)
        XCTAssertEqual(decoded.cpuPool, ["compute-one"])
        XCTAssertEqual(decoded.hosts.first?.hostRole, "cpu")
        XCTAssertEqual(decoded.hosts.first?.inCpuPool, true)

        let status = ["ok": true, "active_host": "device-one", "pool": ["device-one"],
                      "accounts": [], "external_ssh_hosts": [], "polls": []] as [String: Any]
        let legacyStatus = try JSONSerialization.data(withJSONObject: status)
        let oldStatus = try await DaemonClient.decodeOffMain(CANNLabStatusResponse.self, from: legacyStatus)
        XCTAssertNil(oldStatus.cpuPool)
        let currentStatus = try JSONSerialization.data(withJSONObject: status.merging(
            ["cpu_pool": ["compute-one"]], uniquingKeysWith: { _, new in new }
        ))
        let newStatus = try await DaemonClient.decodeOffMain(CANNLabStatusResponse.self, from: currentStatus)
        XCTAssertEqual(newStatus.cpuPool, ["compute-one"])
    }

    func testCANNLabPollDecodesWithOrWithoutLiveFields() async throws {
        func decodePoll(_ poll: [String: Any]) async throws -> CANNLabPollJob {
            let data = try JSONSerialization.data(withJSONObject: [
                "ok": true, "active_host": "device-one", "pool": ["device-one"],
                "accounts": [], "external_ssh_hosts": [], "polls": [poll]
            ])
            let response = try await DaemonClient.decodeOffMain(CANNLabStatusResponse.self, from: data)
            return try XCTUnwrap(response.polls.first)
        }

        let status: [String: Any] = [
            "id": "poll-1234567890", "account_id": "acct-1", "env_id": "env-1", "env_name": "CANNLab CPU",
            "state": "polling", "attempt": 42, "interval_sec": 1, "max_attempts": 0,
            "timeout_sec": 10800, "auto_connect": true
        ]
        let legacy = try await decodePoll(status)
        XCTAssertNil(legacy.phase)
        XCTAssertNil(legacy.phaseMessage)
        XCTAssertNil(legacy.envStatus)
        XCTAssertNil(legacy.bootRollbacks)
        XCTAssertNil(legacy.cpuPool)

        let current = status.merging([
            "phase": "booting", "phase_message": "启动已受理，监控开机...", "env_status": "BOOTING",
            "boot_rollbacks": 2, "cpu_pool": true
        ], uniquingKeysWith: { _, new in new })
        let poll = try await decodePoll(current)
        XCTAssertEqual(poll.phase, "booting")
        XCTAssertEqual(poll.phaseMessage, "启动已受理，监控开机...")
        XCTAssertEqual(poll.envStatus, "BOOTING")
        XCTAssertEqual(poll.bootRollbacks, 2)
        XCTAssertEqual(poll.cpuPool, true)
    }

    func testCold3ReadsPublishedAliasesWithoutKeyCollisions() async throws {
        let canonical = #""warm_median_us":8.0"#
        let alternates = #""warmMedianUs":91.0,"warm__median_us":92.0"#
        for warm in ["\(canonical),\(alternates)", "\(alternates),\(canonical)"] {
            let data = Data("""
            {"title":"Demo","sha":"abc","status":"ok","metrics":{
              "cold_3run_mean_us":12.0, "cold3RunMeanUs":90.0, \(warm),
              "bimodal_spike_detected":true, "explicit_cold3_cases":1, "has_telemetry":true,
              "spike_cases":[{"case":"sample","caseName":"alternate","run1_us":12,
                              "run2_us":8,"run3_us":8,"ratio":1.5,"diff_us":4}]
            },"alerts":[{"code":"sample","severity":"info","message":"cold tax",
                          "suggestedKbTags":["alternate"],"suggested_kb_tags":["canonical"]}]}
            """.utf8)
            let result = try await DaemonClient.decodeOffMain(Cold3Result.self, from: data)
            XCTAssertEqual(result.metrics.cold3RunMeanUs, 12)
            XCTAssertEqual(result.metrics.warmMedianUs, 8)
            XCTAssertEqual(result.metrics.spikeCases.first?.caseName, "sample")
            XCTAssertEqual(result.alerts.first?.suggestedKbTags, ["canonical"])
        }
    }

    func testSimDigestSummaryDecodesStatusAndIncompatFlag() throws {
        let raw = Data("""
        {"summary":{"status":"FAIL","elapsed_sec":14.3,"host":"compute-one","incompat":true},
         "hint":"CPU TmSim incompatibility"}
        """.utf8)
        let digest = try JSONDecoder().decode(TestRunDigest.self, from: raw)
        XCTAssertNil(digest.summary?.passed)
        XCTAssertNil(digest.summary?.total)
        XCTAssertEqual(digest.summary?.status, "FAIL")
        XCTAssertEqual(digest.summary?.host, "compute-one")
        XCTAssertEqual(digest.summary?.incompat, true)
        XCTAssertEqual(digest.hint, "CPU TmSim incompatibility")
    }
}
