import AppKit
import SwiftUI
import UniformTypeIdentifiers

struct CANNLabAddAccountSheet: View {
    @EnvironmentObject var store: ContestStore
    @Environment(\.dismiss) private var dismiss

    @UIState private var label: String = ""
    @UIState private var accountId: String = ""
    @UIState private var isSaving: Bool = false
    let onCreated: (String) -> Void

    private var lang: AppLanguage { store.lang }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(lang.tr("添加 CANNLab 账号", "Add CANNLab Account"))
                .font(.system(size: 14, weight: .bold))
            Text(lang.tr("每个账号拥有完全隔离的凭据、密钥与隧道，可同时登录多个 GitCode CANNLab 账号。",
                         "Each account has isolated credentials, keys, and tunnels so multiple GitCode CANNLab accounts stay signed in simultaneously."))
                .font(.system(size: 11)).foregroundStyle(.secondary)

            TextField(lang.tr("备注名 (如: 主号 / 备用号2)", "Label (e.g. Account 2)"), text: $label)
                .textFieldStyle(.roundedBorder)
            TextField(lang.tr("账号 ID (可选，留空自动生成如 acct-2)", "Account ID (optional, auto-generated if empty)"), text: $accountId)
                .textFieldStyle(.roundedBorder)

            HStack {
                Spacer()
                Button(lang.tr("取消", "Cancel")) { dismiss() }
                Button(lang.tr("创建并去登录", "Create & Sign In")) {
                    isSaving = true
                    Task {
                        let created = await store.addCANNLabAccount(id: accountId, label: label)
                        isSaving = false
                        if let created {
                            dismiss()
                            onCreated(created)
                        }
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(isSaving)
            }
        }
        .padding(18)
        .frame(width: 400)
    }
}

struct CANNLabLoginSheet: View {
    @EnvironmentObject var store: ContestStore
    @Environment(\.dismiss) private var dismiss

    let account: CANNLabAccount
    @UIState private var mode: String = "manual"
    @UIState private var authUrl: String = ""
    @UIState private var callbackUrl: String = ""
    @UIState private var statusMsg: String? = nil
    @UIState private var isBusy: Bool = false

    private var lang: AppLanguage { store.lang }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(lang.tr("登录 CANNLab 账号：\(account.label)", "Sign In CANNLab: \(account.label)"))
                .font(.system(size: 14, weight: .bold))

            Picker("", selection: $mode) {
                Text(lang.tr("无痕/手动回调 (推荐多账号)", "Manual / Incognito")).tag("manual")
                Text(lang.tr("浏览器自动回调", "Browser Callback")).tag("browser")
            }
            .pickerStyle(.segmented)

            Text(mode == "manual"
                 ? lang.tr("点击「生成授权链接」，用无痕窗口登录目标 GitCode 账号并授权后，把地址栏里的完整回调 URL 粘贴到下方。",
                           "Generate the OAuth URL, open it in a private/incognito window for the target GitCode account, then paste the redirected callback URL below.")
                 : lang.tr("将启动本机回调监听并打开系统默认浏览器完成 OAuth 授权。",
                           "Starts a local callback listener and opens your default browser for OAuth."))
                .font(.system(size: 11)).foregroundStyle(.secondary)

            HStack(spacing: 8) {
                Button {
                    isBusy = true
                    statusMsg = nil
                    Task {
                        let res = try? await store.repository.startCANNLabLogin(
                            accountId: account.id,
                            manual: mode == "manual",
                            noBrowser: mode == "manual"
                        )
                        isBusy = false
                        if let res, (res["ok"] as? Bool) == true {
                            authUrl = (res["auth_url"] as? String) ?? ""
                            store.ensureCANNLabRefreshTimer()
                            statusMsg = lang.tr("授权链接已就绪", "Authorization URL ready")
                        } else {
                            statusMsg = (res?["error"] as? String) ?? lang.tr("启动登录失败", "Failed to start login")
                        }
                    }
                } label: {
                    if isBusy { ProgressView().controlSize(.small) }
                    else { Text(lang.tr("生成授权链接", "Generate Auth URL")) }
                }
                .buttonStyle(.borderedProminent)
                .disabled(isBusy)

                Button(lang.tr("导入凭据 ZIP", "Import ZIP")) { importZip() }
                    .buttonStyle(.bordered)
            }

