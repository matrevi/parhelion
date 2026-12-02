import SwiftUI

struct AgentNodeJumpButton: View {
    let accent: Color
    let tooltip: String
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            Image(systemName: "arrow.up.forward.app.fill")
                .font(.system(size: 10.5, weight: .semibold))
                .foregroundStyle(accent)
                .frame(width: 20, height: 20)
                .background(RoundedRectangle(cornerRadius: 5, style: .continuous).fill(accent.opacity(0.12)))
                .overlay(RoundedRectangle(cornerRadius: 5, style: .continuous).strokeBorder(accent.opacity(0.28), lineWidth: 0.7))
        }
        .buttonStyle(.plain)
        .help(tooltip)
    }
}

struct AgentOrchestratorCrownCard: View {
    let orchestrator: AgentOrchestratorHot
    let lang: AppLanguage
    let isSelected: Bool
    let onTap: () -> Void
    let onJump: () -> Void

    var body: some View {
        let style = AgentDriverStyle.forDriver(orchestrator.driver)
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                HarnessLogoView(driver: orchestrator.driver, appPath: orchestrator.guiAppPath, size: 30)
                    .shadow(color: style.accent.opacity(0.28), radius: 5)
                VStack(alignment: .leading, spacing: 1.5) {
                    HStack(spacing: 5) {
                        Text(orchestrator.displayName)
                            .font(.system(size: 12.5, weight: .bold))
                            .lineLimit(1)
                        Text("ORCH")
                            .font(.system(size: 8.5, weight: .heavy, design: .monospaced))
                            .foregroundStyle(style.accent)
                            .padding(.horizontal, 5)
                            .padding(.vertical, 1)
                            .background(Capsule().fill(style.accent.opacity(0.14)))
                    }
                    Text(orchestrator.workspaceName)
                        .font(.system(size: 10, design: .monospaced))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                Spacer(minLength: 2)
                Circle()
                    .fill(orchestrator.status == "active" ? Color.green : style.accent.opacity(0.7))
                    .frame(width: 7.5, height: 7.5)
                AgentNodeJumpButton(
                    accent: style.accent,
                    tooltip: lang.tr(
                        "跳转至 \(orchestrator.displayName) 主控对话上下文",
                        "Open \(orchestrator.displayName) orchestrator context"
                    ),
                    action: onJump
                )
            }

            HStack(spacing: 8) {
                Text("\(orchestrator.squadCount) squads")
                    .font(.system(size: 9.5, weight: .semibold, design: .monospaced))
                    .foregroundStyle(.secondary)
                Text("·").foregroundStyle(.tertiary)
                Text("\(orchestrator.activeWorkers) mcp")
                    .font(.system(size: 9.5, weight: .bold, design: .monospaced))
                    .foregroundStyle(style.accent)
                Spacer()
                if let cache = orchestrator.cache {
                    AgentCacheHitBadge(cache: cache, lang: lang)
                }
                Text("\(orchestrator.nativeSubagents) native")
                    .font(.system(size: 9.5, design: .monospaced))
                    .foregroundStyle(.secondary)
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 13, style: .continuous)
                .fill(.regularMaterial)
                .shadow(color: style.accent.opacity(isSelected ? 0.28 : 0.10), radius: isSelected ? 12 : 5)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 13, style: .continuous)
                .strokeBorder(style.gradient, lineWidth: isSelected ? 1.8 : 1.0)
        )
        .contentShape(Rectangle())
        .onTapGesture(perform: onTap)
    }
}

struct AgentNativeSubagentCard: View {
    let sub: AgentNativeSubagentHot
    let appPath: String
    let lang: AppLanguage
    let onJump: () -> Void

