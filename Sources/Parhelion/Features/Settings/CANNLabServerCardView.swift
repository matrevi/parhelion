import SwiftUI

struct CANNLabServerCardView: View {
    @EnvironmentObject var store: ContestStore

    let accountId: String
    let env: CANNLabEnvironment
    let latestPoll: CANNLabPollJob?
    let authenticated: Bool
    @Binding var pollTarget: (accountId: String, env: CANNLabEnvironment)?
    @Binding var isTestingSSH: Bool
    @Binding var isDeployingProbe: Bool
    @UIState private var dismissedPollId: String? = nil

    private var lang: AppLanguage { store.lang }
    private var isPrimary: Bool { env.sshAlias == store.activeSSHHost }
    private var inPool: Bool { env.sshAlias.map(store.sshPool.contains) ?? false }
    private var inCpuPool: Bool { env.sshAlias.map(store.cpuPool.contains) ?? false }
    private var activePoll: CANNLabPollJob? { latestPoll?.state == "polling" ? latestPoll : nil }
    private var visiblePoll: CANNLabPollJob? {
        guard let poll = latestPoll else { return nil }
        if poll.state == "polling" { return poll }
        if dismissedPollId == poll.id { return nil }
        if env.status == "RUNNING" && poll.state != "succeeded" { return nil }
        if let finish = Formatters.parseISO(poll.finishedAt), Date().timeIntervalSince(finish) > 900 {
            return nil
        }
        return poll
    }

