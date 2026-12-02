import AppKit
import SwiftUI
import UniformTypeIdentifiers
import WebKit

struct AccountsSettingsTab: View {
    @EnvironmentObject var store: ContestStore

    @UIState private var cjTargetSlot = "new"
    @UIState private var cjLabel = ""
    @UIState private var cjAccount = ""
    @UIState private var cjPassword = ""
    @UIState private var rememberPassword: Bool = true
    @UIState private var captchaId = ""
    @UIState private var captchaSvgPath: String? = nil
    @UIState private var captchaCode = ""
    @UIState private var cjFeedback: String? = nil
    @UIState private var judgeBusy = false

    @UIState private var gcToken = ""
    @UIState private var gcFeedback: String? = nil
    @UIState private var isSigningInGC = false

    private var lang: AppLanguage { store.lang }
    private var accountSlots: [JudgeAccountSlot] { store.snapshot?.auth.judgeAccounts ?? [] }
    private var selectedSlot: JudgeAccountSlot? { accountSlots.first { $0.id == cjTargetSlot } }

    var body: some View {
        GeometryReader { geometry in
            HStack(alignment: .top, spacing: 14) {
                judgePanel.frame(maxWidth: .infinity)
                gitCodePanel.frame(width: max(200, (geometry.size.width - 14) * 0.34), alignment: .top)
            }
        }
    }

    private var judgePanel: some View {
        SurfaceCard(padding: 12) {
            ScrollView {
                VStack(alignment: .leading, spacing: 10) {
                    HStack {
                        Label(lang.tr("Judge 队员账号", "Judge Accounts"), systemImage: "person.2.badge.gearshape.fill")
                            .font(.system(size: 13.5, weight: .bold))
                        Spacer()
                        if accountSlots.contains(where: { $0.hasSavedPassword == true }) {
                            Button(lang.tr("全部刷新", "Refresh All")) { refreshJudgeAccount() }
                                .controlSize(.small)
                                .disabled(judgeBusy)
                        }
                        let active = accountSlots.filter { $0.enabled && $0.loggedIn }.count
                        SemanticPill(text: lang.tr("\(active) 个提交器在线", "\(active) Active"), compact: true)
                    }
                    ForEach(accountSlots) { slot in
                        judgeAccountRow(slot)
                    }
                    Divider()
                    judgeLoginForm
                    if judgeBusy { ProgressView().controlSize(.small) }
                    if let feedback = cjFeedback, !feedback.isEmpty {
                        Text(feedback).font(.system(size: 11)).foregroundStyle(.secondary)
                    }
                }
            }
        }
    }

    private func judgeAccountRow(_ slot: JudgeAccountSlot) -> some View {
        let contest = store.snapshot?.contest
        return JudgeAccountRowView(
            slot: slot,
            lang: lang,
            captainSelected: contest.map { $0.captainAccountId == slot.id },
            actionsBusy: judgeBusy,
            onQuickRefresh: { refreshJudgeAccount($0) },
            onSelectForRelogin: { selectForRelogin($0) },
            onForgetPassword: { slot in
                runJudgeAction { try await store.repository.forgetJudgePassword(id: slot.id) }
            },
            onSetCaptain: {
                guard let contest else { return }
                runJudgeAction {
                    try await store.repository.setCaptain(id: slot.id, workspace: contest.workspace)
                    return (true, "")
                }
            },
            onSetEnabled: { enabled in
                runJudgeAction {
                    try await store.repository.toggleJudgeAccount(id: slot.id, enabled: enabled)
                    return (true, "")
                }
            },
            onRemove: {
                runJudgeAction({
                    try await store.repository.removeJudgeAccount(id: slot.id)
                    return (true, "")
                }, onSuccess: {
                    if cjTargetSlot == slot.id { selectForRelogin(nil) }
                })
            }
        )
    }

    private var judgeLoginForm: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                if cjTargetSlot == "new" || cjTargetSlot == "primary" {
                    Picker(lang.tr("目标槽位", "Target"), selection: Binding(
                        get: { cjTargetSlot },
                        set: { target in selectForRelogin(accountSlots.first { $0.id == target }, fallback: target) }
                    )) {
                        Text(lang.tr("新增队员账号", "Add Teammate")).tag("new")
                        Text(lang.tr("刷新主账号", "Primary Slot")).tag("primary")
                    }
                    .pickerStyle(.segmented)
                    .labelsHidden()
                    .controlSize(.small)
                }
                Button(action: importSessionPanel) {
                    Label(lang.tr("导入 session.json", "Import Session"), systemImage: "square.and.arrow.down")
                        .font(.system(size: 10.5))
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
            }

