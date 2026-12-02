import SwiftUI

struct ConcurrencyPoolHudPill: View {
    let pool: ConcurrencyPoolHot
    let lang: AppLanguage

    @UIState private var showsBuckets = false

    private var isCoolingDown: Bool {
        pool.buckets.contains { $0.cooldownRemainingSec > 0 }
    }

    var body: some View {
        Button {
            showsBuckets.toggle()
        } label: {
            HStack(spacing: 5) {
                Label(
                    lang.tr("池 \(pool.totalActive)/\(pool.totalLimit)", "Active \(pool.totalActive)/\(pool.totalLimit)"),
                    systemImage: "gauge.with.dots.needle.50percent"
                )
                if pool.totalQueued > 0 {
                    Text(lang.tr("· 排队 \(pool.totalQueued)", "· Queued \(pool.totalQueued)"))
                }
                if isCoolingDown {
                    Text("AIMD")
                        .foregroundStyle(.orange)
                }
            }
            .font(.system(size: 10, weight: .semibold, design: .monospaced))
            .padding(.horizontal, 8)
            .padding(.vertical, 4)
            .background(Color.indigo.opacity(0.12), in: Capsule())
            .fixedSize()
        }
        .buttonStyle(.plain)
        .help(lang.tr("LLM 并发池与 429 退避详情", "LLM concurrency and 429 backoff"))
        .popover(isPresented: $showsBuckets, arrowEdge: .bottom) {
            VStack(alignment: .leading, spacing: 10) {
                Text(lang.tr("LLM 并发池", "LLM Concurrency Pool"))
                    .font(.headline)
                if pool.buckets.isEmpty {
                    Text(lang.tr("暂无分桶", "No buckets yet"))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                } else {
                    ScrollView {
                        VStack(alignment: .leading, spacing: 8) {
                            ForEach(pool.buckets) { bucket in
                                bucketRow(bucket)
                            }
                        }
                    }
                    .frame(maxHeight: 280)
                }
            }
            .padding(14)
            .frame(width: 310, alignment: .leading)
        }
    }

    private func bucketRow(_ bucket: ConcurrencyBucketHot) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(bucket.model.isEmpty ? bucket.driver : "\(bucket.driver):\(bucket.model)")
                .font(.system(.caption, design: .monospaced).weight(.semibold))
                .lineLimit(1)
                .truncationMode(.middle)
            Text(lang.tr(
                "运行 \(bucket.active)/\(bucket.limit) · 排队 \(bucket.queued) · 上限 \(bucket.maxLimit)",
                "Active \(bucket.active)/\(bucket.limit) · Queued \(bucket.queued) · Max \(bucket.maxLimit)"
            ))
            .font(.caption.monospacedDigit())
            .foregroundStyle(.secondary)

            if bucket.cooldownRemainingSec > 0 {
                let seconds = bucket.cooldownRemainingSec.formatted(.number.precision(.fractionLength(0...1)))
                Text(lang.tr("429 退避剩余 \(seconds) 秒", "429 backoff · \(seconds)s remaining"))
                    .font(.caption.monospacedDigit())
                    .foregroundStyle(.orange)
            }
            if bucket.rateLimitHits > 0 {
                Text(lang.tr("429 限流 \(bucket.rateLimitHits) 次", "\(bucket.rateLimitHits) rate-limit hits"))
                    .font(.caption.monospacedDigit())
                    .foregroundStyle(.secondary)
            }
        }
        .padding(8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary.opacity(0.45), in: RoundedRectangle(cornerRadius: 7))
    }
}

struct AlwaysOnTarget: Hashable {
    let workspace: String
    let host: String
}

extension ContestStore {
    var alwaysOnTarget: AlwaysOnTarget {
        AlwaysOnTarget(workspace: selectedWorkspace, host: activeSSHHost)
    }
}

private struct AlwaysOnRefresh: Equatable {
    let online: Bool
    var count: Int = 0
    let revision: Int
}