    var body: some View {
        let style = AgentDriverStyle.forDriver(sub.driver)
        let running = sub.status == "running"
        HStack(spacing: 7) {
            HarnessLogoView(driver: sub.driver, appPath: appPath, size: 16)
            VStack(alignment: .leading, spacing: 1.5) {
                HStack(spacing: 4) {
                    Text(sub.roleLabel)
                        .font(.system(size: 10.5, weight: .semibold))
                        .lineLimit(1)
                    Spacer()
                    Text("s\(sub.steps)")
                        .font(.system(size: 9, design: .monospaced))
                        .foregroundStyle(.secondary)
                    Circle()
                        .strokeBorder(running ? Color.green : style.accent, lineWidth: 1.5)
                        .frame(width: 6.5, height: 6.5)
                }
                Text(sub.lastTool.isEmpty ? sub.problem : "\(sub.problem) · \(sub.lastTool)")
                    .font(.system(size: 9, design: .monospaced))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
            }
            AgentNodeJumpButton(
                accent: style.accent,
                tooltip: lang.tr(
                    "跳转至 \(style.displayName) 子代理对话：\(sub.title.isEmpty ? sub.roleLabel : sub.title)",
                    "Open \(style.displayName) subagent conversation"
                ),
                action: onJump
            )
        }
        .padding(.horizontal, 9)
        .padding(.vertical, 6)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 9, style: .continuous).fill(.regularMaterial))
        .overlay(
            RoundedRectangle(cornerRadius: 9, style: .continuous)
                .strokeBorder(style.accent.opacity(running ? 0.55 : 0.22), style: StrokeStyle(lineWidth: 1, dash: [4, 3]))
        )
    }
}

struct AgentExternalWorkerCard: View {
    let worker: AgentWorkerHot
    let lang: AppLanguage
    let isSelected: Bool
    var showProblemTitle: Bool = false
    let onTap: () -> Void
    let onJump: () -> Void
    let onHoverChange: (Bool) -> Void

