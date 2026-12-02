import SwiftUI

struct ToolbarRefreshButton: View {
    @EnvironmentObject var store: ContestStore
    @EnvironmentObject var hotStore: HotTelemetryStore
    let lang: AppLanguage
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            if hotStore.isRefreshingNpu || store.isRefreshingLocal {
                ProgressView().controlSize(.small)
            } else {
                HStack(spacing: 4) {
                    if hotStore.streamConnected {
                        Circle()
                            .fill(Color.green)
                            .frame(width: 6, height: 6)
                    }
                    Label(lang.tr("刷新", "Refresh"), systemImage: "arrow.clockwise")
                }
            }
        }
        .help(lang.tr("刷新本地状态与远程 NPU 遥测 (⌘R)", "Refresh local state & SSH NPU telemetry (⌘R)"))
    }
}

struct NpuRouteBadgeView: View {
    @EnvironmentObject var hotStore: HotTelemetryStore
    let fallbackCount: Int

    var body: some View {
        let count = hotStore.deviceHosts.count > 1 ? hotStore.allDeviceTasks.count : (hotStore.npu?.tasks.count ?? fallbackCount)
        if count > 0 {
            Text("\(count)")
                .font(.system(size: 10, weight: .bold, design: .monospaced))
                .padding(.horizontal, 6)
                .padding(.vertical, 2)
                .background(Capsule().fill(Color.orange.opacity(0.16)))
        }
    }
}

struct AgentMeshRouteBadgeView: View {
    @EnvironmentObject var hotStore: HotTelemetryStore

    var body: some View {
        let active = hotStore.agentMesh?.orchestrator.activeWorkers ?? 0
        if active > 0 {
            Text("\(active)")
                .font(.system(size: 10, weight: .bold, design: .monospaced))
                .foregroundStyle(.cyan)
                .padding(.horizontal, 6)
                .padding(.vertical, 2)
                .background(Capsule().fill(Color.cyan.opacity(0.16)))
        }
    }
}

struct SidebarNpuFooterView: View {
    @EnvironmentObject var hotStore: HotTelemetryStore
    let lang: AppLanguage
    let fallbackNpu: NpuTelemetry
    let judgeLoggedIn: Bool
    let gitcodeLoggedIn: Bool
    let onOpenSettings: () -> Void

    var body: some View {
        let npu = hotStore.npu ?? fallbackNpu
        VStack(alignment: .leading, spacing: 8) {
            Divider()
            HStack(spacing: 7) {
                Circle()
                    .fill(npu.online ? Color.green : (hotStore.isRefreshingNpu ? Color.blue : Color.orange))
                    .frame(width: 7.5, height: 7.5)
                VStack(alignment: .leading, spacing: 1) {
                    Text(npu.online
                         ? "\(npu.sshHost) · \(npu.primaryNpu?.socName ?? "soc-a")"
                         : (hotStore.isRefreshingNpu
                            ? lang.tr("正在探测 \(npu.sshHost)…", "Probing \(npu.sshHost)…")
                            : "\(npu.sshHost) · \(lang.tr("待机", "Standby"))"))
                        .font(.system(size: 11, weight: .semibold))
                    if let lk = npu.dieLocks.first {
                        Text(lk.state == "HELD"
                             ? "Die0: \(lk.problem ?? lang.tr("占用中", "Busy"))"
                             : lang.tr("Die0: 空闲", "Die0: Free"))
                            .font(.system(size: 10, design: .monospaced))
                            .foregroundStyle(.secondary)
                    }
                    let hosts = hotStore.deviceHosts
                    if hosts.count > 1 {
                        let busy = hosts.filter { $0.dieHeld }.count
                        Text(lang.tr("+\(hosts.count - 1) 设备 · 共 \(busy)/\(hosts.count) 占用", "+\(hosts.count - 1) devices · \(busy)/\(hosts.count) busy"))
                            .font(.system(size: 10, design: .monospaced))
                            .foregroundStyle(.purple)
                    }
                }
                Spacer()
                if let temp = npu.primaryNpu?.tempC {
                    Text("\(temp)°C")
                        .font(.system(size: 10.5, weight: .semibold, design: .monospaced))
                        .foregroundStyle(.secondary)
                }
            }

            HStack(spacing: 6) {
                SemanticPill(text: judgeLoggedIn ? "SDK ✓" : "SDK !", compact: true)
                SemanticPill(text: gitcodeLoggedIn ? "GitCode ✓" : "GitCode !", compact: true)
                Spacer()
                Button(action: onOpenSettings) {
                    Image(systemName: "gearshape.fill")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
            }
        }
        .padding(.horizontal, 14)
        .padding(.bottom, 12)
    }
}