private func alwaysOnError(_ error: Error, lang: AppLanguage) -> String {
    if case DaemonClientError.badHttpStatus(404) = error {
        return lang.tr("当前 daemon 未提供此功能。", "This daemon does not provide this feature.")
    }
    if case DaemonClientError.daemonUnavailable(let detail) = error, detail.hasPrefix("not found: /v1/") {
        return lang.tr("当前 daemon 未提供此功能。", "This daemon does not provide this feature.")
    }
    return error.localizedDescription
}

private struct AlwaysOnErrorLabel: View {
    let message: String

    var body: some View {
        Label(message, systemImage: "exclamationmark.circle")
            .font(.caption)
            .foregroundStyle(.red)
            .fixedSize(horizontal: false, vertical: true)
            .textSelection(.enabled)
    }
}

struct PendingApprovalsBannerView: View {
    @EnvironmentObject private var store: ContestStore
    @EnvironmentObject private var hotStore: HotTelemetryStore

    let target: AlwaysOnTarget
    var showsEmptyState = false

    @UIState private var list: (rows: [PendingApprovalModel], count: Int)?
    @UIState private var resolvingId: String?
    @UIState private var loadError: String?
    @UIState private var resolutionError: String?
    @UIState private var revision = 0

    private var lang: AppLanguage { store.lang }
    private var countHint: Int { hotStore.agentMesh?.pendingApprovalsCount ?? 0 }
    private var refresh: AlwaysOnRefresh {
        AlwaysOnRefresh(online: hotStore.daemonOnline, count: countHint, revision: revision)
    }

    var body: some View {
        VStack(spacing: 0) {
            if showsEmptyState || !(list?.rows.isEmpty ?? true) || countHint > 0 {
                content
                    .padding(showsEmptyState ? 0 : 10)
            }
        }
        .task(id: refresh) {
            guard refresh.online, !target.workspace.isEmpty,
                  showsEmptyState || countHint > 0 || list != nil else { return }
            await loadApprovals()
        }
    }