    var body: some View {
        let style = AgentDriverStyle.forDriver(worker.driver)
        let roleLower = worker.roleLabel.lowercased()
        let isArchitect = roleLower == "architect"
            || worker.axis.lowercased().hasPrefix("architect")
            || worker.collabMode.lowercased() == "explore"
        let archColor = Color(red: 0.56, green: 0.30, blue: 0.90)
        let isReviewer = ["bench_reviewer", "bench-reviewer", "bench_calibrator", "bench-author",
                          "bench_author", "harness", "calibration"].contains(roleLower)
        let reviewerColor = Color(red: 0.06, green: 0.58, blue: 0.48)
        let badgeAccent = isReviewer ? reviewerColor : (isArchitect ? archColor : style.accent)
        let stateColor: Color = {
            switch worker.status {
            case "working", "spawning": return .green
            case "sleeping": return .indigo
            case "queued", "waiting_input": return .orange
            case "error": return .red
            case "idle": return badgeAccent
            default: return .secondary
            }
        }()
        let primaryTitle: String = {
            if showProblemTitle { return worker.problem }
            if !worker.axis.isEmpty { return worker.axis }
            if isReviewer { return "bench-review" }
            return worker.roleLabel
        }()
        let showStuckBadge = worker.isActive && !isReviewer && !worker.isSleeping

        HStack(spacing: 9) {
            RoundedRectangle(cornerRadius: 2, style: .continuous)
                .fill(badgeAccent.opacity(worker.isActive ? 0.9 : 0.32))
                .frame(width: 3)
                .padding(.vertical, 2)

            HarnessLogoView(driver: worker.driver, appPath: worker.guiAppPath, size: 22)

            VStack(alignment: .leading, spacing: 5) {
                // Row 1: Role pill + primary seat title + compact right controls
                HStack(spacing: 6) {
                    if isReviewer {
                        Label("REVIEWER", systemImage: "shield.lefthalf.filled")
                            .font(.system(size: 8.5, weight: .heavy, design: .monospaced))
                            .foregroundStyle(reviewerColor)
                            .padding(.horizontal, 5.5)
                            .padding(.vertical, 2)
                            .background(reviewerColor.opacity(0.13), in: Capsule())
                            .lineLimit(1)
                            .fixedSize()
                            .help(lang.tr("赛题评审与套件校准", "Problem review and suite calibration"))
                    } else if isArchitect {
                        Text("ARCH")
                            .font(.system(size: 8.5, weight: .heavy, design: .monospaced))
                            .foregroundStyle(.white)
                            .padding(.horizontal, 5.5)
                            .padding(.vertical, 2)
                            .background(archColor, in: Capsule())
                            .lineLimit(1)
                            .fixedSize()
                            .help(lang.tr("第一性原理架构师 / 探索席位", "First-principles Architect / Explore seat"))
                    } else if showProblemTitle {
                        Text(worker.roleLabel.uppercased())
                            .font(.system(size: 8, weight: .bold, design: .monospaced))
                            .foregroundStyle(badgeAccent)
                            .padding(.horizontal, 5)
                            .padding(.vertical, 1.5)
                            .background(badgeAccent.opacity(0.12), in: Capsule())
                            .lineLimit(1)
                            .fixedSize()
                    }

                    Text(primaryTitle)
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(.primary)
                        .lineLimit(1)
                        .truncationMode(.tail)
                        .layoutPriority(1)

                    Spacer(minLength: 4)

                    HStack(spacing: 5) {
                        if worker.isActive && worker.unreadCount > 0 {
                            Text("\(worker.unreadCount)")
                                .font(.system(size: 8.5, weight: .bold, design: .monospaced))
                                .foregroundStyle(.white)
                                .padding(.horizontal, 5)
                                .padding(.vertical, 1.5)
                                .background(style.accent, in: Capsule())
                                .lineLimit(1)
                                .fixedSize()
                        }
                        Circle()
                            .fill(stateColor)
                            .frame(width: 7, height: 7)
                            .shadow(color: (worker.status == "working" ? stateColor.opacity(0.55) : .clear), radius: 3)
                        AgentNodeJumpButton(
                            accent: style.accent,
                            tooltip: lang.tr(
                                "跳转至 \(style.displayName) 对话上下文 (\(primaryTitle))",
                                "Open \(style.displayName) conversation (\(primaryTitle))"
                            ),
                            action: onJump
                        )
                    }
                    .fixedSize()
                }

                // Row 2: Live state / inline status pill + alerts + telemetry
                HStack(spacing: 6) {
                    if worker.isSleeping || worker.isQueued {
                        AlwaysOnWorkerStatusPill(worker: worker, lang: lang, compact: true)
                        if !worker.lastCommitSha.isEmpty {
                            Text(String(worker.lastCommitSha.prefix(7)))
                                .font(.system(size: 9.5, design: .monospaced))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                                .fixedSize()
                        }
                    } else {
                        let metaText = showProblemTitle
                            ? (worker.axis.isEmpty ? worker.worktreeMode : worker.axis)
                            : (worker.lastCommitSha.isEmpty ? worker.worktreeMode : String(worker.lastCommitSha.prefix(7)))
                        Text(metaText)
                            .font(.system(size: 9.5, design: .monospaced))
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                    }

                    if worker.isActive && !worker.boundaryFlags.isEmpty {
                        Text("K")
                            .font(.system(size: 8, weight: .heavy, design: .monospaced))
                            .foregroundStyle(.white)
                            .padding(.horizontal, 4.5)
                            .padding(.vertical, 1.5)
                            .background(Color.red, in: Capsule())
                            .lineLimit(1)
                            .fixedSize()
                            .help(worker.boundaryFlags.joined(separator: " · "))
                    }

                    if worker.isActive && worker.isStagnated {
                        Text("\(worker.noGainStreak)/6")
                            .font(.system(size: 8, weight: .heavy, design: .monospaced))
                            .foregroundStyle(.white)
                            .padding(.horizontal, 5)
                            .padding(.vertical, 1.5)
                            .background(Color.orange, in: Capsule())
                            .lineLimit(1)
                            .fixedSize()
                    }

                    if showStuckBadge, let stuck = worker.stuck {
                        Text(stuck.badge)
                            .font(.system(size: 8, weight: .bold, design: .monospaced))
                            .foregroundStyle(Color.purple)
                            .padding(.horizontal, 5)
                            .padding(.vertical, 1.5)
                            .background(Color.purple.opacity(0.13), in: Capsule())
                            .lineLimit(1)
                            .fixedSize()
                            .help(stuck.signal + (worker.guide.map { " · \($0.cardId) \($0.status)" } ?? ""))
                    }

                    Spacer(minLength: 4)

                    if worker.isActive, let cache = worker.cache {
                        AgentCacheHitBadge(cache: cache, lang: lang)
                            .fixedSize()
                    }

                    let trailingLabel: String = {
                        if worker.isActive && !worker.isSleeping && !worker.isQueued && !worker.lastTool.isEmpty {
                            return cleanToolLabel(worker.lastTool)
                        }
                        return "t\(worker.turnCount) · \(AgentExternalWorkerCard.formatDuration(worker.elapsedSec))"
                    }()
                    Text(trailingLabel)
                        .font(.system(size: 9.5, weight: worker.lastTool.isEmpty || worker.isSleeping || worker.isQueued ? .regular : .medium, design: .monospaced))
                        .foregroundStyle(worker.isActive && !worker.isSleeping && !worker.isQueued && !worker.lastTool.isEmpty ? style.accent : Color.secondary.opacity(0.8))
                        .lineLimit(1)
                        .truncationMode(.tail)
                }
            }
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 9)
        .frame(minWidth: 230, maxWidth: .infinity, minHeight: 58, alignment: .leading)
        .background(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .fill(Color(nsColor: .controlBackgroundColor).opacity(0.92))
                .shadow(color: isSelected ? badgeAccent.opacity(0.22) : Color.black.opacity(0.03), radius: isSelected ? 7 : 2, y: 1)
        )
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(
                    worker.isStagnated ? Color.orange.opacity(0.75) : (isSelected ? badgeAccent : (worker.isSleeping ? Color.indigo.opacity(0.22) : (isArchitect ? archColor.opacity(0.28) : Color.primary.opacity(0.09)))),
                    lineWidth: isSelected || worker.isStagnated ? 1.5 : 0.9
                )
        )
        .opacity(worker.isActive ? 1.0 : 0.62)
        .contentShape(Rectangle())
        .onTapGesture(perform: onTap)
        .onHover(perform: onHoverChange)
    }

    static func formatDuration(_ sec: Int) -> String {
        if sec < 60 { return "\(max(0, sec))s" }
        if sec < 3600 { return "\(sec / 60)m" }
        let hours = Double(sec) / 3600.0
        return hours >= 10 ? String(format: "%.0fh", hours) : String(format: "%.1fh", hours)
    }

    private func cleanToolLabel(_ raw: String) -> String {
        raw.replacingOccurrences(
            of: #"^(?:(?:Run\s+)?(?:mcp__parhelion__|mcp_parhelion_|parhelion__)(?:parhelion_)?|parhelion_|(?:Run\s+)?mcp_+([A-Za-z0-9-]+)_+(?=\1_))"#,
            with: "",
            options: [.regularExpression, .caseInsensitive]
        )
    }
}

