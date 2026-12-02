import SwiftUI

struct JudgeAccountRowView: View {
    let slot: JudgeAccountSlot
    let lang: AppLanguage
    let captainSelected: Bool?
    let actionsBusy: Bool
    let onQuickRefresh: (JudgeAccountSlot) -> Void
    let onSelectForRelogin: (JudgeAccountSlot) -> Void
    let onForgetPassword: (JudgeAccountSlot) -> Void
    let onSetCaptain: () -> Void
    let onSetEnabled: (Bool) -> Void
    let onRemove: () -> Void

    private var hasSavedPassword: Bool { slot.hasSavedPassword == true }

    var body: some View {
        HStack(spacing: 8) {
            Circle()
                .fill(slot.loggedIn && slot.enabled ? Color.green : Color.secondary.opacity(0.5))
                .frame(width: 6, height: 6)
                .accessibilityHidden(true)

            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 4) {
                    Text(slot.label).font(.system(size: 11, weight: .semibold))
                    if let hint = slot.accountHint, !hint.isEmpty {
                        Text(hint).font(.system(size: 10)).foregroundStyle(.secondary)
                    }
                    if hasSavedPassword {
                        Image(systemName: "key.fill")
                            .font(.system(size: 9))
                            .foregroundStyle(Color.accentColor)
                            .help(lang.tr("密码已存入钥匙串", "Password saved in Keychain"))
                            .accessibilityLabel(lang.tr("密码已存入钥匙串", "Password saved in Keychain"))
                    }
                }
                Text(status)
                    .font(.system(size: 10, design: .monospaced))
                    .foregroundStyle(.secondary)
                if let error = slot.lastRefreshError, !error.isEmpty {
                    Text(error == "no_saved_password"
                         ? lang.tr("钥匙串密码不可用，请重新登录", "Keychain password unavailable. Sign in manually.")
                         : error)
                        .font(.caption2)
                        .foregroundStyle(.orange)
                }
            }
            Spacer(minLength: 2)
            actions
                .disabled(actionsBusy)
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 6)
        .background(RoundedRectangle(cornerRadius: 6).fill(Color.primary.opacity(0.035)))
    }

    private var status: String {
        guard slot.loggedIn else { return lang.tr("未登录或会话已过期", "Expired / signed out") }
        let uid = slot.userId?.prefix(8) ?? "—"
        let hours = String(format: "%.0fh", slot.remainingHours ?? 0)
        return lang.tr("uid \(uid) · 剩余 \(hours) · 独立 190s 冷却", "uid \(uid) · \(hours) left · 190s slot")
    }

    private var actions: some View {
        HStack(spacing: 8) {
            iconButton(
                "arrow.clockwise",
                title: hasSavedPassword ? lang.tr("刷新会话", "Refresh session") : lang.tr("重新登录", "Sign in again")
            ) {
                if hasSavedPassword { onQuickRefresh(slot) } else { onSelectForRelogin(slot) }
            }
            if hasSavedPassword {
                iconButton("key.slash", title: lang.tr("忘记密码", "Forget password")) { onForgetPassword(slot) }
            }
            if let selected = captainSelected {
                Button(action: onSetCaptain) {
                    Label(selected ? lang.tr("队长", "Captain") : lang.tr("设为队长", "Set captain"),
                          systemImage: selected ? "flag.fill" : "flag")
                }
                .controlSize(.small)
                .disabled(!slot.loggedIn || selected)
                .help(lang.tr("用此账号的报名队伍查询本场比赛排名", "Use this account’s registered team for this contest’s rankings"))
            }
            Toggle(lang.tr("启用该账号", "Enable account"), isOn: Binding(get: { slot.enabled }, set: onSetEnabled))
                .labelsHidden()
                .toggleStyle(.switch)
                .controlSize(.mini)
            if !slot.isPrimary {
                iconButton("trash", title: lang.tr("移除该队员会话", "Remove teammate session"), action: onRemove)
            }
        }
    }

    private func iconButton(_ icon: String, title: String, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: icon).font(.system(size: 10.5))
        }
        .buttonStyle(.borderless)
        .foregroundStyle(.secondary)
        .help(title)
        .accessibilityLabel(title)
    }
}
