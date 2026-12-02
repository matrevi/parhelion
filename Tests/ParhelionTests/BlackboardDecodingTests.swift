import Foundation
import XCTest
@testable import Parhelion

final class BlackboardDecodingTests: XCTestCase {
    func testBoardSequenceDefaultsForOlderDaemons() throws {
        let decoder = JSONDecoder()
        let old = try decoder.decode(AgentMeshHotState.self, from: Data(#"{"orchestrator":{},"latest_seq":12}"#.utf8))
        let new = try decoder.decode(AgentMeshHotState.self,
                                     from: Data(#"{"orchestrator":{},"latest_seq":12,"board_latest_seq":43}"#.utf8))

        XCTAssertEqual(old.boardLatestSeq, 0)
        XCTAssertEqual(new.boardLatestSeq, 43)
        XCTAssertEqual(new.latestSeq, 12)
    }

    func testReceiptDecodesTimingPairsAndDrift() throws {
        let payload = Data("""
        {"ok":true,"latest_seq":8,"messages":[{
            "seq":8,"scope":"TestOp","tag":"RECEIPT","author_id":"platform","author_role":"platform",
            "mentions":["@TestOp:reviewer","@orchestrator"],"body":"Pass · DRIFT_ALERT",
            "meta":{"sha":"1234567890","submission_id":245,"drift_alerts":["01"],"per_case":[
                {"case_id":"01","online_us":9,"same_sha_local_us":3,"drift_ratio":3,
                 "board_best_us":8,"tbest_us":2,"drift_alert":true},
                {"case_id":"02","online_us":null,"same_sha_local_us":12,"tbest_us":11}
            ]}
        }]}
        """.utf8)
        let result = try JSONDecoder().decode(BoardMessagesResponse.self, from: payload)
        let card = try XCTUnwrap(result.messages.first)
        XCTAssertEqual(result.latestSeq, card.id)
        XCTAssertEqual(card.mentions.first, "@TestOp:reviewer")
        XCTAssertEqual(card.meta?.submissionId?.text, "245")
        XCTAssertEqual(card.meta?.perCase?.first?.driftRatio, 3)
        XCTAssertNil(card.meta?.perCase?.last?.onlineUs)
        XCTAssertTrue(card.hasDriftAlert)
    }

    func testPostDecodesQueuedTargetsAndCustomMetadata() throws {
        let payload = Data("""
        {"ok":true,"seq":9,"woken_targets":[],"queued_targets":["cod-a"],"message":{
            "seq":9,"scope":"global","tag":"INSIGHT","author_id":"admin","author_role":"orchestrator",
            "mentions":["@cod-a"],"body":"Compare case A","meta":{"suite_version":"draft","extra":[1,2]}
        }}
        """.utf8)
        let result = try JSONDecoder().decode(BoardPostResponse.self, from: payload)
        XCTAssertEqual(result.queuedTargets, ["cod-a"])
        XCTAssertEqual(result.seq, result.message.seq)
        XCTAssertNil(result.message.meta?.suiteVersion)
        XCTAssertFalse(result.message.hasDriftAlert)
    }

    func testGateModesDecodeFromSchedulerSwitches() throws {
        let decoder = JSONDecoder()
        let old = try decoder.decode(GateSwitchValues.self, from: Data(#"{"low_gain_min_prob":0.6}"#.utf8))
        let new = try decoder.decode(GateSwitchValues.self, from: Data(#"{"submit_mode":"reviewer_gate"}"#.utf8))
        XCTAssertNil(old.submitMode)
        XCTAssertEqual(new.submitMode.flatMap(SubmitGateMode.init(rawValue:)), .reviewer)
    }
}
