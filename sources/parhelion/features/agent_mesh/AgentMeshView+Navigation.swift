import SwiftUI

extension AgentMeshView {
    var activeMesh: AgentMeshHotState {
        if let live = hotStore.agentMesh { return live }
        let ready = store.driverDiagnostics
            .filter { $0.available && ($0.kind != store.activeDriver || store.allowSameHarnessWorkers) }
            .map {
                AgentReadyDriverHot(
                    kind: $0.kind, displayName: $0.displayName, protocolName: $0.protocolName,
                    guiAppPath: $0.guiAppPath, installed: $0.installed, authOk: $0.authOk, hasCli: !$0.binaryPath.isEmpty
                )
            }
        return AgentMeshHotState(
            orchestrator: AgentOrchestratorHot(
                driver: store.activeDriver,
                displayName: store.activeDriverDiagnostic?.displayName ?? store.activeDriver.uppercased(),
                protocolName: store.activeDriverDiagnostic?.protocolName ?? "",
                guiAppPath: store.activeDriverDiagnostic?.guiAppPath ?? "",
                deepLink: fallbackDeepLink(for: store.activeDriver),
                sessionTitle: URL(fileURLWithPath: store.selectedWorkspace).lastPathComponent,
                workspaceName: URL(fileURLWithPath: store.selectedWorkspace).lastPathComponent,
                activeWorkers: 0,
                nativeSubagents: 0,
                squadCount: 0,
                status: "standby"
            ),
            readyDrivers: ready,
            nativeSubagents: [],
            squads: [],
            strategicAlerts: [],
            workers: [],
            pulses: [],
            latestSeq: 0,
            ts: Date().timeIntervalSince1970
        )
    }

    private func fallbackDeepLink(for driver: String) -> String {
        switch driver.lowercased() {
        case "antigravity": return "antigravity://open"
        case "codex": return "codex://open"
        case "deepseek": return "dsh://open"
        case "claude": return "claude://"
        default: return ""
        }
    }

    func jumpToOrchestrator() {
        let orch = activeMesh.orchestrator
        let dl = orch.deepLink.isEmpty ? fallbackDeepLink(for: orch.driver) : orch.deepLink
        if let msg = SystemNavigator.jumpToHarnessContext(
            driver: orch.displayName,
            deepLink: dl,
            guiAppPath: orch.guiAppPath,
            clipboardHint: orch.sessionTitle.isEmpty ? orch.workspaceName : orch.sessionTitle,
            lang: lang
        ) {
            store.bannerMessage = msg
        }
    }

    func jumpToSubagent(_ sub: AgentNativeSubagentHot) {
        let orch = activeMesh.orchestrator
        let dl = sub.deepLink.isEmpty ? (orch.deepLink.isEmpty ? fallbackDeepLink(for: sub.driver) : orch.deepLink) : sub.deepLink
        if let msg = SystemNavigator.jumpToHarnessContext(
            driver: sub.driver,
            deepLink: dl,
            guiAppPath: orch.guiAppPath,
            clipboardHint: sub.title.isEmpty ? sub.roleLabel : sub.title,
            lang: lang
        ) {
            store.bannerMessage = msg
        }
    }

    func jumpToWorker(_ worker: AgentWorkerHot) {
        let dl = worker.deepLink.isEmpty ? fallbackDeepLink(for: worker.driver) : worker.deepLink
        let hint = !worker.nativeSessionId.isEmpty ? worker.nativeSessionId : "\(worker.problem) \(worker.roleLabel)"
        if let msg = SystemNavigator.jumpToHarnessContext(
            driver: AgentDriverStyle.forDriver(worker.driver).displayName,
            deepLink: dl,
            resumeCommand: worker.resumeCommand,
            jumpMode: worker.jumpMode,
            guiAppPath: worker.guiAppPath,
            clipboardHint: hint,
            lang: lang
        ) {
            store.bannerMessage = msg
        }
    }
}