            if let slot = selectedSlot {
                HStack(spacing: 6) {
                    Text(lang.tr("刷新槽位: \(slot.label) (\(slot.id))", "Sign in to \(slot.label) (\(slot.id))"))
                    Button { selectForRelogin(nil) } label: { Image(systemName: "xmark") }
                        .buttonStyle(.borderless)
                        .accessibilityLabel(lang.tr("切回新增队员", "Switch to Add Teammate"))
                }
                .font(.caption)
                .padding(.horizontal, 8)
                .padding(.vertical, 4)
                .background(Color.primary.opacity(0.06), in: Capsule())
            }

            if cjTargetSlot != "primary" {
                TextField(lang.tr("队员备注名", "Teammate Label"), text: $cjLabel)
                    .textFieldStyle(.roundedBorder)
            }
            TextField(lang.tr("邮箱 / 手机号账号", "Email / Phone Account"), text: $cjAccount)
                .textFieldStyle(.roundedBorder)
            SecureField(lang.tr("Judge 密码", "Judge Password"), text: $cjPassword)
                .textFieldStyle(.roundedBorder)
            Toggle(lang.tr("记住密码到 macOS 钥匙串并自动续登", "Remember password in Keychain & auto-refresh"),
                   isOn: $rememberPassword)
                .controlSize(.small)

            HStack(spacing: 8) {
                Button(lang.tr("获取图形验证码", "Fetch Captcha"), action: fetchCaptcha)
                    .controlSize(.small)
                if !captchaId.isEmpty {
                    TextField(lang.tr("验证码", "Code"), text: $captchaCode)
                        .textFieldStyle(.roundedBorder)
                        .frame(width: 90)
                }
            }
            if let path = captchaSvgPath {
                SVGCaptchaPreview(filePath: path)
                    .frame(height: 44)
                    .clipShape(RoundedRectangle(cornerRadius: 6))
            }