    var body: some View {
        let busy = store.cannlabBusyEnvs.contains(env.id)
        let status = activePoll?.envStatus ?? env.status
        SurfaceCard(padding: 10) {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 8) {
                    Circle().fill(statusColor(status)).frame(width: 8, height: 8)
                    Text(env.name)
                        .font(.system(size: 13, weight: .bold))
                        .lineLimit(1)
                        .fixedSize(horizontal: true, vertical: false)
                    SemanticPill(text: status, compact: true).fixedSize()
                    SemanticPill(text: env.computeType, compact: true).fixedSize()
                    Spacer(minLength: 6)
                    if env.isNPU && isPrimary { SemanticPill(text: lang.tr("主 NPU", "MAIN NPU"), compact: true).fixedSize() }
                    if env.isNPU && inPool { SemanticPill(text: lang.tr("NPU 池", "NPU POOL"), compact: true).fixedSize() }
                    if inCpuPool { SemanticPill(text: lang.tr("CPU 池", "CPU POOL"), compact: true).fixedSize() }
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

                if activePoll == nil, let msg = env.errorMessage, !msg.isEmpty {
                    HStack(spacing: 6) {
                        Image(systemName: "exclamationmark.octagon.fill").foregroundStyle(.red)
                        Text(msg).font(.system(size: 11)).foregroundStyle(.red)
                        Spacer()
                    }
                    .padding(6)
                    .background(RoundedRectangle(cornerRadius: 6).fill(Color.red.opacity(0.08)))
                }

                if let poll = visiblePoll {
                    pollStatusPanel(poll, busy: busy)
                }
                if activePoll == nil && authenticated { actionRow(busy: busy) }
            }
        }
    }

    private func pollStatusPanel(_ poll: CANNLabPollJob, busy: Bool) -> some View {
        let running = poll.state == "polling"
        let color: Color = poll.state == "failed" ? .red : poll.state == "succeeded" ? .green : .accentColor
        return VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                if running { ProgressView().controlSize(.small) }
                SemanticPill(text: pollPhaseLabel(poll), compact: true).fixedSize()
                Spacer()
                if running {
                    Button(role: .destructive) {
                        Task { await store.stopCANNLabPoll(poll) }
                    } label: {
                        Label(lang.tr("停止抢卡", "Stop Poll"), systemImage: "stop.fill")
                    }
                    .buttonStyle(.bordered).controlSize(.small).tint(.red).disabled(busy)
                } else {
                    Button {
                        dismissedPollId = poll.id
                    } label: {
                        Image(systemName: "xmark").font(.system(size: 10, weight: .semibold))
                    }
                    .buttonStyle(.plain)
                    .foregroundStyle(.secondary)
                    .help(lang.tr("隐藏此记录", "Dismiss"))
                }
            }
            HStack(spacing: 10) {
                Text(lang.tr("第 \(poll.attempt) 次", "Attempt #\(poll.attempt)"))
                    .font(.system(size: 15, weight: .bold, design: .monospaced))
                    .contentTransition(.numericText(value: Double(poll.attempt)))
                Text(lang.tr("\(poll.intervalSec)s/次", "Every \(poll.intervalSec)s"))
                if let start = Formatters.parseISO(poll.startedAt) {
                    if running {
                        TimelineView(.periodic(from: .now, by: 1)) { timeline in
                            Text(Formatters.duration(Int(timeline.date.timeIntervalSince(start))))
                        }
                    } else if let finish = Formatters.parseISO(poll.finishedAt) {
                        Text(Formatters.duration(Int(finish.timeIntervalSince(start))))
                    }
                }
                if let rollbacks = poll.bootRollbacks, rollbacks > 0 {
                    Text(lang.tr("回滚 \(rollbacks) 次", "Rollbacks \(rollbacks)"))
                }
            }
            .font(.system(size: 11, weight: .medium, design: .monospaced))
            if let message = poll.phaseMessage ?? poll.lastError ?? (running ? lang.tr("等待中", "Waiting") : nil) {
                Text(message).font(.system(size: 11.5)).lineLimit(2).fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(9)
        .background(color.opacity(0.09), in: RoundedRectangle(cornerRadius: 7))
        .overlay(RoundedRectangle(cornerRadius: 7).strokeBorder(color.opacity(0.28)))
    }

    private func pollPhaseLabel(_ poll: CANNLabPollJob) -> String {
        switch poll.phase ?? poll.state {
        case "booting": return lang.tr("开机分配中", "Booting")
        case "connecting": return lang.tr("建立隧道中", "Connecting")
        case "locking": return lang.tr("SSH 占卡校验", "Verifying SSH")
        case "succeeded": return poll.autoConnect ? lang.tr("已占卡", "Card Ready") : lang.tr("已开机", "Booted")
        case "failed": return lang.tr("抢卡失败", "Poll Failed")
        case "cancelled": return lang.tr("已停止", "Stopped")
        default: return lang.tr("抢卡中", "Polling")
        }
    }

    private func actionRow(busy: Bool) -> some View {
        HStack(spacing: 6) {
            if env.status == "STOPPED" || env.status == "CREATE_FAILED" {
                Button(lang.tr("1s 抢卡", "Grab Every 1s")) {
                    Task {
                        await store.startCANNLabPoll(
                            accountId: accountId, envId: env.id, envName: env.name,
                            intervalSec: 1, pool: env.isNPU, cpuPool: !env.isNPU
                        )
                    }
                }.buttonStyle(.borderedProminent).controlSize(.small).disabled(busy)

                Button(lang.tr("配置轮询", "Configure Poll")) {
                    pollTarget = (accountId, env)
                }.buttonStyle(.bordered).controlSize(.small).disabled(busy)

                Button(lang.tr("启动", "Start")) {
                    Task { await store.startCANNLabEnvs(accountId: accountId, envIds: [env.id]) }
                }.buttonStyle(.bordered).controlSize(.small).disabled(busy)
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
                if env.isNPU {
                    Button(lang.tr("设为主 NPU", "Set Main NPU")) {
                        Task { await store.selectSSHHost(alias) }
                    }.controlSize(.small).fixedSize().disabled(isPrimary)
                    Toggle(lang.tr("NPU 池", "NPU Pool"), isOn: Binding(
                        get: { inPool },
                        set: { m in Task { await store.setDevicePool(alias, member: m) } }
                    )).toggleStyle(.checkbox).controlSize(.mini).fixedSize().disabled(isPrimary)
                } else {
                    Toggle(lang.tr("CPU 编译/仿真池", "CPU Build & Sim Pool"), isOn: Binding(
                        get: { inCpuPool },
                        set: { m in Task { await store.setCpuPool(alias, member: m) } }
                    )).toggleStyle(.checkbox).controlSize(.mini).fixedSize().disabled(isPrimary)
                }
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
            if env.isNPU {
                Button(lang.tr("设为主 NPU", "Set Main NPU")) { connect(activate: true, pool: true) }
                Button(lang.tr("加入 NPU 池", "Join NPU Pool")) { connect(pool: true) }
            } else {
                Button(lang.tr("加入 CPU 编译/仿真池", "Join CPU Build & Sim Pool")) { connect(cpuPool: true) }
            }
        }
        .fixedSize()
        .buttonStyle(.bordered).controlSize(.small).disabled(busy)
    }

    private func connect(activate: Bool = false, pool: Bool = false, cpuPool: Bool = false) {
        Task {
            await store.connectCANNLabEnv(
                accountId: accountId,
                envId: env.id,
                activate: activate,
                pool: pool,
                cpuPool: cpuPool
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
