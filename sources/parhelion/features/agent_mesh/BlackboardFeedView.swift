import SwiftUI

struct BlackboardFeedView: View {
    @EnvironmentObject private var store: ContestStore
    let scope: String
    let latestSeq: Int
    let lang: AppLanguage

    @UIState private var messages: [BoardMessage] = []
    @UIState private var loadedQuery: Query? = nil
    @UIState private var hasEarlier = false
    @UIState private var loadingEarlier = false
    @UIState private var filter: BoardTagStyle? = nil
    @UIState private var draftTag: BoardTagStyle = .insight
    @UIState private var draftMentions = ""
    @UIState private var draftBody = ""
    @UIState private var posting = false
    @UIState private var loadError: String? = nil
    @UIState private var postError: String? = nil
    @UIState private var revision = 0

    private struct Query: Hashable {
        let workspace: String
        let host: String
        let scope: String
        let tag: String?
    }

    private struct Refresh: Hashable {
        let query: Query
        let latestSeq: Int
        let revision: Int
    }

    private let pageSize = 40
    private var isCurrent: Bool { loadedQuery == query }
    private var query: Query {
        Query(workspace: store.selectedWorkspace, host: store.activeSSHHost, scope: scope, tag: filter?.rawValue)
    }
    private var bodyText: String { draftBody.trimmingCharacters(in: .whitespacesAndNewlines) }
    private var scopeTitle: String { scope == "global" ? lang.tr("全局", "Global") : scope }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            filterBar
            Divider()
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 9) {
                    if let loadError {
                        Label(loadError, systemImage: "exclamationmark.circle")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                    if isCurrent && messages.isEmpty && loadError == nil {
                        Text(lang.tr("此范围暂无黑板消息", "No blackboard cards in this scope"))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .frame(maxWidth: .infinity)
                            .padding(.vertical, 24)
                    }
                    if isCurrent {
                        ForEach(messages.reversed()) { message in
                            BlackboardMessageCard(message: message, lang: lang)
                        }
                        if hasEarlier {
                            Button(lang.tr("加载更早的消息", "Load earlier cards")) {
                                Task { await loadEarlier() }
                            }
                            .controlSize(.small)
                            .disabled(loadingEarlier)
                            .frame(maxWidth: .infinity)
                        }
                    }
                }
                .padding(12)
            }
            .defaultScrollAnchor(.top)
            Divider()
            composer
        }
        .task(id: Refresh(query: query, latestSeq: latestSeq, revision: revision)) {
            await loadLatest(query)
        }
    }

    private var filterBar: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                filterButton(nil)
                ForEach(BoardTagStyle.allCases) { filterButton($0) }
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 8)
        }
    }

    private func filterButton(_ tag: BoardTagStyle?) -> some View {
        let selected = filter == tag
        let tint = tag?.tint ?? .accentColor
        return Button {
            filter = tag
        } label: {
            Label(tag?.title(lang) ?? lang.tr("全部", "All"), systemImage: tag?.icon ?? "line.3.horizontal.decrease")
                .font(.caption.weight(selected ? .semibold : .regular))
                .foregroundStyle(selected ? tint : .secondary)
                .padding(.horizontal, 8)
                .padding(.vertical, 4)
                .background(selected ? tint.opacity(0.14) : Color.primary.opacity(0.045), in: Capsule())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    private var composer: some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack {
                Label(scopeTitle, systemImage: scope == "global" ? "globe" : "scope")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                Spacer()
                Picker(lang.tr("标签", "Tag"), selection: $draftTag) {
                    ForEach(BoardTagStyle.allCases) { tag in
                        Label(tag.title(lang), systemImage: tag.icon).tag(tag)
                    }
                }
                .labelsHidden()
                .controlSize(.small)
                .fixedSize()
            }
            TextField(lang.tr("写一条黑板消息", "Write a card"), text: $draftBody, axis: .vertical)
                .lineLimit(2...5)
                .textFieldStyle(.roundedBorder)
                .font(.callout)
            HStack {
                TextField(lang.tr("@提及（逗号分隔）", "@mentions (comma-separated)"), text: $draftMentions)
                    .textFieldStyle(.roundedBorder)
                    .font(.caption)
                Button {
                    Task { await post() }
                } label: {
                    Label(lang.tr("发布", "Post"), systemImage: "arrow.up")
                }
                .buttonStyle(.borderedProminent)
                .controlSize(.small)
                .disabled(posting || bodyText.isEmpty || query.workspace.isEmpty)
            }
            if let postError {
                Text(postError).font(.caption).foregroundStyle(.red)
            }
        }
        .padding(12)
    }

    private func fetch(_ current: Query, before: Int? = nil) async throws -> [BoardMessage] {
        let response = try await store.daemonClient.fetchBoardMessages(
            workspace: current.workspace, host: current.host, scope: current.scope, tag: current.tag,
            before: before, limit: pageSize
        )
        return response.messages
    }

    private func loadLatest(_ current: Query) async {
        guard !current.workspace.isEmpty else { return }
        loadError = nil
        do {
            let latest = try await fetch(current)
            guard !Task.isCancelled, query == current else { return }
            if loadedQuery == current, let first = latest.first, messages.contains(where: { $0.seq == first.seq }) {
                messages = messages.filter { $0.seq < first.seq } + latest
            } else {
                messages = latest
                hasEarlier = latest.count == pageSize
            }
            loadedQuery = current
        } catch {
            if !Task.isCancelled && query == current { loadError = error.localizedDescription }
        }
    }

    private func loadEarlier() async {
        let current = query
        guard loadedQuery == current, let before = messages.first?.seq, !loadingEarlier else { return }
        loadingEarlier = true
        defer { loadingEarlier = false }
        do {
            let earlier = try await fetch(current, before: before)
            guard query == current, messages.first?.seq == before else { return }
            messages = earlier + messages
            hasEarlier = earlier.count == pageSize
        } catch {
            if query == current { loadError = error.localizedDescription }
        }
    }

    private func post() async {
        let current = query
        let text = bodyText
        guard !posting, !text.isEmpty else { return }
        posting = true
        postError = nil
        defer { posting = false }
        let mentions = draftMentions.split(separator: ",").map { $0.trimmingCharacters(in: .whitespaces) }
        do {
            _ = try await store.daemonClient.postBoardMessage(
                workspace: current.workspace, host: current.host, scope: current.scope,
                tag: draftTag.rawValue, body: text, mentions: mentions
            )
            if draftBody.trimmingCharacters(in: .whitespacesAndNewlines) == text { draftBody = "" }
            draftMentions = ""
            revision += 1
        } catch {
            postError = error.localizedDescription
        }
    }
}