            if !authUrl.isEmpty {
                VStack(alignment: .leading, spacing: 6) {
                    Text(authUrl)
                        .font(.system(size: 10, design: .monospaced))
                        .textSelection(.enabled)
                        .lineLimit(3)
                        .padding(8)
                        .background(RoundedRectangle(cornerRadius: 6).fill(Color.primary.opacity(0.05)))
                    HStack(spacing: 8) {
                        Button(lang.tr("复制链接 (推荐无痕打开)", "Copy URL")) {
                            NSPasteboard.general.clearContents()
                            NSPasteboard.general.setString(authUrl, forType: .string)
                            statusMsg = lang.tr("已复制授权链接", "Copied URL")
                        }.controlSize(.small)
                        Button(lang.tr("在默认浏览器打开", "Open in Browser")) {
                            if let u = URL(string: authUrl) { NSWorkspace.shared.open(u) }
                        }.controlSize(.small)
                    }
                }
            }

            if mode == "manual" && !authUrl.isEmpty {
                TextField("http://127.0.0.1:3000/extension/callback?code=...", text: $callbackUrl)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(size: 11, design: .monospaced))
                Button(lang.tr("提交回调地址完成登录", "Complete Login")) {
                    isBusy = true
                    Task {
                        let res = try? await store.repository.completeCANNLabManualLogin(accountId: account.id, callbackUrl: callbackUrl)
                        isBusy = false
                        if let res, (res["ok"] as? Bool) == true {
                            await store.reloadCANNLabStatus()
                            dismiss()
                        } else {
                            statusMsg = (res?["error"] as? String) ?? lang.tr("授权验证失败", "Authorization failed")
                        }
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(callbackUrl.trimmingCharacters(in: .whitespaces).isEmpty || isBusy)
            }

            if let msg = statusMsg {
                Text(msg).font(.system(size: 11)).foregroundStyle(.secondary)
            }

            HStack {
                Spacer()
                Button(lang.tr("关闭", "Close")) { dismiss() }
            }
        }
        .padding(18)
        .frame(width: 480)
    }

    private func importZip() {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.zip]
        panel.canChooseFiles = true
        guard panel.runModal() == .OK, let url = panel.url else { return }
        isBusy = true
        Task {
            let res = try? await store.repository.importCANNLabCredentialsZip(accountId: account.id, zipPath: url.path)
            isBusy = false
            if (res?["ok"] as? Bool) == true {
                await store.reloadCANNLabStatus()
                dismiss()
            } else {
                statusMsg = (res?["error"] as? String) ?? lang.tr("导入失败", "Import failed")
            }
        }
    }
}

struct CANNLabWebTokenSheet: View {
    @EnvironmentObject var store: ContestStore
    @Environment(\.dismiss) private var dismiss

    let account: CANNLabAccount
    @UIState private var token: String = ""
    @UIState private var isSaving: Bool = false

    private var lang: AppLanguage { store.lang }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(lang.tr("配置 GitCode 卡时 Token（GITCODE_ACCESS_TOKEN）", "GitCode Quota Token (GITCODE_ACCESS_TOKEN)"))
                .font(.system(size: 14, weight: .bold))
            Text(lang.tr("CANNLab CLI 本身的 OAuth 暂不开放卡时接口；如需实时读取 A2/A3/A5 剩余卡时与积分，请在浏览器打开 gitcode.com → F12 → Application → Cookies → https://gitcode.com，复制 GITCODE_ACCESS_TOKEN（以 eyJ... 开头）粘贴到下方（支持带 Bearer 前缀，仅存于本机 0600 文件，对 worker 沙箱禁读）。",
                         "CANNLab CLI OAuth does not expose billing quotas directly. Open gitcode.com → DevTools → Application → Cookies → https://gitcode.com and paste GITCODE_ACCESS_TOKEN (starts with eyJ...; stored locally at 0600, denied to workers)."))
                .font(.system(size: 11)).foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            SecureField("GITCODE_ACCESS_TOKEN (eyJ...)", text: $token)
                .textFieldStyle(.roundedBorder)
                .font(.system(size: 11, design: .monospaced))

            HStack {
                if account.hasWebToken {
                    Button(lang.tr("清除 Token", "Clear"), role: .destructive) {
                        isSaving = true
                        Task {
                            _ = await store.setCANNLabWebToken(accountId: account.id, token: "")
                            isSaving = false
                            dismiss()
                        }
                    }
                }
                Spacer()
                Button(lang.tr("取消", "Cancel")) { dismiss() }
                Button(lang.tr("保存并同步卡时", "Save & Sync")) {
                    isSaving = true
                    Task {
                        let ok = await store.setCANNLabWebToken(accountId: account.id, token: token)
                        isSaving = false
                        if ok { dismiss() }
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(token.trimmingCharacters(in: .whitespaces).isEmpty || isSaving)
            }
        }
        .padding(18)
        .frame(width: 460)
    }
}

struct CANNLabPollSheet: View {
    @EnvironmentObject var store: ContestStore
    @Environment(\.dismiss) private var dismiss

