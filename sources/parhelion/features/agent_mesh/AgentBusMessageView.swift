import SwiftUI

struct AgentBusMessageView: View {
    let msg: AgentBusMessage
    let lang: AppLanguage
    let showAgentTag: Bool
    let onSelect: (AgentMeshSelection) -> Void

    var body: some View {
        let isOut = msg.direction == "orch_to_worker"
        let isSys = msg.direction == "system"
        let isSquad = msg.direction == "squad_note" || msg.direction == "squad_to_worker"
        let tint: Color = {
            switch msg.kind {
            case "breakthrough": return Color(red: 0.92, green: 0.68, blue: 0.05)
            case "stagnation", "question": return .orange
            case "escape_zero", "error": return .red
            case "directive": return .cyan
            case "result": return .green
            default: return isOut ? .cyan : (isSys ? .secondary : .teal)
            }
        }()

        return VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 5) {
                Text(isSquad ? lang.tr("题组", "SQUAD") : msg.kind == "directive" ? "ADMIN 📣" : (isSys ? "SYS" : (isOut ? "ORCH →" : "← WORKER")))
                    .font(.system(size: 9.5, weight: .bold, design: .monospaced))
                    .foregroundStyle(tint)
                if showAgentTag && !msg.agentId.isEmpty && msg.agentId != "admin" {
                    Button(msg.agentId) { onSelect(.worker(msg.agentId)) }
                        .buttonStyle(.plain)
                        .font(.system(size: 9.5, weight: .semibold, design: .monospaced))
                        .foregroundStyle(.secondary)
                }
                Text(msg.kind.uppercased())
                    .font(.system(size: 8.5, weight: .heavy, design: .monospaced))
                    .foregroundStyle(tint)
                    .padding(.horizontal, 4.5)
                    .padding(.vertical, 1)
                    .background(Capsule().fill(tint.opacity(0.15)))
                if msg.isUnverified {
                    Text(lang.tr("待验证", "UNVERIFIED"))
                        .font(.system(size: 8.5, weight: .heavy, design: .monospaced))
                        .foregroundStyle(.orange)
                        .padding(.horizontal, 4.5)
                        .padding(.vertical, 1)
                        .background(Capsule().fill(Color.orange.opacity(0.15)))
                }
                if !msg.commitSha.isEmpty {
                    Text(msg.commitSha).font(.system(size: 9, design: .monospaced)).foregroundStyle(.secondary)
                }
                Spacer()
                Text("#\(msg.seq)").font(.system(size: 9, design: .monospaced)).foregroundStyle(.tertiary)
            }

            Text(msg.body)
                .font(.system(size: 11.5))
                .textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(9)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 8, style: .continuous).fill(tint.opacity(msg.priority == "strategic" ? 0.13 : 0.07)))
        .overlay(RoundedRectangle(cornerRadius: 8, style: .continuous).strokeBorder(tint.opacity(msg.priority == "strategic" ? 0.45 : 0.20), lineWidth: msg.priority == "strategic" ? 1.1 : 0.8))
    }
}