private struct BlackboardMessageCard: View {
    let message: BoardMessage
    let lang: AppLanguage

    var body: some View {
        let style = BoardTagStyle(rawValue: message.tag)
        let tint = style?.tint ?? .secondary
        VStack(alignment: .leading, spacing: 7) {
            HStack(spacing: 6) {
                Label(style?.title(lang) ?? message.tag, systemImage: style?.icon ?? "text.bubble")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(tint)
                Text(message.scope).font(.caption).foregroundStyle(.secondary).lineLimit(1)
                Spacer(minLength: 4)
                Text("#\(message.seq)").font(.caption.monospacedDigit()).foregroundStyle(.tertiary)
            }
            HStack(spacing: 6) {
                Text(message.authorId).font(.caption.weight(.medium)).lineLimit(1)
                if let epoch = message.epoch {
                    Text(Date(timeIntervalSince1970: epoch), style: .relative)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
                Spacer(minLength: 0)
                if let sha = message.meta?.sha, !sha.isEmpty {
                    Text(String(sha.prefix(7)))
                        .font(.caption2.monospaced())
                        .padding(.horizontal, 5)
                        .padding(.vertical, 2)
                        .background(.quaternary, in: RoundedRectangle(cornerRadius: 4))
                        .help(sha)
                }
            }
            if message.hasDriftAlert {
                Label("DRIFT_ALERT", systemImage: "exclamationmark.triangle.fill")
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(.orange)
                    .padding(6)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(Color.orange.opacity(0.12), in: RoundedRectangle(cornerRadius: 5))
            }
            Text(message.body)
                .font(.callout)
                .textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
            if let version = message.meta?.suiteVersion {
                Text(lang.tr("套件 v\(version)", "Suite v\(version)"))
                    .font(.caption.monospacedDigit())
                    .foregroundStyle(.secondary)
            }
            if let rows = message.meta?.perCase, !rows.isEmpty {
                DisclosureGroup(lang.tr("逐例计时（µs）", "Per-case timings (µs)")) {
                    timingGrid(rows)
                }
                .font(.caption)
                .foregroundStyle(.secondary)
            }
            if !message.mentions.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 4) {
                        ForEach(message.mentions, id: \.self) { mention in
                            Text(mention)
                                .font(.caption2)
                                .padding(.horizontal, 6)
                                .padding(.vertical, 3)
                                .background(Color.accentColor.opacity(0.10), in: Capsule())
                        }
                    }
                }
            }
        }
        .padding(10)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.primary.opacity(0.035), in: RoundedRectangle(cornerRadius: 9))
        .overlay {
            RoundedRectangle(cornerRadius: 9).strokeBorder(tint.opacity(0.20))
        }
    }

    private func timingGrid(_ rows: [BoardCaseComparison]) -> some View {
        Grid(alignment: .leading, horizontalSpacing: 7, verticalSpacing: 4) {
            GridRow {
                Text(lang.tr("用例", "Case"))
                Text(lang.tr("线上", "Online"))
                Text(lang.tr("本地", "Local"))
                Text("×")
                Text(lang.tr("在榜", "Board"))
                Text("tbest")
            }
            .fontWeight(.semibold)
            ForEach(rows) { row in
                GridRow {
                    Text(row.caseId).lineLimit(1).truncationMode(.middle).help(row.caseId)
                    Text(timing(row.onlineUs))
                    Text(timing(row.sameShaLocalUs))
                    Text(timing(row.driftRatio))
                        .foregroundStyle(row.driftAlert == true ? Color.orange : .secondary)
                    Text(timing(row.boardBestUs))
                    Text(timing(row.tbestUs))
                }
            }
        }
        .font(.system(size: 9, design: .monospaced))
        .padding(.top, 4)
    }

    private func timing(_ value: Double?) -> String {
        value.map { String(format: "%.2f", $0) } ?? "–"
    }
}
