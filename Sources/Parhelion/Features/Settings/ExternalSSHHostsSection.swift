import AppKit
import SwiftUI
import UniformTypeIdentifiers

struct ExternalSSHHostsSection: View {
    @EnvironmentObject var store: ContestStore
    @UIState private var showLegacySSHConfig = false
    @UIState private var sshCommandText = ""
    @UIState private var customAlias = ""
    @UIState private var selectedKeyFile = ""
    @UIState private var importRole = "npu"
    @UIState private var activateOnImport = true
    @UIState private var isImporting = false
    @UIState private var importFeedback: SSHImportResult? = nil
    @UIState private var deployFeedback: SSHDeployResult? = nil
    @UIState private var testingAlias: String? = nil
    @UIState private var deployingAlias: String? = nil

    private var lang: AppLanguage { store.lang }

    private func isManagedExternal(_ host: SSHHostEntry) -> Bool {
        let lowAlias = host.alias.lowercased()
        let lowHost = host.hostname.lowercased()
        return host.source == "opsb_config"
            || lowAlias.hasPrefix("hw-")
            || lowHost.contains("huaweicloud")
            || lowHost.contains("modelarts")
            || host.alias == store.activeSSHHost
            || store.sshPool.contains(host.alias)
            || store.cpuPool.contains(host.alias)
    }

