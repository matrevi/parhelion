import Foundation
import XCTest
@testable import Parhelion

final class AlwaysOnDecodingTests: XCTestCase {
    func testHotMeshDecodesPoolCountsAndWorkerLifecycles() throws {
        let json = """
        {
          "ok": true,
          "agent_mesh": {
            "orchestrator": {},
            "concurrency_pool": {
              "total_active": 2, "total_queued": 1, "total_limit": 3,
              "buckets": [{
                "key": "codex:gpt-6.2-sol", "driver": "codex", "model": "gpt-6.2-sol",
                "active": 2, "queued": 1, "limit": 3, "max_limit": 6,
                "cooldown_remaining_sec": 14.5, "rate_limit_hits": 4
              }]
            },
            "outbox_unacked_count": 5,
            "pending_approvals_count": 2,
            "external_workers": [
              {"agent_id":"reviewer-a","status":"sleeping","lifecycle_mode":"sleep_wake","pid":null},
              {"agent_id":"architect-a","status":"queued","lifecycle_mode":"pooled_session"}
            ]
          }
        }
        """
        let response = try decode(AgentMeshResponse.self, json)
        let mesh = try XCTUnwrap(response.agentMesh)
        let pool = try XCTUnwrap(mesh.concurrencyPool)
        let bucket = try XCTUnwrap(pool.buckets.first)
        XCTAssertEqual(pool.totalActive, 2)
        XCTAssertEqual(pool.totalQueued, 1)
        XCTAssertEqual(pool.totalLimit, 3)
        XCTAssertEqual(bucket.id, "codex:gpt-6.2-sol")
        XCTAssertEqual(bucket.driver, "codex")
        XCTAssertEqual(bucket.model, "gpt-6.2-sol")
        XCTAssertEqual(bucket.active, 2)
        XCTAssertEqual(bucket.queued, 1)
        XCTAssertEqual(bucket.limit, 3)
        XCTAssertEqual(bucket.maxLimit, 6)
        XCTAssertEqual(bucket.cooldownRemainingSec, 14.5)
        XCTAssertEqual(bucket.rateLimitHits, 4)
        XCTAssertEqual(mesh.outboxUnackedCount, 5)
        XCTAssertEqual(mesh.pendingApprovalsCount, 2)

        XCTAssertEqual(mesh.workers.count, 2)
        let sleeping = try XCTUnwrap(mesh.workers.first)
        let queued = try XCTUnwrap(mesh.workers.last)
        XCTAssertEqual(sleeping.lifecycleMode, "sleep_wake")
        XCTAssertEqual(queued.lifecycleMode, "pooled_session")
        XCTAssertTrue(sleeping.isSleeping)
        XCTAssertFalse(sleeping.isQueued)
        XCTAssertTrue(queued.isQueued)
        XCTAssertFalse(queued.isSleeping)
        for worker in mesh.workers {
            XCTAssertTrue(worker.isActive)
            XCTAssertFalse(worker.isLive)
        }
    }

    func testLegacyWorkersAndAbsentAlwaysOnFields() throws {
        let mesh = try decode(AgentMeshHotState.self, """
        {
          "orchestrator": {},
          "workers": [
            {"agent_id":"old-worker","status":"working"},
            {"agent_id":"stopped-worker","status":"stopped"},
            {"agent_id":"error-worker","status":"error","lifecycle_mode":null}
          ]
        }
        """)

        XCTAssertNil(mesh.concurrencyPool)
        XCTAssertEqual(mesh.outboxUnackedCount, 0)
        XCTAssertEqual(mesh.pendingApprovalsCount, 0)
        XCTAssertEqual(mesh.workers.map(\.lifecycleMode), Array(repeating: "pooled_session", count: 3))
        XCTAssertEqual(mesh.workers.map(\.isActive), [true, false, false])
        XCTAssertEqual(mesh.workers.map(\.isLive), [true, false, false])
        XCTAssertFalse(mesh.workers.contains { $0.isQueued || $0.isSleeping })

        let roundTrip = try JSONDecoder().decode(AgentMeshHotState.self, from: JSONEncoder().encode(mesh))
        XCTAssertEqual(mesh, roundTrip)
    }