    private var content: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                Label(lang.tr("待审批", "Pending Approvals"), systemImage: "exclamationmark.shield.fill")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(.orange)
                Text((list?.count ?? countHint).formatted())
                    .font(.caption.monospacedDigit().weight(.semibold))
                    .foregroundStyle(.secondary)
                Spacer(minLength: 0)
                Button {
                    revision += 1
                } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .buttonStyle(.borderless)
                .accessibilityLabel(lang.tr("刷新审批", "Refresh approvals"))
                .disabled(!refresh.online || resolvingId != nil)
            }

            if let loadError {
                AlwaysOnErrorLabel(message: loadError)
            }
            if let resolutionError {
                AlwaysOnErrorLabel(message: resolutionError)
            }

            if let list, !list.rows.isEmpty {
                ForEach(list.rows) { approval in
                    approvalCard(approval)
                }
            } else if !refresh.online {
                Text(lang.tr("Daemon 未连接", "Daemon offline"))
                    .font(.caption)
                    .foregroundStyle(.secondary)
            } else if list != nil {
                Text(lang.tr("暂无待审批票据", "No pending approvals"))
                    .font(.caption)
                    .foregroundStyle(.secondary)
            } else if loadError == nil && !target.workspace.isEmpty {
                ProgressView().controlSize(.small)
            }
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.orange.opacity(0.09), in: RoundedRectangle(cornerRadius: 9))
        .overlay {
            RoundedRectangle(cornerRadius: 9).strokeBorder(Color.orange.opacity(0.28))
        }
    }

    private func approvalCard(_ approval: PendingApprovalModel) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(approval.problem)
                    .font(.system(.subheadline, design: .monospaced).weight(.semibold))
                Spacer(minLength: 0)
                Text(approval.riskCode)
                    .font(.system(.caption2, design: .monospaced).weight(.bold))
                    .padding(.horizontal, 6)
                    .padding(.vertical, 3)
                    .foregroundStyle(.orange)
                    .background(Color.orange.opacity(0.15), in: Capsule())
            }
            if !approval.sha.isEmpty {
                Text(approval.sha)
                    .font(.caption2.monospaced())
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
                    .help(approval.sha)
                    .textSelection(.enabled)
            }
            Text(approval.summary)
                .font(.callout)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)

            HStack(spacing: 8) {
                if resolvingId == approval.id {
                    ProgressView().controlSize(.small)
                }
                Spacer(minLength: 0)
                Button(lang.tr("拒绝", "Reject"), role: .destructive) {
                    Task { await resolve(approval, decision: "REJECT") }
                }
                .buttonStyle(.bordered)
                .disabled(!approval.options.contains("REJECT"))
                Button(lang.tr("批准", "Approve")) {
                    Task { await resolve(approval, decision: "APPROVE") }
                }
                .buttonStyle(.borderedProminent)
                .disabled(!approval.options.contains("APPROVE"))
            }
            .controlSize(.small)
            .disabled(resolvingId != nil || !refresh.online || approval.id.isEmpty)
        }
        .padding(9)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 6))
    }

    private func loadApprovals() async {
        let requestedRefresh = refresh
        do {
            let response = try await store.daemonClient.fetchApprovals(workspace: target.workspace, host: target.host)
            guard !Task.isCancelled, requestedRefresh == refresh else { return }
            list = (response.approvals.filter { $0.status == "pending" }, response.pendingCount)
            loadError = nil
        } catch {
            guard !Task.isCancelled, requestedRefresh == refresh else { return }
            loadError = alwaysOnError(error, lang: lang)
        }
    }

    private func resolve(_ approval: PendingApprovalModel, decision: String) async {
        guard resolvingId == nil, refresh.online, target == store.alwaysOnTarget else { return }
        resolvingId = approval.id
        resolutionError = nil
        defer {
            resolvingId = nil
            revision += 1
        }
        do {
            try await store.daemonClient.resolveApproval(
                workspace: target.workspace, host: target.host,
                approvalId: approval.approvalId, decision: decision
            )
            if let current = list, current.rows.contains(where: { $0.id == approval.id }) {
                list = (current.rows.filter { $0.id != approval.id }, max(0, current.count - 1))
            }
        } catch {
            resolutionError = alwaysOnError(error, lang: lang)
        }
    }
}

struct AlwaysOnInboxFocus: Equatable {
    enum Section: Hashable { case approvals, outbox }
    let section: Section
    private let requestID = UUID()
}

struct OutboxAndApprovalsInspectorPanel: View {
    let target: AlwaysOnTarget
    let focus: AlwaysOnInboxFocus?

    var body: some View {
        ScrollViewReader { proxy in
            ScrollView {
                VStack(alignment: .leading, spacing: 12) {
                    PendingApprovalsBannerView(target: target, showsEmptyState: true)
                        .id(AlwaysOnInboxFocus.Section.approvals)
                    OutboxSectionView(target: target)
                        .id(AlwaysOnInboxFocus.Section.outbox)
                }
                .padding(12)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .onChange(of: focus, initial: true) { _, request in
                if let request { proxy.scrollTo(request.section, anchor: .top) }
            }
        }
    }
}

private struct OutboxSectionView: View {
    @EnvironmentObject private var store: ContestStore
    @EnvironmentObject private var hotStore: HotTelemetryStore

    let target: AlwaysOnTarget

    @UIState private var list: (rows: [OutboxEventModel], count: Int)?
    @UIState private var isAcknowledging = false
    @UIState private var loadError: String?
    @UIState private var ackError: String?
    @UIState private var revision = 0

