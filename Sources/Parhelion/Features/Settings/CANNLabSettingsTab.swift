import SwiftUI

struct CANNLabSettingsTab: View {
    @EnvironmentObject var store: ContestStore

    private static let externalSelectionId = "__external_ssh__"

    @UIState private var selectedAccountId: String = ""
    @UIState private var showAddAccount: Bool = false
    @UIState private var loginTargetAccount: CANNLabAccount? = nil
    @UIState private var webTokenTargetAccount: CANNLabAccount? = nil
    @UIState private var pollTarget: (accountId: String, env: CANNLabEnvironment)? = nil
    @UIState private var isTestingSSH: Bool = false
    @UIState private var isDeployingProbe: Bool = false

    private var lang: AppLanguage { store.lang }
    private var status: CANNLabStatusResponse? { store.cannlabStatus }
    private var accounts: [CANNLabAccount] { status?.accounts ?? [] }
    private var isExternalSelected: Bool { selectedAccountId == Self.externalSelectionId }
    private var selectedAccount: CANNLabAccount? {
        guard !isExternalSelected else { return nil }
        return accounts.first(where: { $0.id == selectedAccountId }) ?? accounts.first
    }

    var body: some View {
        HSplitView {
            leftAccountsPane
                .frame(minWidth: 210, idealWidth: 230, maxWidth: 260)
                .padding(.trailing, 10)
            rightDetailPane
                .frame(minWidth: 560)
                .padding(.leading, 12)
        }
        .task {
            await store.reloadCANNLabStatus()
            if selectedAccountId.isEmpty {
                let externals = store.cannlabStatus?.externalSshHosts ?? []
                if externals.contains(where: { $0.alias == store.activeSSHHost }) {
                    selectedAccountId = Self.externalSelectionId
                } else {
                    selectedAccountId = store.cannlabStatus?.accounts.first?.id ?? Self.externalSelectionId
                }
            }
        }
        .sheet(isPresented: $showAddAccount) {
            CANNLabAddAccountSheet { newId in
                selectedAccountId = newId
                if let acct = store.cannlabStatus?.accounts.first(where: { $0.id == newId }) {
                    loginTargetAccount = acct
                }
            }
            .environmentObject(store)
        }
        .sheet(item: $loginTargetAccount) { acct in
            CANNLabLoginSheet(account: acct).environmentObject(store)
        }
        .sheet(item: $webTokenTargetAccount) { acct in
            CANNLabWebTokenSheet(account: acct).environmentObject(store)
        }
        .sheet(isPresented: Binding(
            get: { pollTarget != nil },
            set: { if !$0 { pollTarget = nil } }
        )) {
            if let pt = pollTarget {
                CANNLabPollSheet(accountId: pt.accountId, env: pt.env).environmentObject(store)
            }
        }
    }

    private var leftAccountsPane: some View {
        let externals = status?.externalSshHosts ?? []
        let managedCount = externals.filter {
            $0.source == "opsb_config" || $0.alias.lowercased().hasPrefix("hw-") || ($0.hostname.lowercased().contains("huaweicloud"))
        }.count
        let activeExtCount = externals.filter {
            $0.alias == store.activeSSHHost || store.sshPool.contains($0.alias) || store.cpuPool.contains($0.alias)
        }.count
        return VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text(lang.tr("华为云 / 外部 SSH", "Huawei Cloud / SSH")).font(.system(size: 12, weight: .bold))
                Spacer()
                if activeExtCount > 0 {
                    SemanticPill(text: lang.tr("池内 \(activeExtCount)", "\(activeExtCount) IN POOL"), compact: true)
                }
            }