    var body: some View {
        let externals = store.cannlabStatus?.externalSshHosts ?? []
        let managed = externals.filter(isManagedExternal)
        let others = externals.filter { !isManagedExternal($0) }

        return VStack(alignment: .leading, spacing: 12) {
            importCard

            if let dep = deployFeedback ?? importFeedback?.deploy {
                deployReportCard(dep)
            }

            if let res = store.cannlabTestResult {
                HStack(spacing: 8) {
                    SemanticPill(text: res.ok ? "SSH OK · \(Int(res.latencyMs))ms" : "SSH FAILED", compact: true)
                    Text("\(res.host): \(res.info)")
                        .font(.system(size: 11, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                }
                .padding(8)
                .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.04)))
            }

            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Text(lang.tr("已纳管的华为云 / 外部服务器 (\(managed.count))", "Managed Huawei Cloud / External Servers (\(managed.count))"))
                        .font(.system(size: 12.5, weight: .bold))
                    Spacer()
                }
                if managed.isEmpty {
                    Text(lang.tr(
                        "尚未导入外部服务器。在上方粘贴华为云 ModelArts 的 ssh 连接命令即可一键完成密钥配置、入池与远端加速运行时部署。",
                        "No managed external servers yet. Paste a Huawei Cloud ModelArts ssh command above to auto-configure key, pool, and remote runtime."
                    ))
                    .font(.system(size: 11.5))
                    .foregroundStyle(.secondary)
                } else {
                    ForEach(managed) { host in
                        managedHostCard(host)
                    }
                }
            }

            if !others.isEmpty {
                DisclosureGroup(
                    lang.tr("其他 ~/.ssh/config 主机（共 \(others.count) 台）", "Other ~/.ssh/config Hosts (\(others.count))"),
                    isExpanded: $showLegacySSHConfig
                ) {
                    VStack(spacing: 4) {
                        ForEach(others) { host in
                            compactHostRow(host)
                        }
                    }
                    .padding(.top, 4)
                }
                .font(.system(size: 11.5))
            }
        }
    }

    private var importCard: some View {
        SurfaceCard(padding: 12) {
            VStack(alignment: .leading, spacing: 9) {
                HStack(spacing: 8) {
                    Image(systemName: "cloud.bolt.fill").font(.system(size: 13)).foregroundStyle(Color.accentColor)
                    Text(lang.tr("华为云 / ModelArts 一键配置部署", "Huawei Cloud / ModelArts One-Click Setup & Deploy"))
                        .font(.system(size: 13, weight: .bold))
                    Spacer()
                    Button(lang.tr("粘贴剪贴板", "Paste")) {
                        if let clip = NSPasteboard.general.string(forType: .string) {
                            sshCommandText = clip.trimmingCharacters(in: .whitespacesAndNewlines)
                        }
                    }
                    .controlSize(.mini)
                }

                TextField(
                    lang.tr(
                        "粘贴华为云 SSH 命令，如 ssh -o StrictHostKeyChecking=no -i KeyPair-xxxx.pem ma-user@dev-modelarts-... -p 30000",
                        "Paste SSH command, e.g. ssh -o StrictHostKeyChecking=no -i KeyPair-xxxx.pem ma-user@dev-modelarts-... -p 30000"
                    ),
                    text: $sshCommandText
                )
                .textFieldStyle(.roundedBorder)
                .font(.system(size: 11, design: .monospaced))

                HStack(spacing: 8) {
                    TextField(lang.tr("别名（留空自动 hw-npu）", "Alias (auto hw-npu)"), text: $customAlias)
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 11, design: .monospaced))
                        .frame(maxWidth: 165)

                    Button {
                        pickKeyFile()
                    } label: {
                        let label = selectedKeyFile.isEmpty
                            ? lang.tr("选择 .pem 密钥（可选）", "Pick .pem Key (Optional)")
                            : URL(fileURLWithPath: selectedKeyFile).lastPathComponent
                        Label(label, systemImage: "key.fill")
                            .font(.system(size: 11))
                            .lineLimit(1)
                    }
                    .controlSize(.small)

                    if !selectedKeyFile.isEmpty {
                        Button { selectedKeyFile = "" } label: {
                            Image(systemName: "xmark.circle.fill").font(.system(size: 11)).foregroundStyle(.secondary)
                        }
                        .buttonStyle(.plain)
                    }

                    Spacer()
                }

                HStack(spacing: 8) {
                    Picker("", selection: $importRole) {
                        Text(lang.tr("NPU 池", "NPU Pool")).tag("npu")
                        Text(lang.tr("CPU 池", "CPU Pool")).tag("cpu")
                    }
                    .labelsHidden()
                    .pickerStyle(.segmented)
                    .frame(width: 130)

                    if importRole == "npu" {
                        Toggle(lang.tr("设为主 NPU", "Set Main NPU"), isOn: $activateOnImport)
                            .toggleStyle(.checkbox)
                            .controlSize(.small)
                    }

                    Spacer()

                    Button {
                        let cmd = sshCommandText.trimmingCharacters(in: .whitespacesAndNewlines)
                        guard !cmd.isEmpty else { return }
                        isImporting = true
                        importFeedback = nil
                        deployFeedback = nil
                        Task {
                            let res = await store.importSSHCommand(
                                cmd,
                                alias: customAlias,
                                keyFile: selectedKeyFile,
                                role: importRole,
                                activate: importRole == "npu" && activateOnImport,
                                pool: true,
                                deploy: true
                            )
                            importFeedback = res
                            deployFeedback = res.deploy
                            if res.ok {
                                sshCommandText = ""
                                customAlias = ""
                                selectedKeyFile = ""
                            }
                            isImporting = false
                        }
                    } label: {
                        if isImporting {
                            HStack(spacing: 5) {
                                ProgressView().controlSize(.mini)
                                Text(lang.tr("正在导入并部署...", "Importing & Deploying..."))
                            }
                        } else {
                            Label(lang.tr("一键导入并部署", "Import & Deploy"), systemImage: "bolt.horizontal.circle.fill")
                        }
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.small)
                    .disabled(isImporting || sshCommandText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }

                Text(lang.tr(
                    "自动解析主机/端口/用户，自动从 ~/Downloads 或 ~/.ssh 定位 .pem 私钥并设为 0600 写入 ~/.ssh/config，同时部署远端 DCMI 探针、~/work 与 20× 加速运行时。",
                    "Auto-parses host/port/user, installs .pem key into ~/.ssh (0600), writes ~/.ssh/config, and deploys remote DCMI probe, ~/work, and accelerated NPU runtime."
                ))
                .font(.system(size: 10))
                .foregroundStyle(.secondary)

                if let fb = importFeedback, !fb.ok {
                    HStack(spacing: 6) {
                        Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.red)
                        Text(fb.error ?? lang.tr("导入失败", "Import failed"))
                            .font(.system(size: 11))
                            .foregroundStyle(.red)
                            .textSelection(.enabled)
                    }
                }
            }
        }
    }

    private func deployReportCard(_ dep: SSHDeployResult) -> some View {
        SurfaceCard(padding: 10) {
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 8) {
                    Image(systemName: dep.ok ? "checkmark.seal.fill" : "exclamationmark.triangle.fill")
                        .foregroundStyle(dep.ok ? .green : .orange)
                    Text(lang.tr("部署报告 · \(dep.host)", "Deploy Report · \(dep.host)"))
                        .font(.system(size: 12, weight: .bold))
                    if let soc = dep.socName, !soc.isEmpty {
                        SemanticPill(text: soc, compact: true)
                    }
                    if let sdk = dep.sdkVersion, !sdk.isEmpty {
                        SemanticPill(text: "CANN \(sdk)", compact: true)
                    }
                    if let ms = dep.sshLatencyMs {
                        SemanticPill(text: "\(Int(ms))ms", compact: true)
                    }
                    Spacer()
                    Button {
                        deployFeedback = nil
                        importFeedback = nil
                    } label: {
                        Image(systemName: "xmark").font(.system(size: 10))
                    }
                    .buttonStyle(.plain)
                }

                if dep.ok {
                    let vcpuText: String = {
                        if let cg = dep.cgroupVcpus, let hostC = dep.hostCpus {
                            return cg < hostC ? "\(cg) vCPU (宿主机 \(hostC) 核)" : "\(cg) vCPU"
                        }
                        return "—"
                    }()
                    let memText = dep.cgroupMemGib.map { String(format: "%.0f GiB", $0) } ?? "—"
                    let rtCount = dep.runtimeFilesCount ?? 0
                    Text(lang.tr(
                        "容器配额：\(vcpuText) / \(memText) · Python \(dep.pythonVersion ?? "?") · 已同步探针 + \(rtCount) 个加速运行时文件",
                        "Quota: \(vcpuText) / \(memText) · Python \(dep.pythonVersion ?? "?") · Probe + \(rtCount) runtime helpers deployed"
                    ))
                    .font(.system(size: 10.5, design: .monospaced))
                    .foregroundStyle(.secondary)
                    if let envPath = dep.toolchainEnv, !envPath.isEmpty {
                        Text("CANN: \(envPath)  |  Work: \(dep.workRoot ?? "~/work")")
                            .font(.system(size: 10, design: .monospaced))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                            .truncationMode(.middle)
                    }
                } else if let err = dep.error, !err.isEmpty {
                    Text(err).font(.system(size: 11)).foregroundStyle(.red).textSelection(.enabled)
                }
            }
        }
    }

    private func managedHostCard(_ host: SSHHostEntry) -> some View {
        let isPrimary = host.alias == store.activeSSHHost
        let inPool = isPrimary || store.sshPool.contains(host.alias)
        let inCpuPool = store.cpuPool.contains(host.alias)
        let isHw = host.hostname.lowercased().contains("huaweicloud") || host.hostname.lowercased().contains("modelarts")

        return SurfaceCard(padding: 10) {
            VStack(alignment: .leading, spacing: 6) {
                HStack(spacing: 8) {
                    Circle().fill(isPrimary || inPool ? Color.green : Color.secondary.opacity(0.4)).frame(width: 7, height: 7)
                    Text(host.alias).font(.system(size: 12.5, weight: .bold, design: .monospaced))
                    if isHw {
                        SemanticPill(text: lang.tr("华为云", "Huawei Cloud"), compact: true)
                    }
                    if isPrimary {
                        SemanticPill(text: lang.tr("主 NPU", "MAIN NPU"), compact: true)
                    }
                    Spacer()
                    Button {
                        deployingAlias = host.alias
                        Task {
                            deployFeedback = await store.deploySSHHost(host.alias)
                            deployingAlias = nil
                        }
                    } label: {
                        if deployingAlias == host.alias {
                            ProgressView().controlSize(.mini)
                        } else {
                            Label(lang.tr("一键部署", "Deploy"), systemImage: "shippingbox.and.arrow.backward")
                        }
                    }
                    .controlSize(.mini)
                    .disabled(deployingAlias != nil)

                    Button {
                        testingAlias = host.alias
                        Task {
                            store.cannlabTestResult = try? await store.repository.testSSH(host.alias)
                            testingAlias = nil
                        }
                    } label: {
                        if testingAlias == host.alias {
                            ProgressView().controlSize(.mini)
                        } else {
                            Text(lang.tr("测试", "Test"))
                        }
                    }
                    .controlSize(.mini)
                    .disabled(testingAlias != nil)
                }

                HStack(spacing: 10) {
                    Text("\(host.user)@\(host.hostname):\(host.port)")
                        .font(.system(size: 10.5, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                    if !host.identityFile.isEmpty {
                        Text("🔑 \(host.identityFile)")
                            .font(.system(size: 10, design: .monospaced))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                            .truncationMode(.middle)
                    }
                    Spacer()
                }

                HStack(spacing: 10) {
                    Toggle(lang.tr("NPU 池", "NPU Pool"), isOn: Binding(
                        get: { inPool },
                        set: { m in Task { await store.setDevicePool(host.alias, member: m) } }
                    )).toggleStyle(.checkbox).controlSize(.mini).disabled(isPrimary)

                    Toggle(lang.tr("CPU 池", "CPU Pool"), isOn: Binding(
                        get: { inCpuPool },
                        set: { m in Task { await store.setCpuPool(host.alias, member: m) } }
                    )).toggleStyle(.checkbox).controlSize(.mini).disabled(isPrimary)

                    Spacer()

                    Button(lang.tr("设为主 NPU", "Main NPU")) {
                        Task { await store.selectSSHHost(host.alias) }
                    }
                    .controlSize(.mini)
                    .disabled(isPrimary || inCpuPool)
                }
            }
        }
    }

    private func compactHostRow(_ host: SSHHostEntry) -> some View {
        let isPrimary = host.alias == store.activeSSHHost
        let inPool = isPrimary || store.sshPool.contains(host.alias)
        let inCpuPool = store.cpuPool.contains(host.alias)
        return HStack(spacing: 6) {
            Text(host.alias).font(.system(size: 11, weight: .semibold, design: .monospaced))
            Text("\(host.user)@\(host.hostname):\(host.port)")
                .font(.system(size: 10, design: .monospaced)).foregroundStyle(.secondary)
                .lineLimit(1).truncationMode(.middle)
            Spacer()
            Button {
                testingAlias = host.alias
                Task {
                    store.cannlabTestResult = try? await store.repository.testSSH(host.alias)
                    testingAlias = nil
                }
            } label: {
                if testingAlias == host.alias { ProgressView().controlSize(.mini) }
                else { Text(lang.tr("测试", "Test")) }
            }
            .controlSize(.mini)
            .disabled(testingAlias != nil)
            Toggle(lang.tr("NPU 池", "NPU Pool"), isOn: Binding(
                get: { inPool },
                set: { m in Task { await store.setDevicePool(host.alias, member: m) } }
            )).toggleStyle(.checkbox).controlSize(.mini).disabled(isPrimary)
            Toggle(lang.tr("CPU 池", "CPU Pool"), isOn: Binding(
                get: { inCpuPool },
                set: { m in Task { await store.setCpuPool(host.alias, member: m) } }
            )).toggleStyle(.checkbox).controlSize(.mini).disabled(isPrimary)
            Button(lang.tr("设为主 NPU", "Main NPU")) {
                Task { await store.selectSSHHost(host.alias) }
            }.controlSize(.mini).disabled(isPrimary || inCpuPool)
        }
        .padding(.vertical, 2)
    }

    private func pickKeyFile() {
        let panel = NSOpenPanel()
        panel.title = lang.tr("选择 SSH 私钥文件 (.pem)", "Select SSH Private Key (.pem)")
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = false
        panel.showsHiddenFiles = true
        panel.directoryURL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Downloads")
        if panel.runModal() == .OK, let url = panel.url {
            selectedKeyFile = url.path
        }
    }
}