    func testMissingAndNullNestedPoolFields() throws {
        let mesh = try decode(AgentMeshHotState.self, """
        {
          "orchestrator": {},
          "external_workers": null,
          "workers": [{"agent_id":"legacy","lifecycle_mode":null}],
          "outbox_unacked_count": null,
          "pending_approvals_count": null,
          "concurrency_pool": {"total_active":null,"buckets":[{"driver":"codex","limit":2}]}
        }
        """)
        XCTAssertEqual(mesh.workers.first?.id, "legacy")
        XCTAssertEqual(mesh.workers.first?.lifecycleMode, "pooled_session")
        XCTAssertEqual(mesh.outboxUnackedCount, 0)
        XCTAssertEqual(mesh.pendingApprovalsCount, 0)
        XCTAssertEqual(mesh.concurrencyPool?.totalActive, 0)
        XCTAssertEqual(mesh.concurrencyPool?.totalQueued, 0)
        XCTAssertEqual(mesh.concurrencyPool?.totalLimit, 0)
        let bucket = try XCTUnwrap(mesh.concurrencyPool?.buckets.first)
        XCTAssertEqual(bucket.key, "codex:")
        XCTAssertEqual(bucket.maxLimit, 2)
        XCTAssertEqual(bucket.cooldownRemainingSec, 0)
        XCTAssertEqual(bucket.rateLimitHits, 0)
    }

    func testOutboxDecodesAcknowledgementsAndCursor() throws {
        let response = try decode(OutboxResponse.self, """
        {
          "ok":true,"unacked_count":2,"latest_seq":9,
          "events":[
            {"seq":7,"severity":"warning","category":"ESCAPE_DETECTED","problem":"TestOp",
             "title":"Escape detected","body":"An online receipt regressed.",
             "acknowledged_at":"","created_at":"2026-12-02T10:00:00Z"},
            {"seq":8,"category":"OFFICIAL_RECEIPT","acknowledged_at":"2026-12-02T10:01:00Z"},
            {"seq":9,"acknowledged_at":null}
          ]
        }
        """)
        XCTAssertTrue(response.ok)
        XCTAssertEqual(response.unackedCount, 2)
        XCTAssertEqual(response.latestSeq, 9)
        let event = try XCTUnwrap(response.events.first)
        XCTAssertEqual(event.id, 7)
        XCTAssertEqual(event.severity, "warning")
        XCTAssertEqual(event.category, "ESCAPE_DETECTED")
        XCTAssertEqual(event.problem, "TestOp")
        XCTAssertEqual(event.title, "Escape detected")
        XCTAssertEqual(event.body, "An online receipt regressed.")
        XCTAssertEqual(event.createdAt, "2026-12-02T10:00:00Z")
        XCTAssertEqual(event.acknowledgedAt, "")
        XCTAssertEqual(response.events.map(\.isAcked), [false, true, false])
    }

    func testApprovalsDecodeTicketDetails() throws {
        let response = try decode(ApprovalsResponse.self, """
        {
          "ok":true,"pending_count":1,"approvals":[{
            "approval_id":"apr-0123456789","problem":"TestOp","sha":"0123456789abcdef",
            "action":"reviewer_gate_submit","risk_code":"ESCAPE_LOCK","summary":"Override requested.",
            "options":["APPROVE","REJECT"],"status":"pending","decision":"",
            "requested_by":"reviewer:TestOp","created_at":"2026-12-02T10:00:00Z"
          }]
        }
        """)
        XCTAssertTrue(response.ok)
        XCTAssertEqual(response.pendingCount, 1)
        let approval = try XCTUnwrap(response.approvals.first)
        XCTAssertEqual(approval.id, "apr-0123456789")
        XCTAssertEqual(approval.problem, "TestOp")
        XCTAssertEqual(approval.sha, "0123456789abcdef")
        XCTAssertEqual(approval.action, "reviewer_gate_submit")
        XCTAssertEqual(approval.riskCode, "ESCAPE_LOCK")
        XCTAssertEqual(approval.summary, "Override requested.")
        XCTAssertEqual(approval.options, ["APPROVE", "REJECT"])
        XCTAssertEqual(approval.status, "pending")
        XCTAssertEqual(approval.decision, "")
        XCTAssertEqual(approval.requestedBy, "reviewer:TestOp")
        XCTAssertEqual(approval.createdAt, "2026-12-02T10:00:00Z")
    }