struct AgentStoppedWorkerChip: View {
    let worker: AgentWorkerHot
    let isSelected: Bool
    var showProblemTitle: Bool = false
    let onTap: () -> Void
    let onJump: () -> Void

    var body: some View {
        let style = AgentDriverStyle.forDriver(worker.driver)
        let title = showProblemTitle
            ? worker.problem
            : (worker.axis.isEmpty ? worker.roleLabel : worker.axis)
        HStack(spacing: 5) {
            HarnessLogoView(driver: worker.driver, appPath: worker.guiAppPath, size: 13)
            Text(title)
                .font(.system(size: 10, weight: .medium))
                .foregroundStyle(.secondary)
                .lineLimit(1)
            Text("t\(worker.turnCount) · \(AgentExternalWorkerCard.formatDuration(worker.elapsedSec))")
                .font(.system(size: 9, design: .monospaced))
                .foregroundStyle(.tertiary)
                .lineLimit(1)
                .fixedSize()
            Button(action: onJump) {
                Image(systemName: "arrow.up.forward")
                    .font(.system(size: 8.5, weight: .semibold))
                    .foregroundStyle(style.accent.opacity(0.75))
            }
            .buttonStyle(.plain)
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 4)
        .background(
            Capsule().fill(Color(nsColor: .controlBackgroundColor).opacity(isSelected ? 0.95 : 0.55))
        )
        .overlay(
            Capsule().strokeBorder(isSelected ? style.accent.opacity(0.7) : Color.primary.opacity(0.08), lineWidth: isSelected ? 1.2 : 0.7)
        )
        .opacity(isSelected ? 0.95 : 0.72)
        .contentShape(Capsule())
        .onTapGesture(perform: onTap)
    }
}

