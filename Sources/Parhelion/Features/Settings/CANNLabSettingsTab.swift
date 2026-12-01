import SwiftUI

struct CANNLabSettingsTab: View {
    @EnvironmentObject var store: ContestStore

    @UIState private var selectedAccountId: String = ""
    @UIState private var showAddAccount: Bool = false
    @UIState private var loginTargetAccount: CANNLabAccount? = nil
    @UIState private var webTokenTargetAccount: CANNLabAccount? = nil
    @UIState private var pollTarget: (accountId: String, env: CANNLabEnvironment)? = nil
    @UIState private var showExternalHosts: Bool = false
    @UIState private var isTestingSSH: Bool = false
    @UIState private var isDeployingProbe: Bool = false

    private var lang: AppLanguage { store.lang }
    private var status: CANNLabStatusResponse? { store.cannlabStatus }
    private var accounts: [CANNLabAccount] { status?.accounts ?? [] }
    private var selectedAccount: CANNLabAccount? {
        accounts.first(where: { $0.id == selectedAccountId }) ?? accounts.first
    }

    var body: some View {
        HSplitView {
            leftAccountsPane
                .frame(minWidth: 230, idealWidth: 255, maxWidth: 290)
                .padding(.trailing, 8)
            rightDetailPane
                .padding(.leading, 10)
        }
        .task {
            await store.reloadCANNLabStatus()
            if selectedAccountId.isEmpty {
                selectedAccountId = store.cannlabStatus?.accounts.first?.id ?? ""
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
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text(lang.tr("CANNLab 账号", "CANNLab Accounts")).font(.system(size: 12.5, weight: .bold))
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
                get: { selectedAccount?.id },
                set: { if let v = $0 { selectedAccountId = v } }
            )) { acct in
                accountRow(acct)
                    .tag(acct.id)
                    .contentShape(Rectangle())
                    .onTapGesture { selectedAccountId = acct.id }
            }
            .listStyle(.bordered(alternatesRowBackgrounds: true))

            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 6) {
                    SemanticPill(text: "\(lang.tr("主", "Main")): \(store.activeSSHHost)", compact: true)
                    if store.sshPool.count > 1 {
                        SemanticPill(text: "\(lang.tr("池", "Pool")): \(store.sshPool.count)", compact: true)
                    }
                }
                if store.sshPool.count > 1 {
                    Text(store.sshPool.joined(separator: " · "))
                        .font(.system(size: 10, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .lineLimit(2)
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
                HStack(spacing: 4) {
                    Text(acct.label).font(.system(size: 12, weight: .bold))
                    if let user = acct.username, !user.isEmpty {
                        Text("@\(user)").font(.system(size: 10, design: .monospaced)).foregroundStyle(.secondary)
                    }
                }
                HStack(spacing: 6) {
                    Text(acct.authenticated
                         ? lang.tr("\(acct.environments.count) 台 · 运行 \(running)", "\(acct.environments.count) envs · \(running) up")
                         : lang.tr("未登录", "Signed out"))
                        .font(.system(size: 10)).foregroundStyle(.secondary)
                    if let q = npuQuota, let rem = q.remaining {
                        Text("\(q.type) \(String(format: "%.1fh", rem))")
                            .font(.system(size: 10, weight: .semibold, design: .monospaced))
                            .foregroundStyle(q.status == "enough" ? .green : .red)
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

                if let acct = selectedAccount {
                    accountHeader(acct)
                    cardHoursSection(acct)
                    environmentsSection(acct)
                } else {
                    Text(lang.tr("点击左上角「添加」创建或登录 CANNLab 账号。", "Click Add to create or sign in a CANNLab account."))
                        .font(.system(size: 12)).foregroundStyle(.secondary)
                }

                externalHostsSection
            }
            .padding(.bottom, 10)
        }
    }

    private func accountHeader(_ acct: CANNLabAccount) -> some View {
        SurfaceCard(padding: 10) {
            HStack(spacing: 10) {
                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 6) {
                        Text(acct.label).font(.system(size: 13.5, weight: .bold))
                        SemanticPill(text: acct.authenticated ? (acct.username ?? "ONLINE") : lang.tr("未登录", "SIGNED OUT"), compact: true)
                        if acct.useSystemHome {
                            SemanticPill(text: lang.tr("系统默认", "DEFAULT"), compact: true)
                        }
                    }
                    Text(acct.useSystemHome ? "~/Library/Application Support/cannlab" : acct.profileDir)
                        .font(.system(size: 10, design: .monospaced)).foregroundStyle(.secondary).lineLimit(1)
                }
                Spacer()
                Button(acct.authenticated ? lang.tr("重新登录", "Re-Auth") : lang.tr("OAuth 登录", "Sign In")) {
                    loginTargetAccount = acct
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.small)

                Button(lang.tr("网页 Token (卡时)", "Web Token")) {
                    webTokenTargetAccount = acct
                }
                .buttonStyle(.bordered)
                .controlSize(.small)

                if acct.authenticated {
                    Button(lang.tr("登出", "Logout")) {
                        Task { await store.logoutCANNLabAccount(acct.id) }
                    }
                    .controlSize(.small)
                }
                if !acct.useSystemHome {
                    Button(role: .destructive) {
                        Task { await store.removeCANNLabAccount(acct.id) }
                    } label: {
                        Image(systemName: "trash")
                    }
                    .controlSize(.small)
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
        let stoppedIds = acct.environments.filter { $0.status == "STOPPED" }.map(\.id)
        let runningIds = acct.environments.filter { $0.status == "RUNNING" }.map(\.id)
        return VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text(lang.tr("服务器实例 (\(acct.environments.count))", "Servers (\(acct.environments.count))"))
                    .font(.system(size: 12.5, weight: .bold))
                Spacer()
                if !stoppedIds.isEmpty {
                    Button(lang.tr("全部启动", "Start All")) {
                        Task { await store.startCANNLabEnvs(accountId: acct.id, envIds: stoppedIds) }
                    }.controlSize(.small)
                }
                if !runningIds.isEmpty {
                    Button(lang.tr("全部停止", "Stop All")) {
                        Task { await store.stopCANNLabEnvs(accountId: acct.id, envIds: runningIds) }
                    }.controlSize(.small)
                }
            }

            if let envErr = acct.envError, !envErr.isEmpty {
                Text(envErr).font(.system(size: 11)).foregroundStyle(.red)
            }

            ForEach(acct.environments) { env in
                let poll = status?.polls.first(where: { $0.accountId == acct.id && $0.envId == env.id && $0.state == "polling" })
                CANNLabServerCardView(
                    accountId: acct.id,
                    env: env,
                    activePoll: poll,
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

    private var externalHostsSection: some View {
        let externals = status?.externalSshHosts ?? []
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
