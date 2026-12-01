import SwiftUI

struct ExternalSSHHostsSection: View {
    @EnvironmentObject var store: ContestStore
    @UIState private var showExternalHosts = false
    private var lang: AppLanguage { store.lang }

    var body: some View {
        let externals = store.cannlabStatus?.externalSshHosts ?? []
        return DisclosureGroup(
            lang.tr("其他外部 SSH 主机（非 CANNLab，共 \(externals.count) 台）", "External SSH Hosts (\(externals.count))"),
            isExpanded: $showExternalHosts
        ) {
            VStack(spacing: 4) {
                ForEach(externals) { host in
                    let isPrimary = host.alias == store.activeSSHHost
                    let inPool = isPrimary || store.sshPool.contains(host.alias)
                    HStack {
                        Text(host.alias).font(.system(size: 11, weight: .semibold, design: .monospaced))
                        Text("\(host.user)@\(host.hostname):\(host.port)")
                            .font(.system(size: 10, design: .monospaced)).foregroundStyle(.secondary)
                        Spacer()
                        Toggle(lang.tr("设备池", "Pool"), isOn: Binding(
                            get: { inPool },
                            set: { m in Task { await store.setDevicePool(host.alias, member: m) } }
                        )).toggleStyle(.checkbox).controlSize(.mini).disabled(isPrimary)
                        Button(lang.tr("设为主", "Main")) {
                            Task { await store.selectSSHHost(host.alias) }
                        }.controlSize(.mini).disabled(isPrimary)
                    }
                    .padding(.vertical, 2)
                }
            }
            .padding(.top, 4)
        }
        .font(.system(size: 11.5))
    }
}