struct AlwaysOnWorkerStatusPill: View {
    let worker: AgentWorkerHot
    let lang: AppLanguage
    var compact: Bool = false

    var body: some View {
        let accent: Color = worker.isSleeping ? .indigo : .orange
        let label = worker.isSleeping
            ? (compact ? "SLEEPING · 0 tok" : "SLEEPING · 0 tok")
            : (compact ? lang.tr("QUEUED · 排队", "QUEUED") : lang.tr("QUEUED · 排队", "QUEUED · Pool"))
        Label(label, systemImage: worker.isSleeping ? "moon.zzz.fill" : "hourglass")
            .font(.system(size: compact ? 8.5 : 9, weight: .bold, design: .monospaced))
            .foregroundStyle(accent)
            .padding(.horizontal, compact ? 5.5 : 6)
            .padding(.vertical, compact ? 2 : 3)
            .background(accent.opacity(0.14), in: Capsule())
            .lineLimit(1)
            .fixedSize()
    }
}

/// Compact prompt-cache hit rate; the 4.2 target is at least 80% for workers and the orchestrator.
struct AgentCacheHitBadge: View {
    let cache: AgentCacheUsage
    let lang: AppLanguage

    var body: some View {
        Text(lang.tr("缓存 \(cache.hitLabel)", "cache \(cache.hitLabel)"))
            .font(.system(size: 9, weight: .semibold, design: .monospaced))
            .foregroundStyle(cache.hitPct >= 80 ? Color.green : Color.orange)
            .lineLimit(1)
            .help(lang.tr(
                "提示缓存命中 \(cache.hitLabel)：命中 \(AgentCacheUsage.compactTokens(cache.cacheReadTokens))，未命中 \(AgentCacheUsage.compactTokens(cache.inputMissTokens))，最近未命中原因 \(cache.lastMissReason.isEmpty ? "-" : cache.lastMissReason)",
                "Prompt cache hit \(cache.hitLabel): read \(AgentCacheUsage.compactTokens(cache.cacheReadTokens)), missed \(AgentCacheUsage.compactTokens(cache.inputMissTokens)), last miss \(cache.lastMissReason.isEmpty ? "-" : cache.lastMissReason)"
            ))
    }
}

struct AgentGhostDriverCard: View {
    let driver: AgentReadyDriverHot
    let onTap: () -> Void

    var body: some View {
        let style = AgentDriverStyle.forDriver(driver.kind)
        Button(action: onTap) {
            HStack(spacing: 10) {
                HarnessLogoView(driver: driver.kind, appPath: driver.guiAppPath, size: 28)
                VStack(alignment: .leading, spacing: 2) {
                    Text(driver.displayName)
                        .font(.system(size: 12, weight: .semibold))
                        .lineLimit(1)
                    Text(driver.protocolName)
                        .font(.system(size: 9.5, design: .monospaced))
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Image(systemName: "plus.circle.fill")
                    .font(.system(size: 15))
                    .foregroundStyle(style.accent.opacity(0.85))
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 10)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 11, style: .continuous).fill(style.accent.opacity(0.055)))
            .overlay(
                RoundedRectangle(cornerRadius: 11, style: .continuous)
                    .strokeBorder(style.accent.opacity(0.35), style: StrokeStyle(lineWidth: 1.1, dash: [5, 4]))
            )
        }
        .buttonStyle(.plain)
    }
}
