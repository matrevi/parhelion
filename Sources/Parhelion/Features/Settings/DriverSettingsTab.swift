import SwiftUI

struct DriverSettingsTab: View {
    @EnvironmentObject var store: ContestStore
    @State private var modelEdits: [String: String] = [:]

    private var lang: AppLanguage { store.lang }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            headerCard
            ScrollView {
                LazyVStack(spacing: 8) {
                    ForEach(store.driverDiagnostics) { diag in
                        driverRowCard(diag)
                    }
                }
            }
        }
        .onAppear {
            // 4.4.9: reload every time, so a model or Harness changed from the CLI shows here.
            modelEdits = [:]
            Task { await store.reloadDriverDoctor() }
        }
    }

    private var headerCard: some View {
        SurfaceCard(padding: 12) {
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 10) {
                    Image(systemName: "terminal.fill")
                        .font(.system(size: 20))
                        .foregroundStyle(Color.accentColor)
                    VStack(alignment: .leading, spacing: 3) {
                        HStack(spacing: 6) {
                            Text(lang.tr("统一 Harness 驱动控制", "Unified Harness Driver"))
                                .font(.system(size: 13.5, weight: .bold))
                            SemanticPill(text: store.activeDriver.uppercased(), compact: true)
                            if store.minimalMode {
                                SemanticPill(text: lang.tr("全局极简 MCP", "MINIMAL MCP"), compact: true)
                            } else if !store.minimalProblems.isEmpty {
                                SemanticPill(
                                    text: lang.tr("A/B 极简 \(store.minimalProblems.count) 题", "A/B MINIMAL \(store.minimalProblems.count)"),
                                    compact: true
                                )
                            }
                        }
                        Text(lang.tr(
                            "选择默认调优对话 Harness（GUI Deep-Link / Headless CLI），并一键向当前工作区投影 Skills 与 MCP。",
                            "Select active Harness Driver (GUI Deep-Link / Headless CLI) and sync isolated workspace Skills & MCP."
                        ))
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                    }
                    Spacer()
                    Button {
                        Task { await store.reloadDriverDoctor() }
                    } label: {
                        if store.isLoadingDrivers {
                            ProgressView().controlSize(.small)
                        } else {
                            Label(lang.tr("刷新 Doctor", "Doctor"), systemImage: "stethoscope")
                                .font(.system(size: 11))
                        }
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                    .disabled(store.isLoadingDrivers)

                    Button {
                        Task { await store.syncActiveDriverWorkspace() }
                    } label: {
                        if store.isSyncingDriver {
                            ProgressView().controlSize(.small)
                        } else {
                            Label(lang.tr("同步工作区", "Sync Workspace"), systemImage: "arrow.triangle.2.circlepath")
                                .font(.system(size: 11, weight: .semibold))
                        }
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.small)
                    .disabled(store.isSyncingDriver || store.selectedWorkspace.isEmpty)
                }

                Divider()

                Toggle(isOn: Binding(
                    get: { store.allowSameHarnessWorkers },
                    set: { enabled in Task { await store.setSameHarnessWorkers(enabled) } }
                )) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(lang.tr("允许同 Harness 派发外部 Worker", "Allow same-Harness managed workers"))
                            .font(.system(size: 11.5, weight: .semibold))
                        Text(lang.tr(
                            "开启后，主控可通过 Parhelion MCP 向当前默认 Harness（\(store.activeDriver)）派发受管 Worker 与 bench_reviewer 席位。",
                            "When enabled, the orchestrator can dispatch managed workers and bench_reviewer seats on its own active Harness (\(store.activeDriver))."
                        ))
                        .font(.system(size: 10.5))
                        .foregroundStyle(.secondary)
                    }
                }
                .toggleStyle(.switch)
                .controlSize(.small)

                Divider()

                Toggle(isOn: Binding(
                    get: { store.minimalMode },
                    set: { enabled in Task { await store.setMinimalMode(enabled) } }
                )) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(lang.tr("极简模式（仅 NPU/CPU 调度 + 提交 MCP）", "Minimal Mode (NPU/CPU Scheduling + Submit MCP Only)"))
                            .font(.system(size: 11.5, weight: .semibold))
                        Text(lang.tr(
                            "总开关：开启后关闭黑板/战情室/卡住引导/Dreamer/知识库，仅向 Worker 暴露 test/submit_gate/agent_report 等 6 个工具并用一句话提示词启动，让基模自由探索并在有突破时汇报主控。",
                            "Master switch: disables blackboard, war room, guidance, Dreamer, and KB; exposes only 6 core test/submit/report tools to workers with a 1-sentence prompt so foundation models iterate freely."
                        ))
                        .font(.system(size: 10.5))
                        .foregroundStyle(.secondary)
                    }
                }
                .toggleStyle(.switch)
                .controlSize(.small)

                if !store.minimalMode {
                    minimalProblemsSection
                }
            }
        }
    }

    private var minimalProblemsSection: some View {
        let snapshotTitles = (store.snapshot?.problems ?? []).map(\.title)
        let extraTitles = store.minimalProblems.filter { p in
            !snapshotTitles.contains { $0.caseInsensitiveCompare(p) == .orderedSame }
        }
        let allTitles = snapshotTitles + extraTitles
        let selectedKeys = Set(store.minimalProblems.map { $0.lowercased() })
        return VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Text(lang.tr(
                    "按题 A/B 分流（选中题走极简 6 工具，其余走原完整模式，共享 NPU/CPU 与提交队列）",
                    "Per-Problem A/B Split (selected use 6-tool minimal mode, rest use full mode; shared NPU/CPU & submit queue)"
                ))
                .font(.system(size: 10.5, weight: .medium))
                .foregroundStyle(.secondary)
                Spacer()
                if !store.minimalProblems.isEmpty {
                    Button(lang.tr("清空", "Clear")) {
                        Task { await store.setMinimalProblems([]) }
                    }
                    .buttonStyle(.borderless)
                    .font(.system(size: 10.5, weight: .semibold))
                }
            }
            if !allTitles.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(allTitles, id: \.self) { title in
                            let selected = selectedKeys.contains(title.lowercased())
                            Button {
                                Task { await store.toggleMinimalProblem(title) }
                            } label: {
                                HStack(spacing: 4) {
                                    Image(systemName: selected ? "bolt.fill" : "circle")
                                        .font(.system(size: 9))
                                    Text(title)
                                        .font(.system(size: 10.5, weight: selected ? .semibold : .regular, design: .monospaced))
                                        .lineLimit(1)
                                }
                                .padding(.horizontal, 8)
                                .padding(.vertical, 4)
                                .background(
                                    Capsule().fill(selected ? Color.orange.opacity(0.18) : Color.primary.opacity(0.06))
                                )
                                .overlay(
                                    Capsule().stroke(selected ? Color.orange.opacity(0.6) : Color.clear, lineWidth: 1)
                                )
                                .foregroundStyle(selected ? Color.orange : Color.primary)
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }
            }
        }
    }

    private func driverRowCard(_ diag: DriverDiagnosticModel) -> some View {
        let isActive = diag.active || diag.kind == store.activeDriver
        return SurfaceCard(highlighted: isActive, highlightColor: .accentColor, padding: 11) {
            HStack(alignment: .top, spacing: 10) {
                VStack(alignment: .leading, spacing: 5) {
                    HStack(spacing: 6) {
                        Text(diag.displayName)
                            .font(.system(size: 13, weight: .bold))
                        if isActive {
                            SemanticPill(text: lang.tr("当前默认", "ACTIVE"), compact: true)
                        }
                        SemanticPill(
                            text: diag.installed ? "OK" : lang.tr("未安装", "MISSING"),
                            compact: true
                        )
                        if diag.installed {
                            SemanticPill(
                                text: diag.authOk ? "AUTH" : "NOAUTH",
                                compact: true
                            )
                        }
                        if !diag.protocolName.isEmpty {
                            Text(diag.protocolName)
                                .font(.system(size: 10, weight: .medium, design: .monospaced))
                                .foregroundStyle(.secondary)
                                .padding(.horizontal, 6)
                                .padding(.vertical, 2)
                                .background(Capsule().fill(Color.primary.opacity(0.06)))
                        }
                    }

                    HStack(spacing: 8) {
                        if let guiLabel = diag.guiDisplayLabel {
                            let schemeText = diag.urlScheme.isEmpty ? "" : " · \(diag.urlScheme)://"
                            let verText = diag.guiVersion.isEmpty ? "" : " v\(diag.guiVersion)"
                            HStack(spacing: 4) {
                                Image(systemName: "macwindow")
                                    .font(.system(size: 9.5))
                                Text("\(guiLabel)\(verText)\(schemeText)")
                                    .font(.system(size: 10.5, weight: .semibold, design: .monospaced))
                            }
                            .foregroundStyle(.teal)
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(RoundedRectangle(cornerRadius: 5).fill(Color.teal.opacity(0.12)))
                        }

                        if !diag.version.isEmpty {
                            Text(diag.version)
                                .font(.system(size: 10.5, design: .monospaced))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                        }
                    }

                    DriverSuspensionBanner(driver: diag.kind)

                    Text(diag.detail)
                        .font(.system(size: 10.5))
                        .foregroundStyle(.secondary)
                        .lineLimit(2)

                    if let selected = diag.workerModel {
                        let model = Binding<String>(
                            get: { modelEdits[diag.kind] ?? selected },
                            set: { modelEdits[diag.kind] = $0 }
                        )
                        HStack {
                            Text(lang.tr("Worker 模型", "Worker model")).font(.caption)
                            TextField("Model", text: model).textFieldStyle(.roundedBorder)
                                .frame(maxWidth: 220)
                            Button {
                                let value = model.wrappedValue.trimmingCharacters(in: .whitespacesAndNewlines)
                                Task {
                                    await store.setWorkerModel(value, driver: diag.kind)
                                    modelEdits[diag.kind] = nil  // show the saved value from the reloaded doctor
                                }
                            } label: { Image(systemName: "checkmark") }
                            .help(lang.tr("保存模型", "Save model"))
                            .disabled(model.wrappedValue == selected
                                      || model.wrappedValue.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                        }
                    }

                    if !diag.binaryPath.isEmpty {
                        Text(diag.binaryPath)
                            .font(.system(size: 9.5, design: .monospaced))
                            .foregroundStyle(.tertiary)
                            .lineLimit(1)
                            .truncationMode(.middle)
                    }
                }

                Spacer()

                VStack(alignment: .trailing, spacing: 6) {
                    // 4.4 P34: only ticked Harnesses may run workers and doc scouts.
                    Toggle(lang.tr("可用", "Available"), isOn: Binding(
                        get: { diag.available },
                        set: { on in Task { await store.setDriverAvailable(diag.kind, on) } }
                    ))
                    .toggleStyle(.checkbox)
                    .controlSize(.small)
                    .help(lang.tr("勾选后主控才能用这个 Harness 开 worker 与文档侦察席",
                                  "Only ticked Harnesses may run workers and doc scouts"))
                    if !isActive {
                        Button(lang.tr("设为默认", "Select")) {
                            Task { await store.selectHarnessDriver(diag.kind) }
                        }
                        .buttonStyle(.borderedProminent)
                        .controlSize(.small)
                    }
                    Button(lang.tr("同步 MCP", "Sync")) {
                        Task { await store.syncActiveDriverWorkspace(driver: diag.kind) }
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.mini)
                    .disabled(store.isSyncingDriver || store.selectedWorkspace.isEmpty)
                }
            }
        }
    }
}
