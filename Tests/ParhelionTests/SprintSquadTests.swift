import XCTest
@testable import Parhelion

final class SprintSquadTests: XCTestCase {
    func testPreviewMatchesSprintAssignments() {
        XCTAssertEqual(SquadSprintMode.pipeline.seatNames(count: 2), ["recon", "impl-1", "impl-2", "integrator", "harness"])
        XCTAssertEqual(SquadSprintMode.race.seatNames(count: 4), ["race-1", "race-2", "race-3", "race-4"])
        XCTAssertEqual(SquadSprintMode.dual.seatNames(count: 1), ["algorithm", "dataflow"])
        XCTAssertEqual(SquadSprintMode.full.seatNames(count: 1), ["algorithm", "dataflow", "calibration"])
        XCTAssertEqual(SquadSprintMode.explore.seatNames(count: 1), ["solo", "architect"])
    }

    func testLaunchScopesOptionalSeatsToSelectedProblem() throws {
        for mode in SquadSprintMode.allCases {
            let count = mode.hasSeatCount ? 3 : nil
            let request = SprintSquadRequest(driver: "codex", problem: "DemoOp", mode: mode.rawValue, seats: count)
            let body = request.body
            XCTAssertEqual(body["enable_auto_submit"] as? Bool, false)
            XCTAssertEqual(body["driver"] as? String, "codex")
            XCTAssertEqual(body["mode"] as? String, mode.rawValue)
            XCTAssertNil(body["seats"])
            let problems = try XCTUnwrap(body["problems"] as? [[String: Any]])
            XCTAssertEqual(problems.count, 1)
            let target = try XCTUnwrap(problems.first)
            XCTAssertEqual(target["title"] as? String, "DemoOp")
            XCTAssertEqual(target["mode"] as? String, mode.rawValue)
            XCTAssertEqual(target["seats"] as? Int, [.pipeline, .race].contains(mode) ? 3 : nil)
        }
    }
}
