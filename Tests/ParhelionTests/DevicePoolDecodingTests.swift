import XCTest
@testable import Parhelion

final class DevicePoolDecodingTests: XCTestCase {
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

    func testSSHAndCANNLabDecodeLegacyAndCPUPools() throws {
        let decoder = JSONDecoder()
        let legacy = Data(#"{"active_host":"device-one","hosts":[]}"#.utf8)
        let current = Data("""
        {"active_host":"device-one","cpu_pool":["compute-one"],"hosts":[
          {"alias":"compute-one","hostname":"compute.example.invalid","port":22,"user":"developer",
           "identity_file":"","host_role":"cpu","in_cpu_pool":true}
        ]}
        """.utf8)
        XCTAssertNil(try decoder.decode(SSHHostListResponse.self, from: legacy).cpuPool)
        let decoded = try decoder.decode(SSHHostListResponse.self, from: current)
        XCTAssertEqual(decoded.cpuPool, ["compute-one"])
        XCTAssertEqual(decoded.hosts.first?.hostRole, "cpu")
        XCTAssertEqual(decoded.hosts.first?.inCpuPool, true)

        let status = ["ok": true, "active_host": "device-one", "pool": ["device-one"],
                      "accounts": [], "external_ssh_hosts": [], "polls": []] as [String: Any]
        let legacyStatus = try JSONSerialization.data(withJSONObject: status)
        XCTAssertNil(try decoder.decode(CANNLabStatusResponse.self, from: legacyStatus).cpuPool)
        let currentStatus = try JSONSerialization.data(withJSONObject: status.merging(
            ["cpu_pool": ["compute-one"]], uniquingKeysWith: { _, new in new }
        ))
        XCTAssertEqual(try decoder.decode(CANNLabStatusResponse.self, from: currentStatus).cpuPool, ["compute-one"])
    }

    func testCANNLabPollDecodesWithOrWithoutLiveFields() throws {
        let decoder = JSONDecoder()
        let status: [String: Any] = [
            "id": "poll-1234567890", "account_id": "acct-1", "env_id": "env-1", "env_name": "CANNLab CPU",
            "state": "polling", "attempt": 42, "interval_sec": 1, "max_attempts": 0,
            "timeout_sec": 10800, "auto_connect": true
        ]
        let legacy = try decoder.decode(CANNLabPollJob.self, from: JSONSerialization.data(withJSONObject: status))
        XCTAssertNil(legacy.phase)
        XCTAssertNil(legacy.phaseMessage)
        XCTAssertNil(legacy.envStatus)
        XCTAssertNil(legacy.bootRollbacks)
        XCTAssertNil(legacy.cpuPool)

        let current = status.merging([
            "phase": "booting", "phase_message": "启动已受理，监控开机...", "env_status": "BOOTING",
            "boot_rollbacks": 2, "cpu_pool": true
        ], uniquingKeysWith: { _, new in new })
        let poll = try decoder.decode(CANNLabPollJob.self, from: JSONSerialization.data(withJSONObject: current))
        XCTAssertEqual(poll.phase, "booting")
        XCTAssertEqual(poll.phaseMessage, "启动已受理，监控开机...")
        XCTAssertEqual(poll.envStatus, "BOOTING")
        XCTAssertEqual(poll.bootRollbacks, 2)
        XCTAssertEqual(poll.cpuPool, true)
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