            Button {
                selectedAccountId = Self.externalSelectionId
            } label: {
                HStack(spacing: 8) {
                    Image(systemName: "cloud.fill")
                        .font(.system(size: 12))
                        .foregroundStyle(activeExtCount > 0 ? Color.green : Color.accentColor)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(lang.tr("华为云 · 外部服务器", "Huawei Cloud · External"))
                            .font(.system(size: 12, weight: .bold))
                            .foregroundStyle(.primary)
                            .lineLimit(1)
                        Text(lang.tr("一键导入部署 · 已纳管 \(managedCount) 台", "One-click deploy · \(managedCount) managed"))
                            .font(.system(size: 10))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                    }
                    Spacer()
                }
                .padding(.horizontal, 8)
                .padding(.vertical, 7)
                .background(
                    RoundedRectangle(cornerRadius: 7)
                        .fill(isExternalSelected ? Color.accentColor.opacity(0.16) : Color.primary.opacity(0.04))
                )
                .overlay(
                    RoundedRectangle(cornerRadius: 7)
                        .stroke(isExternalSelected ? Color.accentColor.opacity(0.55) : Color.primary.opacity(0.08), lineWidth: 1)
                )
            }
            .buttonStyle(.plain)

            Divider()

            HStack {
                Text(lang.tr("CANNLab 账号", "CANNLab Accounts")).font(.system(size: 12, weight: .bold))
                Spacer()
                Button {
                    showAddAccount = true
                } label: {
                    Label(lang.tr("添加", "Add"), systemImage: "plus").font(.system(size: 11))
                }
                .controlSize(.small)

                Button {
                    Task { await store.reloadCANNLabStatus() }
                } label: {
                    if store.isLoadingCANNLab { ProgressView().controlSize(.mini) }
                    else { Image(systemName: "arrow.clockwise").font(.system(size: 11)) }
                }
                .buttonStyle(.plain)
            }

            List(accounts, selection: Binding(
                get: { isExternalSelected ? nil : selectedAccount?.id },
                set: { if let v = $0 { selectedAccountId = v } }
            )) { acct in
                accountRow(acct)
                    .tag(acct.id)
                    .contentShape(Rectangle())
                    .onTapGesture { selectedAccountId = acct.id }
            }
            .listStyle(.bordered(alternatesRowBackgrounds: true))

            VStack(alignment: .leading, spacing: 4) {
                SemanticPill(text: "\(lang.tr("主 NPU", "Main NPU")) · \(store.activeSSHHost)", compact: true)
                HStack(spacing: 6) {
                    SemanticPill(text: "\(lang.tr("NPU 池", "NPU Pool")) · \(store.sshPool.count)", compact: true)
                        .help(store.sshPool.joined(separator: " · "))
                    SemanticPill(text: "\(lang.tr("CPU 池", "CPU Pool")) · \(store.cpuPool.count)", compact: true)
                        .help(store.cpuPool.joined(separator: " · "))
                }
            }
        }
    }

    private func accountRow(_ acct: CANNLabAccount) -> some View {
        let running = acct.environments.filter { $0.status == "RUNNING" }.count
        let npuQuota = acct.quota?.items.first(where: { $0.unitKind == "card" })
        return HStack(spacing: 8) {
            Circle()
                .fill(acct.authenticated ? Color.green : Color.orange)
                .frame(width: 7, height: 7)
            VStack(alignment: .leading, spacing: 2) {
                Text(acct.label)
                    .font(.system(size: 12, weight: .bold))
                    .lineLimit(1)
                    .truncationMode(.tail)
                if let user = acct.username, !user.isEmpty {
                    Text("@\(user)")
                        .font(.system(size: 10, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                }
                HStack(spacing: 6) {
                    Text(acct.authenticated
                         ? lang.tr("\(acct.environments.count) 台 · 运行 \(running)", "\(acct.environments.count) envs · \(running) up")
                         : lang.tr("未登录", "Signed out"))
                        .font(.system(size: 10)).foregroundStyle(.secondary)
                        .lineLimit(1)
                    if let q = npuQuota, let rem = q.remaining {
                        Text("\(q.type) \(String(format: "%.1fh", rem))")
                            .font(.system(size: 10, weight: .semibold, design: .monospaced))
                            .foregroundStyle(q.status == "enough" ? .green : .red)
                            .lineLimit(1)
                    }
                }
            }
            Spacer()
        }
        .padding(.vertical, 2)
    }

    private var rightDetailPane: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                if let err = store.cannlabError, !err.isEmpty {
                    HStack(spacing: 8) {
                        Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.red)
                        Text(err).font(.system(size: 11.5)).textSelection(.enabled)
                        Spacer()
                        Button { store.cannlabError = nil } label: {
                            Image(systemName: "xmark").font(.system(size: 10))
                        }.buttonStyle(.plain)
                    }
                    .padding(9)
                    .background(RoundedRectangle(cornerRadius: 8).fill(Color.red.opacity(0.10)))
                }

                if isExternalSelected {
                    ExternalSSHHostsSection()
                } else if let acct = selectedAccount {
                    accountHeader(acct)
                    cardHoursSection(acct)
                    environmentsSection(acct)
                } else {
                    ExternalSSHHostsSection()
                }
            }
            .padding(.bottom, 10)
        }
    }

    private func accountHeader(_ acct: CANNLabAccount) -> some View {
        SurfaceCard(padding: 12) {
            VStack(alignment: .leading, spacing: 8) {
                HStack(alignment: .center, spacing: 8) {
                    Text(acct.label)
                        .font(.system(size: 14, weight: .bold))
                        .lineLimit(1)
                        .truncationMode(.tail)
                    SemanticPill(text: acct.authenticated ? (acct.username ?? "ONLINE") : lang.tr("未登录", "SIGNED OUT"), compact: true)
                        .fixedSize()
                    if acct.useSystemHome {
                        SemanticPill(text: lang.tr("系统默认", "DEFAULT"), compact: true)
                            .fixedSize()
                    }
                    Spacer(minLength: 8)
                    if !acct.useSystemHome {
                        Button(role: .destructive) {
                            Task { await store.removeCANNLabAccount(acct.id) }
                        } label: {
                            Image(systemName: "trash")
                        }
                        .controlSize(.small)
                        .help(lang.tr("移除该账号配置", "Remove Account"))
                    }
                }

                HStack(alignment: .center, spacing: 8) {
                    Text(acct.useSystemHome ? "~/Library/Application Support/cannlab" : acct.profileDir)
                        .font(.system(size: 10, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                    Spacer(minLength: 8)
                    Button(acct.authenticated ? lang.tr("重新登录", "Re-Auth") : lang.tr("OAuth 登录", "Sign In")) {
                        loginTargetAccount = acct
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.small)
                    .fixedSize()

                    Button(lang.tr("卡时 Token", "Quota Token")) {
                        webTokenTargetAccount = acct
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                    .fixedSize()

                    if acct.authenticated {
                        Button(lang.tr("登出", "Logout")) {
                            Task { await store.logoutCANNLabAccount(acct.id) }
                        }
                        .controlSize(.small)
                        .fixedSize()
                    }
                }
            }
        }
    }

    private func cardHoursSection(_ acct: CANNLabAccount) -> some View {
        SurfaceCard(padding: 10) {
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Label(lang.tr("卡时状态与算力配额", "Card-Hours & Compute Quota"), systemImage: "gauge.with.dots.needle.33percent")
                        .font(.system(size: 12, weight: .bold))
                    Spacer()
                    if let pts = acct.quota?.points {
                        SemanticPill(text: lang.tr("积分 \(Int(pts))", "Points \(Int(pts))"), compact: true)
                    }
                    if let obs = acct.observedUsage?.observedCardHours, obs > 0 {
                        SemanticPill(text: lang.tr("观测 \(String(format: "%.2fh", obs))", "Observed \(String(format: "%.2fh", obs))"), compact: true)
                    }
                }

                if let q = acct.quota, q.quotaStatus == "ok", !q.items.isEmpty {
                    LazyVGrid(columns: [GridItem(.adaptive(minimum: 180), spacing: 8)], spacing: 8) {
                        ForEach(q.items) { item in
                            VStack(alignment: .leading, spacing: 4) {
                                HStack {
                                    Text(item.label).font(.system(size: 11, weight: .semibold)).lineLimit(1)
                                    Spacer()
                                    SemanticPill(text: quotaStatusLabel(item.status), compact: true)
                                }
                                HStack(alignment: .firstTextBaseline, spacing: 4) {
                                    Text(item.remaining.map { String(format: "%.1f", $0) } ?? "—")
                                        .font(.system(size: 16, weight: .bold, design: .monospaced))
                                    if let tot = item.total {
                                        Text("/ \(String(format: "%.0f", tot)) \(item.unitLabel)")
                                            .font(.system(size: 10.5)).foregroundStyle(.secondary)
                                    }
                                }
                                ProgressView(value: max(0, min(1, item.percent / 100.0)))
                                    .tint(item.status == "enough" ? .green : (item.status == "low" ? .orange : .red))
                            }
                            .padding(8)
                            .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.035)))
                        }
                    }
                } else {
                    HStack(spacing: 8) {
                        Text(acct.quota?.error ?? lang.tr("暂未同步平台卡时，可点击「网页 Token」配置后查看 A2/A3/A5 剩余卡时。",
                                                           "Platform quota not synced yet. Configure Web Token to view A2/A3/A5 card-hours."))
                            .font(.system(size: 11)).foregroundStyle(.secondary)
                        Spacer()
                        Button(lang.tr("配置 Token", "Set Token")) { webTokenTargetAccount = acct }
                            .controlSize(.mini)
                    }
                }
            }
        }
    }

    private func environmentsSection(_ acct: CANNLabAccount) -> some View {
        let activePollIds = Set((status?.polls ?? []).filter { $0.accountId == acct.id && $0.state == "polling" }.map(\.envId))
        let available = acct.environments.filter { !activePollIds.contains($0.id) && !store.cannlabBusyEnvs.contains($0.id) }
        let stoppedIds = available.filter { $0.status == "STOPPED" }.map(\.id)
        let runningIds = available.filter { $0.status == "RUNNING" }.map(\.id)
        return VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text(lang.tr("服务器实例 (\(acct.environments.count))", "Servers (\(acct.environments.count))"))
                    .font(.system(size: 12.5, weight: .bold))
                Spacer()
                if acct.authenticated && !stoppedIds.isEmpty {
                    Button(lang.tr("全部启动", "Start All")) {
                        Task { await store.startCANNLabEnvs(accountId: acct.id, envIds: stoppedIds) }
                    }.controlSize(.small)
                }
                if acct.authenticated && !runningIds.isEmpty {
                    Button(lang.tr("全部停止", "Stop All")) {
                        Task { await store.stopCANNLabEnvs(accountId: acct.id, envIds: runningIds) }
                    }.controlSize(.small)
                }
            }

            if let envErr = acct.envError, !envErr.isEmpty {
                Text(envErr).font(.system(size: 11)).foregroundStyle(.red)
            }

            ForEach(acct.environments) { env in
                let polls = status?.polls.filter { $0.accountId == acct.id && $0.envId == env.id } ?? []
                let poll = polls.first(where: { $0.state == "polling" }) ?? polls.first
                CANNLabServerCardView(
                    accountId: acct.id,
                    env: env,
                    latestPoll: poll,
                    authenticated: acct.authenticated,
                    pollTarget: $pollTarget,
                    isTestingSSH: $isTestingSSH,
                    isDeployingProbe: $isDeployingProbe
                )
            }

            if let res = store.cannlabTestResult {
                HStack(spacing: 8) {
                    SemanticPill(text: res.ok ? "OK · \(Int(res.latencyMs))ms" : "FAILED", compact: true)
                    Text("\(res.host): \(res.info)").font(.system(size: 11, design: .monospaced)).foregroundStyle(.secondary)
                }
                .padding(8)
                .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.04)))
            }
        }
    }

    private func quotaStatusLabel(_ raw: String) -> String {
        switch raw {
        case "enough": return lang.tr("充足", "ENOUGH")
        case "low": return lang.tr("不足", "LOW")
        case "used_up": return lang.tr("已用完", "USED UP")
        case "unlimited": return lang.tr("按需", "ON DEMAND")
        default: return raw.uppercased()
        }
    }
}
