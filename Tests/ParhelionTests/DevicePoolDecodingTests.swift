import XCTest
@testable import Parhelion

final class DevicePoolDecodingTests: XCTestCase {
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
}
