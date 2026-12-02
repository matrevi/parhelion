import SwiftUI

enum SquadSprintMode: String, CaseIterable {
    case pipeline, dual, full, explore, race

    var hasSeatCount: Bool { self == .pipeline || self == .race }

    func label(_ lang: AppLanguage) -> String {
        switch self {
        case .pipeline: return lang.tr("环节流水线", "Pipeline")
        case .dual: return lang.tr("算法＋数据双轨", "Algorithm + dataflow")
        case .full: return lang.tr("双轨＋校准", "Dual + calibration")
        case .explore: return lang.tr("主力＋架构师", "Solo + architect")
        case .race: return lang.tr("多路赛马", "Race")
        }
    }

    func seatNames(count: Int) -> [String] {
        switch self {
        case .pipeline: return ["recon"] + (1...count).map { "impl-\($0)" } + ["integrator", "harness"]
        case .dual: return ["algorithm", "dataflow"]
        case .full: return ["algorithm", "dataflow", "calibration"]
        case .explore: return ["solo", "architect"]
        case .race: return (1...count).map { "race-\($0)" }
        }
    }
}

struct SpawnExternalWorkerSheet: View {
    let lang: AppLanguage
    let eligibleDrivers: [AgentReadyDriverHot]
    let problems: [String]
    let initialDriver: String
    let initialProblem: String
    let onDismiss: () -> Void
    let onSpawn: (String, String, String, String, String, String, String) -> Void

    var onStartSquad: ((String, String, String, Int?) -> Void)? = nil