    private var lang: AppLanguage { store.lang }
    private var countHint: Int { hotStore.agentMesh?.outboxUnackedCount ?? 0 }
    private var refresh: AlwaysOnRefresh {
        AlwaysOnRefresh(online: hotStore.daemonOnline, count: countHint, revision: revision)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 6) {
                Label(lang.tr("高信号通知", "Quiet Outbox"), systemImage: "tray.full")
                    .font(.subheadline.weight(.semibold))
                Text((list?.count ?? countHint).formatted())
                    .font(.caption.monospacedDigit().weight(.semibold))
                    .foregroundStyle(.secondary)
                Spacer(minLength: 0)
                if isAcknowledging {
                    ProgressView().controlSize(.small)
                }
                Button {
                    revision += 1
                } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .buttonStyle(.borderless)
                .accessibilityLabel(lang.tr("刷新通知", "Refresh Outbox"))
                .disabled(!refresh.online || isAcknowledging)

                Button(lang.tr("全部已读", "Ack All")) {
                    Task { await acknowledge() }
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .disabled(!refresh.online || isAcknowledging || (list?.count ?? 0) == 0)
            }

            if let loadError {
                AlwaysOnErrorLabel(message: loadError)
            }
            if let ackError {
                AlwaysOnErrorLabel(message: ackError)
            }

            if let list, !list.rows.isEmpty {
                ForEach(list.rows) { event in
                    eventCard(event)
                }
                if list.count > list.rows.count {
                    Text(lang.tr("显示 \(list.rows.count) / \(list.count) 条", "Showing \(list.rows.count) of \(list.count)"))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            } else if !refresh.online {
                Text(lang.tr("Daemon 未连接", "Daemon offline"))
                    .font(.caption)
                    .foregroundStyle(.secondary)
            } else if list != nil {
                Text(lang.tr("暂无未读通知", "No unread events"))
                    .font(.caption)
                    .foregroundStyle(.secondary)
            } else if loadError == nil && !target.workspace.isEmpty {
                ProgressView().controlSize(.small)
            }
        }
        .task(id: refresh) {
            guard refresh.online, !target.workspace.isEmpty else { return }
            await loadEvents()
        }
    }

    private func eventCard(_ event: OutboxEventModel) -> some View {
        let (category, accent) = eventStyle(event.category)
        return VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 6) {
                Text(category)
                    .font(.caption2.weight(.bold))
                    .foregroundStyle(accent)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(accent.opacity(0.13), in: Capsule())
                    .lineLimit(1)
                    .fixedSize()
                Text(event.problem)
                    .font(.caption2.monospaced())
                    .lineLimit(1)
                    .foregroundStyle(.secondary)
                Spacer(minLength: 4)
                if let date = Formatters.parseISO(event.createdAt) {
                    Text(date, style: .relative)
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.tertiary)
                        .lineLimit(1)
                        .fixedSize()
                } else if !event.createdAt.isEmpty {
                    Text(Formatters.shortTimestamp(event.createdAt))
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.tertiary)
                        .lineLimit(1)
                        .fixedSize()
                }
                Button {
                    Task { await acknowledge(event.seq) }
                } label: {
                    Image(systemName: "checkmark.circle")
                }
                .buttonStyle(.borderless)
                .help(lang.tr("标记已读", "Acknowledge"))
                .accessibilityLabel(lang.tr("标记已读", "Acknowledge"))
                .disabled(!refresh.online || isAcknowledging || event.seq <= 0)
            }
            Text(event.title)
                .font(.callout.weight(.semibold))
                .fixedSize(horizontal: false, vertical: true)
            if !event.body.isEmpty {
                Text(event.body)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
            }
        }
        .padding(9)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(accent.opacity(0.055), in: RoundedRectangle(cornerRadius: 8))
        .overlay(alignment: .leading) {
            Capsule().fill(accent).frame(width: 2.5).padding(.vertical, 7)
        }
    }

    private func eventStyle(_ category: String) -> (String, Color) {
        switch category {
        case "GO_SUBMITTED": return (lang.tr("已提交", "Submitted"), .green)
        case "OFFICIAL_RECEIPT": return (lang.tr("官方回执", "Receipt"), .blue)
        case "ESCAPE_DETECTED": return (lang.tr("逃逸告警", "Escape"), .red)
        case "DEFERRED_APPROVAL": return (lang.tr("延迟审批", "Deferred"), .orange)
        case "PROVIDER_DEGRADED": return (lang.tr("供应商故障", "Provider Fault"), .purple)
        case "STAGNATION_HANDOFF": return (lang.tr("停滞交接", "Handoff"), .teal)
        default: return (category, .secondary)
        }
    }

    private func loadEvents() async {
        let requestedRefresh = refresh
        do {
            let response = try await store.daemonClient.fetchOutbox(workspace: target.workspace, host: target.host)
            guard !Task.isCancelled, requestedRefresh == refresh else { return }
            list = (response.events.filter { !$0.isAcked }.sorted { $0.seq > $1.seq }, response.unackedCount)
            loadError = nil
        } catch {
            guard !Task.isCancelled, requestedRefresh == refresh else { return }
            loadError = alwaysOnError(error, lang: lang)
        }
    }

    private func acknowledge(_ seq: Int? = nil) async {
        guard !isAcknowledging, refresh.online, target == store.alwaysOnTarget else { return }
        isAcknowledging = true
        ackError = nil
        defer {
            isAcknowledging = false
            revision += 1
        }
        do {
            try await store.daemonClient.ackOutbox(
                workspace: target.workspace, host: target.host,
                seqs: seq.map { [$0] } ?? [], ackAll: seq == nil
            )
            if let seq, let current = list, current.rows.contains(where: { $0.seq == seq }) {
                list = (current.rows.filter { $0.seq != seq }, max(0, current.count - 1))
            } else if seq == nil {
                list = ([], 0)
            }
        } catch {
            ackError = alwaysOnError(error, lang: lang)
        }
    }
}