    let accountId: String
    let env: CANNLabEnvironment
    @UIState private var intervalText: String = "1"
    @UIState private var maxAttemptsText: String = "0"
    @UIState private var timeoutMinText: String = "180"
    @UIState private var autoConnect: Bool = true
    @UIState private var alias: String = ""
    @UIState private var portText: String = ""
    @UIState private var activateMain: Bool = false
    @UIState private var joinPool: Bool = true
    @UIState private var joinCpuPool: Bool = false

    private var lang: AppLanguage { store.lang }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(lang.tr("轮询启动抢卡：\(env.name)", "Polling Start: \(env.name)"))
                .font(.system(size: 14, weight: .bold))
            Text(lang.tr("遇到资源不足时自动按间隔重试，直到成功开机；如勾选自动连接，开机后将立刻拉起 port-forward 隧道并绑定到 Parhelion。",
                         "Retries automatically on resource shortage until RUNNING, then optionally opens the tunnel and binds it to Parhelion."))
                .font(.system(size: 11)).foregroundStyle(.secondary)

            Grid(alignment: .leading, horizontalSpacing: 10, verticalSpacing: 8) {
                GridRow {
                    Text(lang.tr("重试间隔 (秒)", "Interval (s)")).font(.system(size: 11)).foregroundStyle(.secondary)
                    HStack(spacing: 5) {
                        TextField("1", text: $intervalText).textFieldStyle(.roundedBorder).frame(width: 55)
                        ForEach([1, 3, 5, 15], id: \.self) { interval in
                            Button("\(interval)s") { intervalText = String(interval) }
                                .buttonStyle(.bordered).controlSize(.small)
                        }
                    }
                }
                GridRow {
                    Text(lang.tr("最大次数 (0=无限)", "Max Attempts (0=∞)")).font(.system(size: 11)).foregroundStyle(.secondary)
                    TextField("0", text: $maxAttemptsText).textFieldStyle(.roundedBorder).frame(width: 90)
                }
                GridRow {
                    Text(lang.tr("超时 (分钟，0=无限)", "Timeout (min, 0=∞)")).font(.system(size: 11)).foregroundStyle(.secondary)
                    TextField("180", text: $timeoutMinText).textFieldStyle(.roundedBorder).frame(width: 90)
                }
            }

            Toggle(lang.tr("抢到机器后自动建立隧道并写入 ~/.ssh/config", "Auto-connect tunnel & ~/.ssh/config on success"), isOn: $autoConnect)
                .font(.system(size: 11.5))

            if autoConnect {
                HStack(spacing: 8) {
                    TextField(lang.tr("SSH 别名 (可选)", "SSH alias (optional)"), text: $alias).textFieldStyle(.roundedBorder)
                    TextField(lang.tr("本地端口 (可选)", "Port (auto)"), text: $portText).textFieldStyle(.roundedBorder).frame(width: 110)
                }
                if env.isNPU {
                    HStack(spacing: 16) {
                        Toggle(lang.tr("设为主 NPU", "Set Main NPU"), isOn: $activateMain).font(.system(size: 11))
                        Toggle(lang.tr("加入 NPU 池", "Join NPU Pool"), isOn: $joinPool).font(.system(size: 11))
                    }
                } else {
                    Toggle(lang.tr("加入 CPU 编译/仿真池", "Join CPU Build & Sim Pool"), isOn: $joinCpuPool)
                        .font(.system(size: 11))
                }
            }

            HStack {
                Spacer()
                Button(lang.tr("取消", "Cancel")) { dismiss() }
                Button(lang.tr("开始后台轮询", "Start Background Poll")) {
                    let interval = max(1, Int(intervalText) ?? 1)
                    let maxAtt = max(0, Int(maxAttemptsText) ?? 0)
                    let timeoutSec = min(Int.max / 60, max(0, Int(timeoutMinText) ?? 180)) * 60
                    let port = Int(portText) ?? 0
                    let doActivate = autoConnect && env.isNPU && activateMain
                    let doPool = autoConnect && env.isNPU && joinPool
                    Task {
                        await store.startCANNLabPoll(
                            accountId: accountId,
                            envId: env.id,
                            envName: env.name,
                            intervalSec: interval,
                            maxAttempts: maxAtt,
                            timeoutSec: timeoutSec,
                            autoConnect: autoConnect,
                            alias: alias.trimmingCharacters(in: .whitespaces),
                            localPort: port,
                            activate: doActivate,
                            pool: doPool,
                            cpuPool: autoConnect && !env.isNPU && joinCpuPool
                        )
                        dismiss()
                    }
                }
                .buttonStyle(.borderedProminent)
            }
        }
        .padding(18)
        .frame(width: 440)
        .onAppear {
            if alias.isEmpty { alias = env.sshAlias ?? "" }
            if portText.isEmpty, let p = env.tunnel?.localPort { portText = "\(p)" }
            joinCpuPool = env.inCpuPool ?? false
        }
    }
}
