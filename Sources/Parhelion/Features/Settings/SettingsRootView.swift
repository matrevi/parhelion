import SwiftUI

struct SettingsRootView: View {
    @EnvironmentObject var store: ContestStore

    private var lang: AppLanguage { store.lang }

    var body: some View {
        TabView {
            DriverSettingsTab()
                .tabItem { Label(lang.tr("Harness 驱动", "Harness Drivers"), systemImage: "terminal.fill") }

            CANNLabSettingsTab()
                .tabItem { Label(lang.tr("CANNLab 云主机", "CANNLab"), systemImage: "server.rack") }

            AccountsSettingsTab()
                .tabItem { Label(lang.tr("平台账号认证", "Accounts"), systemImage: "person.badge.key.fill") }
        }
        .padding(14)
    }
}