struct WarRoomInspectorPanel: View {
    @EnvironmentObject private var store: ContestStore

    let target: AlwaysOnTarget
    let selectedProblem: String?
    let problems: [String]

    @UIState private var chosenProblem: String?

    var body: some View {
        let chosen = chosenProblem.flatMap { problems.contains($0) ? $0 : nil }
        let problem = selectedProblem ?? chosen
        ScrollView {
            VStack(alignment: .leading, spacing: 10) {
                if selectedProblem == nil && !problems.isEmpty {
                    Picker(store.lang.tr("赛题", "Problem"), selection: $chosenProblem) {
                        Text(store.lang.tr("全局红线", "Global Redlines")).tag(nil as String?)
                        ForEach(problems, id: \.self) { title in
                            Text(title).tag(Optional(title))
                        }
                    }
                }
                // The daemon serves global redlines alongside a problem's war room.
                if let referenceProblem = problem ?? problems.first {
                    WarRoomDetailsView(target: target, problem: referenceProblem, showsProblem: problem != nil)
                        .id(referenceProblem)
                } else {
                    Text(store.lang.tr("当前工作区暂无赛题", "No problems in this workspace"))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            .padding(12)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

private struct WarRoomDetailsView: View {
    @EnvironmentObject private var store: ContestStore
    @EnvironmentObject private var hotStore: HotTelemetryStore

    let target: AlwaysOnTarget
    let problem: String
    let showsProblem: Bool

    @UIState private var room: WarRoomResponse?
    @UIState private var showsRedlines = true
    @UIState private var isDreaming = false
    @UIState private var loadError: String?
    @UIState private var dreamError: String?
    @UIState private var dreamSummary: String?
    @UIState private var revision = 0

    private var lang: AppLanguage { store.lang }
    private var refresh: AlwaysOnRefresh {
        AlwaysOnRefresh(online: hotStore.daemonOnline, revision: revision)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            if showsProblem {
                dreamControls
            }
            if let loadError {
                AlwaysOnErrorLabel(message: loadError)
            }
            if let room {
                DisclosureGroup(isExpanded: $showsRedlines) {
                    documentText(room.redlines)
                } label: {
                    documentHeader("REDLINES.md", lines: room.redlinesLines, limit: 25, tint: .orange)
                }
                .padding(9)
                .background(Color.orange.opacity(0.08), in: RoundedRectangle(cornerRadius: 7))

                if showsProblem {
                    VStack(alignment: .leading, spacing: 7) {
                        documentHeader("WAR_ROOM.md", lines: room.warRoomLines, limit: 60, tint: .indigo)
                        documentText(room.warRoom)
                    }
                    .padding(9)
                    .background(Color.indigo.opacity(0.08), in: RoundedRectangle(cornerRadius: 7))
                }
            } else if !refresh.online {
                Text(lang.tr("Daemon 未连接", "Daemon offline"))
                    .font(.caption)
                    .foregroundStyle(.secondary)
            } else if loadError == nil && !target.workspace.isEmpty {
                ProgressView().controlSize(.small)
            }
        }
        .task(id: refresh) {
            guard refresh.online, !target.workspace.isEmpty else { return }
            let requestedRefresh = refresh
            while !Task.isCancelled && requestedRefresh == refresh {
                await loadRoom(requestedRefresh)
                do {
                    try await Task.sleep(for: .seconds(15))
                } catch {
                    return
                }
            }
        }
    }

    private var dreamControls: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(problem)
                .font(.subheadline.weight(.semibold))
                .fixedSize(horizontal: false, vertical: true)

            HStack(spacing: 6) {
                Button {
                    Task { await runDream() }
                } label: {
                    Label(lang.tr("执行 Dreamer 复盘", "Run Dreamer Review"), systemImage: "sparkles")
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.small)
                .disabled(room == nil || isDreaming || !refresh.online)

                if isDreaming {
                    ProgressView().controlSize(.small)
                }
                Spacer(minLength: 0)
                Button {
                    revision += 1
                } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .buttonStyle(.borderless)
                .accessibilityLabel(lang.tr("刷新作战室", "Refresh War Room"))
                .disabled(!refresh.online || isDreaming)
            }
            if let room {
                let timestamp = room.lastDreamAt ?? ""
                Text(timestamp.isEmpty
                     ? lang.tr("尚无 Dreamer 复盘记录", "No Dreamer review yet")
                     : lang.tr("上次复盘 · \(timestamp)", "Last review · \(timestamp)"))
                    .font(.caption.monospacedDigit())
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let dreamError {
                AlwaysOnErrorLabel(message: dreamError)
            }
            if let dreamSummary {
                Label(dreamSummary, systemImage: "checkmark.circle")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private func documentHeader(_ title: String, lines: Int, limit: Int, tint: Color) -> some View {
        HStack(spacing: 6) {
            Text(title)
                .font(.system(.caption, design: .monospaced).weight(.semibold))
            Spacer(minLength: 0)
            Text(lang.tr("\(lines)/\(limit) 行", "\(lines)/\(limit) lines"))
                .font(.caption2.monospacedDigit().weight(.semibold))
                .padding(.horizontal, 6)
                .padding(.vertical, 3)
                .foregroundStyle(tint)
                .background(tint.opacity(0.12), in: Capsule())
        }
    }

    private func documentText(_ text: String) -> some View {
        Text(text.isEmpty ? lang.tr("暂无内容", "No content yet") : text)
            .font(.system(.caption, design: .monospaced))
            .textSelection(.enabled)
            .fixedSize(horizontal: false, vertical: true)
            .padding(.top, 4)
            .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func loadRoom(_ requestedRefresh: AlwaysOnRefresh) async {
        do {
            let response = try await store.daemonClient.fetchWarRoom(
                workspace: target.workspace, host: target.host, problem: problem
            )
            guard !Task.isCancelled, requestedRefresh == refresh else { return }
            room = response
            loadError = nil
        } catch {
            guard !Task.isCancelled, requestedRefresh == refresh else { return }
            loadError = alwaysOnError(error, lang: lang)
        }
    }

    private func runDream() async {
        guard !isDreaming, showsProblem, refresh.online, target == store.alwaysOnTarget else { return }
        isDreaming = true
        dreamError = nil
        dreamSummary = nil
        defer { isDreaming = false }
        do {
            let result = try await store.daemonClient.triggerDream(
                workspace: target.workspace, host: target.host, problem: problem
            )
            dreamSummary = result.summary.isEmpty ? lang.tr("复盘完成", "Review complete") : result.summary
            revision += 1
        } catch {
            dreamError = alwaysOnError(error, lang: lang)
        }
    }
}
