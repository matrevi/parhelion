import SwiftUI

struct SpawnExternalWorkerSheet: View {
    let lang: AppLanguage
    let eligibleDrivers: [AgentReadyDriverHot]
    let problems: [String]
    let initialDriver: String
    let initialProblem: String
    let onDismiss: () -> Void
    let onSpawn: (String, String, String, String, String, String, String) -> Void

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
                Label(lang.tr("派发自治外部 Worker", "Spawn Autonomous External Worker"), systemImage: "point.3.connected.trianglepath.dotted")
                    .font(.headline)
                Spacer()
                Button(lang.tr("取消", "Cancel"), action: onDismiss)
            }
            Divider()

            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    Text("Harness").font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                    Picker("", selection: $driver) {
                        ForEach(eligibleDrivers) { d in Text(d.displayName).tag(d.kind) }
                    }
                    .labelsHidden()
                }
                VStack(alignment: .leading, spacing: 4) {
                    Text(lang.tr("协作哲学", "Philosophy")).font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                    Picker("", selection: $collabMode) {
                        Text(lang.tr("正交探索", "Orthogonal")).tag("orthogonal")
                        Text(lang.tr("探索", "Explore")).tag("explore")
                        Text(lang.tr("环节特化", "Pipeline")).tag("pipeline")
                        Text(lang.tr("单兵", "Solo")).tag("solo")
                    }
                    .pickerStyle(.segmented)
                    .frame(width: 280)
                }
            }

            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(lang.tr("目标算子 Squad", "Problem Squad")).font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                    Picker("", selection: $problem) {
                        Text(lang.tr("工作区全局", "Workspace Root")).tag("")
                        ForEach(problems, id: \.self) { p in Text(p).tag(p) }
                    }
                    .labelsHidden()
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
                ForEach(["impl", "architect", "recon", "knowledge"], id: \.self) { preset in
                    let active = roleLabel.lowercased() == preset
                    let chipColor: Color = preset == "architect" ? Color(red: 0.62, green: 0.34, blue: 0.94) : .accentColor
                    Button(preset) {
                        roleLabel = preset
                        if preset == "architect" { collabMode = "explore" }
                    }
                    .buttonStyle(.plain)
                    .font(.system(size: 10, weight: active ? .bold : .medium, design: .monospaced))
                    .foregroundStyle(active ? .white : chipColor)
                    .padding(.horizontal, 7)
                    .padding(.vertical, 2)
                    .background(Capsule().fill(active ? chipColor : chipColor.opacity(0.12)))
                }
                Spacer()
            }

            HStack(spacing: 10) {
                Text("Worktree").font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                Picker("", selection: $worktreeMode) {
                    Text("isolated").tag("isolated")
                    Text("readonly").tag("readonly")
                }
                .pickerStyle(.segmented)
                .frame(width: 160)
                Spacer()
            }

            VStack(alignment: .leading, spacing: 4) {
                Text(lang.tr("任务指令", "Task Prompt")).font(.system(size: 11, weight: .semibold)).foregroundStyle(.secondary)
                TextEditor(text: $taskPrompt)
                    .font(.system(size: 12))
                    .frame(height: 100)
                    .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(Color.primary.opacity(0.14)))
            }

            HStack {
                Spacer()
                Button(lang.tr("立即派发", "Launch Worker")) {
                    let chosen = driver.isEmpty ? (eligibleDrivers.first?.kind ?? "") : driver
                    let resolvedRole = roleLabel.isEmpty ? (collabMode == "explore" ? "architect" : "worker") : roleLabel
                    let resolvedCollab = collabMode == "explore" ? "orthogonal" : collabMode
                    onSpawn(chosen, resolvedRole, problem, resolvedCollab, axis, worktreeMode, taskPrompt)
                }
                .buttonStyle(.borderedProminent)
                .disabled(taskPrompt.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || eligibleDrivers.isEmpty)
            }
        }
        .padding(16)
        .frame(width: 530)
        .onChange(of: collabMode) { _, next in
            if next == "explore" && (roleLabel.isEmpty || roleLabel == "impl") {
                roleLabel = "architect"
            }
        }
        .onAppear {
            driver = !initialDriver.isEmpty ? initialDriver : (eligibleDrivers.first?.kind ?? "")
            if !initialProblem.isEmpty { problem = initialProblem }
        }
    }
}