    func testWarRoomDecodesDocumentsAndParetoEnvelope() throws {
        let response = try decode(WarRoomResponse.self, """
        {
          "ok":true,"problem":"TestOp","redlines":"# Redlines","war_room":"# War Room",
          "redlines_lines":1,"war_room_lines":1,"last_dream_at":"2026-12-02T10:00:00Z",
          "pareto":{"problem":"TestOp","unique_winners":["aaaa","bbbb"],"split_opportunity":true,
                    "cases":[{"case":"01","best_sha":"aaaa","best_us":2.75,"tbest_us":2.5,"ratio":1.1},
                             {"case":2,"best_sha":"bbbb","best_us":4,"tbest_us":null,"ratio":null}]}
        }
        """)
        XCTAssertTrue(response.ok)
        XCTAssertEqual(response.problem, "TestOp")
        XCTAssertEqual(response.redlines, "# Redlines")
        XCTAssertEqual(response.warRoom, "# War Room")
        XCTAssertEqual(response.redlinesLines, 1)
        XCTAssertEqual(response.warRoomLines, 1)
        XCTAssertEqual(response.lastDreamAt, "2026-12-02T10:00:00Z")
        let pareto = try XCTUnwrap(response.pareto)
        XCTAssertEqual(pareto.problem, "TestOp")
        XCTAssertEqual(pareto.uniqueWinners, ["aaaa", "bbbb"])
        XCTAssertTrue(pareto.splitOpportunity)
        XCTAssertEqual(pareto.cases.map(\.caseId), ["01", "2"])
        let winner = try XCTUnwrap(pareto.cases.first)
        XCTAssertEqual(winner.bestSha, "aaaa")
        XCTAssertEqual(winner.bestUs, 2.75)
        XCTAssertEqual(winner.tbestUs, 2.5)
        XCTAssertEqual(winner.ratio, 1.1)
        XCTAssertNil(pareto.cases.last?.tbestUs)
    }

    func testDreamResultDecodesNestedPayload() throws {
        let response = try decode(DreamRunResponse.self, """
        {"ok":true,"dream":{"ok":true,"summary":"Review complete.","refuted_count":2,
         "split_opportunity":true,"war_room_lines":12}}
        """)
        XCTAssertTrue(response.ok)
        XCTAssertEqual(response.summary, "Review complete.")
        XCTAssertEqual(response.refutedCount, 2)
        XCTAssertTrue(response.splitOpportunity)
        XCTAssertEqual(response.warRoomLines, 12)
    }

    func testPartialHTTPPayloadsUseSafeDefaults() throws {
        let outbox = try decode(OutboxResponse.self, #"{"ok":true,"events":[{}]}"#)
        XCTAssertEqual(outbox.unackedCount, 0)
        XCTAssertEqual(outbox.latestSeq, 0)
        XCTAssertFalse(try XCTUnwrap(outbox.events.first).isAcked)

        let approvals = try decode(ApprovalsResponse.self, #"{"ok":true,"approvals":null}"#)
        XCTAssertTrue(approvals.approvals.isEmpty)
        XCTAssertEqual(approvals.pendingCount, 0)

        let room = try decode(WarRoomResponse.self, #"{"ok":true,"redlines_lines":null}"#)
        XCTAssertEqual(room.redlines, "")
        XCTAssertEqual(room.redlinesLines, 0)
        XCTAssertEqual(room.warRoomLines, 0)
        XCTAssertNil(room.lastDreamAt)
        XCTAssertNil(room.pareto)

        let dream = try decode(DreamRunResponse.self, #"{"ok":true,"dream":null}"#)
        XCTAssertEqual(dream.summary, "")
        XCTAssertEqual(dream.refutedCount, 0)
        XCTAssertFalse(dream.splitOpportunity)
        XCTAssertEqual(dream.warRoomLines, 0)
    }

    private func decode<T: Decodable>(_ type: T.Type, _ json: String) throws -> T {
        try JSONDecoder().decode(type, from: Data(json.utf8))
    }
}
