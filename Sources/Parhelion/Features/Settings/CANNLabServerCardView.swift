import SwiftUI

struct CANNLabServerCardView: View {
    @EnvironmentObject var store: ContestStore

    let accountId: String
    let env: CANNLabEnvironment
    let activePoll: CANNLabPollJob?
    @Binding var pollTarget: (accountId: String, env: CANNLabEnvironment)?
    @Binding var isTestingSSH: Bool
    @Binding var isDeployingProbe: Bool

    private var lang: AppLanguage { store.lang }
    private var isPrimary: Bool { env.sshAlias == store.activeSSHHost }
    private var inPool: Bool { env.sshAlias.map(store.sshPool.contains) ?? false }

    var body: some View {
        let busy = store.cannlabBusyEnvs.contains(env.id)
        SurfaceCard(padding: 10) {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 8) {
                    Circle().fill(statusColor(env.status)).frame(width: 8, height: 8)
                    Text(env.name)
                        .font(.system(size: 13, weight: .bold))
                        .lineLimit(1)
                        .fixedSize(horizontal: true, vertical: false)
                    SemanticPill(text: env.status, compact: true).fixedSize()
                    SemanticPill(text: env.computeType, compact: true).fixedSize()
                    Spacer(minLength: 6)
                    if isPrimary { SemanticPill(text: lang.tr("主主机", "MAIN"), compact: true).fixedSize() }
                    if inPool { SemanticPill(text: lang.tr("设备池", "POOL"), compact: true).fixedSize() }
                }

                if !env.desc.isEmpty || env.tunnel?.localPort != nil {
                    HStack(spacing: 8) {
                        if !env.desc.isEmpty {
                            Text(env.desc)
                                .font(.system(size: 11, design: .monospaced))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                                .truncationMode(.tail)
                        }
                        Spacer(minLength: 6)
                        if let port = env.tunnel?.localPort {
                            Text("127.0.0.1:\(String(port)) → \(env.sshAlias ?? "—")")
                                .font(.system(size: 10.5, weight: .medium, design: .monospaced))
                                .foregroundStyle(.secondary)
                                .padding(.horizontal, 6)
                                .padding(.vertical, 2)
                                .background(RoundedRectangle(cornerRadius: 4).fill(Color.primary.opacity(0.05)))
                                .lineLimit(1)
                                .fixedSize()
                        }
                    }
                }

                if let msg = env.errorMessage, !msg.isEmpty {
                    HStack(spacing: 6) {
                        Image(systemName: "exclamationmark.octagon.fill").foregroundStyle(.red)
                        Text(msg).font(.system(size: 11)).foregroundStyle(.red)
                        Spacer()
                        if env.errorKind == "no_resources" {
                            Button(lang.tr("轮询抢卡", "Poll Start")) {
                                pollTarget = (accountId, env)
                            }.controlSize(.mini)
                        }
                    }
                    .padding(6)
                    .background(RoundedRectangle(cornerRadius: 6).fill(Color.red.opacity(0.08)))
                }

                if let poll = activePoll {
                    HStack(spacing: 8) {
                        ProgressView().controlSize(.small)
                        Text(lang.tr("轮询抢卡中 · 第 \(poll.attempt) 次 · \(poll.lastError ?? "等待中")",
                                     "Polling #\(poll.attempt) · \(poll.lastError ?? "waiting")"))
                            .font(.system(size: 11)).lineLimit(1)
                        Spacer()
                        Button(lang.tr("停止轮询", "Stop Poll")) {
                            Task { await store.stopCANNLabPoll(poll.id) }
                        }.controlSize(.mini)
                    }
                    .padding(6)
                    .background(RoundedRectangle(cornerRadius: 6).fill(Color.orange.opacity(0.10)))
                }

                actionRow(busy: busy)
            }
        }
    }

    private func actionRow(busy: Bool) -> some View {
        HStack(spacing: 6) {
            if env.status == "STOPPED" || env.status == "CREATE_FAILED" {
                Button(lang.tr("启动", "Start")) {
                    Task { await store.startCANNLabEnvs(accountId: accountId, envIds: [env.id]) }
                }.buttonStyle(.borderedProminent).controlSize(.small).disabled(busy)

                Button(lang.tr("轮询抢卡", "Poll Start")) {
                    pollTarget = (accountId, env)
                }.buttonStyle(.bordered).controlSize(.small).disabled(busy || activePoll != nil)
            } else if env.status == "RUNNING" {
                Button(lang.tr("停止 (省卡时)", "Stop")) {
                    Task { await store.stopCANNLabEnvs(accountId: accountId, envIds: [env.id]) }
                }.buttonStyle(.bordered).controlSize(.small).disabled(busy)
            } else if env.status == "EXCEPTION" {
                Button(lang.tr("关机恢复", "Recover")) {
                    Task { await store.recoverCANNLabEnv(accountId: accountId, envId: env.id) }
                }.buttonStyle(.borderedProminent).controlSize(.small).disabled(busy)
            }

            if env.status == "RUNNING" {
                tunnelControls(busy: busy)
            }
            Spacer()
            if busy { ProgressView().controlSize(.small) }
        }
    }

    @ViewBuilder
    private func tunnelControls(busy: Bool) -> some View {
        if let fw = env.tunnel, fw.localPort != nil {
            if let alias = env.sshAlias {
                Button(lang.tr("设为主机", "Set Main")) {
                    Task { await store.selectSSHHost(alias) }
                }.controlSize(.small).fixedSize().disabled(isPrimary)
                Toggle(lang.tr("设备池", "Pool"), isOn: Binding(
                    get: { inPool },
                    set: { m in Task { await store.setDevicePool(alias, member: m) } }
                )).toggleStyle(.checkbox).controlSize(.mini).fixedSize().disabled(isPrimary)
                Button(lang.tr("测连", "Test")) {
                    isTestingSSH = true
                    Task {
                        store.cannlabTestResult = try? await store.repository.testSSH(alias)
                        isTestingSSH = false
                    }
                }.controlSize(.small).fixedSize().disabled(isTestingSSH)
                Button(lang.tr("部署探针", "Probe")) {
                    isDeployingProbe = true
                    Task {
                        try? await store.repository.deployNpuProbe(alias)
                        isDeployingProbe = false
                        await store.refreshNpu(silent: false)
                    }
                }.controlSize(.small).fixedSize().disabled(isDeployingProbe)
            } else {
                connectControls(busy: busy)
            }
            Button(lang.tr("断隧道", "Disconnect")) {
                Task { await store.disconnectCANNLabEnv(accountId: accountId, envId: env.id) }
            }.controlSize(.small).fixedSize()
        } else {
            connectControls(busy: busy)
        }
    }

    private func connectControls(busy: Bool) -> some View {
        Menu(lang.tr("建隧道", "Connect Tunnel")) {
            Button(lang.tr("仅建隧道", "Tunnel Only")) { connect() }
            Button(lang.tr("设为主机", "Set as Main")) { connect(activate: true, pool: true) }
            Button(lang.tr("加入设备池", "Join Device Pool")) { connect(pool: true) }
        }
        .fixedSize()
        .buttonStyle(.bordered).controlSize(.small).disabled(busy)
    }

    private func connect(activate: Bool = false, pool: Bool = false) {
        let forceBind = !env.isNPU && (activate || pool)
        Task {
            await store.connectCANNLabEnv(
                accountId: accountId,
                envId: env.id,
                activate: activate,
                pool: pool,
                forceNpuBind: forceBind
            )
        }
    }

    private func statusColor(_ st: String) -> Color {
        switch st {
        case "RUNNING": return .green
        case "STOPPED": return .secondary
        case "EXCEPTION", "CREATE_FAILED": return .red
        default: return .orange
        }
    }
}