            HStack {
                Button(cjTargetSlot == "new"
                       ? lang.tr("登录并添加提交器", "Sign In & Add Submitter")
                       : lang.tr("登录所选账号", "Sign In to Selected Account"),
                       action: signIn)
                    .buttonStyle(.borderedProminent)
                    .disabled(cjAccount.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || cjPassword.isEmpty)
                if store.snapshot?.auth.judge.loggedIn == true && cjTargetSlot == "primary" {
                    Button(lang.tr("清除主会话", "Clear Primary")) {
                        runJudgeAction {
                            try await store.repository.logoutJudge()
                            return (true, "")
                        }
                    }
                    .buttonStyle(.bordered)
                }
            }
        }
        .disabled(judgeBusy)
    }

    private func selectForRelogin(_ slot: JudgeAccountSlot?, fallback: String = "new") {
        cjTargetSlot = slot?.id ?? fallback
        cjLabel = slot?.label ?? ""
        cjAccount = slot?.accountHint ?? ""
        cjPassword = ""
        clearCaptcha()
    }

    private func clearCaptcha() {
        if let path = captchaSvgPath { try? FileManager.default.removeItem(atPath: path) }
        captchaId = ""
        captchaCode = ""
        captchaSvgPath = nil
    }

    private func fetchCaptcha() {
        judgeBusy = true
        clearCaptcha()
        Task {
            defer { judgeBusy = false }
            if let (id, path) = try? await store.repository.fetchCaptcha() {
                captchaId = id
                captchaSvgPath = path
            } else {
                cjFeedback = lang.tr("无法获取验证码", "Could not fetch CAPTCHA.")
            }
        }
    }

    private func signIn() {
        let (account, password, target, label) = (cjAccount, cjPassword, cjTargetSlot, cjLabel)
        let (id, code, remember) = (captchaId, captchaCode, rememberPassword)
        cjPassword = ""
        runJudgeAction({
            try await store.repository.loginJudge(
                account: account, password: password, captchaId: id, captchaCode: code,
                accountId: target, label: label, rememberPassword: remember
            )
        }, onSuccess: {
            cjAccount = ""
            if target == "new" { cjLabel = "" }
            clearCaptcha()
        })
    }

    private func refreshJudgeAccount(_ slot: JudgeAccountSlot? = nil) {
        runJudgeAction({
            try await store.repository.refreshJudgeAccount(id: slot?.id)
        }, onFailure: {
            if let slot { selectForRelogin(slot) }
        })
    }

    private func runJudgeAction(
        _ action: @escaping () async throws -> (Bool, String),
        onSuccess: @escaping () -> Void = {},
        onFailure: @escaping () -> Void = {}
    ) {
        judgeBusy = true
        cjFeedback = nil
        Task {
            defer { judgeBusy = false }
            do {
                let (ok, message) = try await action()
                cjFeedback = message
                if ok { onSuccess() } else { onFailure() }
            } catch {
                cjFeedback = error.localizedDescription
                onFailure()
            }
            await store.daemonClient.invalidate(workspace: store.selectedWorkspace)
            await store.refreshLocal(force: true)
        }
    }

    private func importSessionPanel() {
        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.allowedContentTypes = [.json]
        panel.message = lang.tr("选择队友已登录导出的 session.json 会话文件", "Select a teammate's Judge session.json file")
        guard panel.runModal() == .OK, let url = panel.url else { return }
        let label = cjLabel
        runJudgeAction({
            try await store.repository.importJudgeSession(filePath: url.path, label: label)
        }, onSuccess: { cjLabel = "" })
    }

    private var gitCodePanel: some View {
        SurfaceCard(padding: 12) {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Label("GitCode CLI (gc)", systemImage: "chevron.left.forwardslash.chevron.right")
                        .font(.system(size: 13.5, weight: .bold))
                    Spacer()
                    if let gc = store.snapshot?.auth.gitcode {
                        SemanticPill(text: gc.loggedIn ? lang.tr("已授权", "ACTIVE") : lang.tr("未登录", "OFFLINE"), compact: true)
                    }
                }

                if let gc = store.snapshot?.auth.gitcode {
                    Text(lang.tr("与 gc 及 git credential 共享凭据", "Shared with gc & git credential"))
                        .font(.system(size: 10.5, design: .monospaced))
                        .foregroundStyle(.secondary)
                    if gc.loggedIn {
                        Text(lang.tr(
                            "当前账号: @\(gc.username ?? "—") · \(gc.protocolName ?? "https")",
                            "Account: @\(gc.username ?? "—") · \(gc.protocolName ?? "https")"
                        ))
                        .font(.system(size: 11, weight: .medium, design: .monospaced))
                        .foregroundStyle(.green)
                    }
                }

                Divider()
                SecureField(lang.tr("GitCode 个人访问令牌 (PAT)", "GitCode Personal Access Token"), text: $gcToken)
                    .textFieldStyle(.roundedBorder)
                Button {
                    isSigningInGC = true
                    let token = gcToken
                    gcToken = ""
                    Task {
                        defer { isSigningInGC = false }
                        if let (ok, message) = try? await store.repository.loginGitCode(token: token) {
                            gcFeedback = message
                            if ok { await store.refreshLocal() }
                        }
                    }
                } label: {
                    if isSigningInGC { ProgressView().controlSize(.small) }
                    else { Text(lang.tr("通过 gc auth login 保存令牌", "Save Token via gc auth login")) }
                }
                .buttonStyle(.borderedProminent)
                .disabled(gcToken.isEmpty || isSigningInGC)
                if let feedback = gcFeedback {
                    Text(feedback).font(.system(size: 11)).foregroundStyle(.secondary)
                }
            }
        }
    }
}

private struct SVGCaptchaPreview: NSViewRepresentable {
    let filePath: String

    func makeNSView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        config.defaultWebpagePreferences.allowsContentJavaScript = false
        let web = WKWebView(frame: .zero, configuration: config)
        web.setValue(false, forKey: "drawsBackground")
        return web
    }

    func updateNSView(_ nsView: WKWebView, context: Context) {
        if let svg = try? String(contentsOfFile: filePath, encoding: .utf8) {
            nsView.loadHTMLString("<html><body style='margin:0;display:flex;align-items:center;justify-content:center;background:#fff;'>\(svg)</body></html>", baseURL: nil)
        }
    }
}