    @UIState private var squad = false
    @UIState private var mode: SquadSprintMode = .pipeline
    @UIState private var seatCount = 2
    @UIState private var driver: String = ""
    @UIState private var roleLabel: String = "impl"
    @UIState private var problem: String = ""
    @UIState private var collabMode: String = "orthogonal"
    @UIState private var axis: String = ""
    @UIState private var worktreeMode: String = "isolated"
    @UIState private var taskPrompt: String = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                Label(lang.tr("派发任务", "Launch agents"), systemImage: "point.3.connected.trianglepath.dotted")
                    .font(.headline)
                Spacer()
                Button(lang.tr("取消", "Cancel"), action: onDismiss)
            }
            Divider()

            if onStartSquad != nil {
                Picker(lang.tr("派发模式", "Launch mode"), selection: $squad) {
                    Text(lang.tr("单兵派发", "Single")).tag(false)
                    Text(lang.tr("整组协作", "Squad")).tag(true)
                }
                .pickerStyle(.segmented)
            }
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    Text("Harness").font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                    Picker("", selection: $driver) {
                        ForEach(eligibleDrivers) { d in Text(d.displayName).tag(d.kind) }
                    }
                    .labelsHidden()
                }
                VStack(alignment: .leading, spacing: 4) {
                    Text(lang.tr("目标算子 Squad", "Problem Squad")).font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                    Picker("", selection: $problem) {
                        if !squad { Text(lang.tr("工作区全局", "Workspace Root")).tag("") }
                        ForEach(problems, id: \.self) { p in Text(p).tag(p) }
                    }
                    .labelsHidden()
                }
            }

            if squad {
                Picker(lang.tr("冲刺模式", "Sprint mode"), selection: $mode) {
                    ForEach(SquadSprintMode.allCases, id: \.self) { Text($0.label(lang)).tag($0) }
                }
                if mode.hasSeatCount {
                    Stepper(value: $seatCount, in: 1...4) {
                        Text("\(mode == .pipeline ? lang.tr("实现席位", "Implementation seats") : lang.tr("赛马席位", "Race seats")) · \(seatCount)")
                    }
                }
                Text(mode.seatNames(count: seatCount).joined(separator: " · "))
                    .font(.system(.callout, design: .monospaced))
                    .textSelection(.enabled)
            } else {
                singleForm
            }

            HStack {
                Spacer()
                Button(squad ? lang.tr("启动整组", "Launch Squad") : lang.tr("立即派发", "Launch Worker")) {
                    if squad {
                        onStartSquad?(driver, problem, mode.rawValue, mode.hasSeatCount ? seatCount : nil)
                    } else {
                        let role = roleLabel.isEmpty ? (collabMode == "explore" ? "architect" : "worker") : roleLabel
                        onSpawn(driver, role, problem, collabMode == "explore" ? "orthogonal" : collabMode,
                                axis, worktreeMode, taskPrompt)
                    }
                }
                .buttonStyle(.borderedProminent)
                .disabled(driver.isEmpty || (squad ? !problems.contains(problem)
                                             : taskPrompt.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                                               || (roleLabel == "bench_reviewer" && !problems.contains(problem))))
            }
        }
        .padding(16)
        .frame(width: 560)
        .onChange(of: squad) { _, selected in
            if selected && !problems.contains(problem) { problem = problems.first ?? "" }
        }
        .onChange(of: collabMode) { _, next in
            if next == "explore" && (roleLabel.isEmpty || roleLabel == "impl") {
                roleLabel = "architect"
            }
        }
        .onAppear {
            driver = eligibleDrivers.contains(where: { $0.kind == initialDriver }) ? initialDriver : (eligibleDrivers.first?.kind ?? "")
            if !initialProblem.isEmpty { problem = initialProblem }
        }
    }

    @ViewBuilder
    private var singleForm: some View {
        HStack(spacing: 12) {
            VStack(alignment: .leading, spacing: 4) {
                Text(lang.tr("协作哲学", "Philosophy")).font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                Picker("", selection: $collabMode) {
                    Text(lang.tr("正交探索", "Orthogonal")).tag("orthogonal")
                    Text(lang.tr("探索", "Explore")).tag("explore")
                    Text(lang.tr("环节特化", "Pipeline")).tag("pipeline")
                    Text(lang.tr("单兵", "Solo")).tag("solo")
                }
                .pickerStyle(.segmented)
                .frame(width: 270)
            }
            VStack(alignment: .leading, spacing: 4) {
                Text(lang.tr("角色 / 轴标签", "Role / Axis")).font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                HStack(spacing: 6) {
                    TextField("impl / architect", text: $roleLabel).textFieldStyle(.roundedBorder).frame(width: 94)
                    TextField("architect / L1I-pack", text: $axis).textFieldStyle(.roundedBorder).frame(width: 132)
                }
            }
        }

        HStack(spacing: 6) {
            Text(lang.tr("快捷角色", "Role Presets")).font(.system(size: 10.5, weight: .semibold)).foregroundStyle(.secondary)
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 6) {
                    ForEach(["impl", "architect", "recon", "knowledge", "integrator", "bench_reviewer", "bench_calibrator"],
                            id: \.self) { preset in
                        let active = roleLabel.lowercased() == preset
                        let chipColor: Color = preset == "architect" ? .purple
                            : (preset.hasPrefix("bench_") ? .teal : .accentColor)
                        Button(preset) {
                            roleLabel = preset
                            if preset == "architect" { collabMode = "explore" }
                            worktreeMode = preset.hasPrefix("bench_") || preset == "recon" || preset == "knowledge"
                                ? "readonly" : "isolated"
                        }
                        .buttonStyle(.plain)
                        .font(.system(size: 10, weight: active ? .bold : .medium, design: .monospaced))
                        .foregroundStyle(active ? .white : chipColor)
                        .padding(.horizontal, 7)
                        .padding(.vertical, 2)
                        .background(Capsule().fill(active ? chipColor : chipColor.opacity(0.12)))
                    }
                }
            }
        }

        HStack(spacing: 10) {
            Text("Worktree").font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
            Picker("", selection: $worktreeMode) {
                Text("isolated").tag("isolated")
                Text("readonly").tag("readonly")
            }
            .pickerStyle(.segmented)
            .frame(width: 160)
            .disabled(roleLabel == "bench_reviewer")
            Spacer()
        }

        VStack(alignment: .leading, spacing: 4) {
            Text(lang.tr("任务指令", "Task Prompt")).font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
            TextEditor(text: $taskPrompt)
                .font(.system(size: 12))
                .frame(height: 100)
                .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(Color.primary.opacity(0.14)))
        }
    }
}
