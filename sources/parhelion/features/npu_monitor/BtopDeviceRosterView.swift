import SwiftUI

struct BtopDeviceRosterView: View {
    @EnvironmentObject var store: ContestStore
    @EnvironmentObject var hotStore: HotTelemetryStore

    var body: some View {
        let hosts = hotStore.deviceHosts
        let onlineCount = hosts.filter(\.isOnline).count
        let busy = hosts.filter(\.isBusy).count
        let free = max(0, onlineCount - busy)
        let offline = hosts.count - onlineCount
        let statusLine = offline > 0
            ? store.tr("\(busy) 占用 · \(free) 空闲 · \(offline) 离线", "\(busy) busy · \(free) free · \(offline) off")
            : store.tr("\(busy) 占用 · \(free) 空闲", "\(busy) busy · \(free) free")
        return BtopBox(keyIndex: "3", title: store.tr("设备 · \(hosts.count)", "Devices · \(hosts.count)"), accent: BtopPalette.violet) {
            Text(statusLine)
                .font(.system(size: 9.5, design: .monospaced))
                .foregroundStyle(BtopPalette.textDim)
        } content: {
            ScrollView(.vertical, showsIndicators: hosts.count > 4) {
                VStack(spacing: 4) {
                    ForEach(hosts) { dev in
                        deviceRow(dev)
                    }
                    if hosts.count == 1 {
                        Text(store.tr("在「设置 › CANNLab」可加入 NPU 或 CPU 池",
                                      "Add hosts under Settings › CANNLab"))
                            .font(.system(size: 9, design: .monospaced))
                            .foregroundStyle(BtopPalette.textDim)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.top, 4)
                    }
                }
            }
        }
    }

    private func deviceRow(_ dev: DeviceHostState) -> some View {
        let tele = dev.npu
        let chip = tele?.primaryNpu
        let online = (tele?.online ?? false) && dev.streamConnected
        let lock = tele?.dieLocks.first
        let held = lock?.state == "HELD"
        let waiting = tele?.tasks.filter { $0.state == "WAITING" }.count ?? 0
        let building = dev.cpuBuildCount
        let vec = max(chip?.aivectorPct ?? 0, chip?.aicorePct ?? 0)
        let temp = chip?.tempC ?? 0
        let selected = dev.host == hotStore.selectedDevice.host
        let tint = !online ? BtopPalette.coral : (held ? BtopPalette.amber : BtopPalette.emerald)
        let holdText = lock?.elapsedSec.map { Formatters.duration($0) } ?? ""

        return Button {
            hotStore.selectHost(dev.host)
        } label: {
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 5) {
                    Circle().fill(tint).frame(width: 6, height: 6)
                        .shadow(color: tint.opacity(0.7), radius: 3)
                    Text(dev.host)
                        .font(.system(size: 10.5, weight: .heavy, design: .monospaced))
                        .foregroundStyle(BtopPalette.textPrimary)
                    if dev.isCPU || (dev.primary && hotStore.deviceHosts.count > 1) {
                        Text(dev.isCPU ? "CPU" : store.tr("主", "MAIN"))
                            .font(.system(size: 8, weight: .bold, design: .monospaced))
                            .foregroundStyle(BtopPalette.sky)
                            .padding(.horizontal, 4)
                            .background(Capsule().fill(BtopPalette.sky.opacity(0.15)))
                    }
                    Spacer(minLength: 2)
                    if online && dev.isCPU {
                        Text(tele?.cpu?.usagePct.map { String(format: "%.0f%%", $0) } ?? "—")
                            .foregroundStyle(BtopPalette.emerald)
                        Text(store.tr("编 \(building)", "B \(building)"))
                            .foregroundStyle(BtopPalette.textDim)
                    } else if online {
                        Text("\(temp)°C")
                            .foregroundStyle(temp >= 65 ? BtopPalette.amber : BtopPalette.textDim)
                        Text(String(format: "%.0fW", chip?.powerW ?? 0))
                            .foregroundStyle(BtopPalette.textDim)
                        Text("\(vec)%")
                            .foregroundStyle(BtopPalette.cyan)
                    } else {
                        Text(store.tr("离线", "OFFLINE"))
                            .foregroundStyle(BtopPalette.coral)
                    }
                }
                .font(.system(size: 9.5, weight: .semibold, design: .monospaced))

                if dev.isCPU {
                    if online, let sims = tele?.cpuSimSlotsActive {
                        Text(store.tr("仿 \(sims)/4", "Sim \(sims)/4"))
                            .font(.system(size: 9, design: .monospaced))
                            .foregroundStyle(BtopPalette.textDim)
                    }
                } else {
                    HStack(spacing: 4) {
                        Image(systemName: held ? "lock.fill" : "lock.open.fill")
                            .font(.system(size: 8, weight: .bold))
                        Text(held ? "\(lock?.problem ?? store.tr("任务", "task")) · \(holdText)" : store.tr("空闲 · 就绪", "free · ready"))
                            .lineLimit(1)
                            .truncationMode(.middle)
                        Spacer(minLength: 2)
                        Text(store.tr("等 \(waiting) · 编 \(building)", "W \(waiting) · B \(building)"))
                            .foregroundStyle(waiting > 0 ? BtopPalette.amber : BtopPalette.textDim)
                    }
                    .font(.system(size: 9, weight: .semibold, design: .monospaced))
                    .foregroundStyle(held ? BtopPalette.amber : BtopPalette.textDim)

                    BtopDieDutyStrip(duty: tele?.dieDuty10m ?? DieDuty10m(npuExecPct: 0, aclHostPct: 0, lockWastePct: 0, freePct: 100), height: 3)
                }
            }
            .padding(.horizontal, 7)
            .padding(.vertical, 5)
            .background(
                RoundedRectangle(cornerRadius: 6, style: .continuous)
                    .fill(selected ? BtopPalette.violet.opacity(0.14) : Color.white.opacity(0.03))
                    .overlay(
                        RoundedRectangle(cornerRadius: 6, style: .continuous)
                            .strokeBorder(selected ? BtopPalette.violet.opacity(0.75) : BtopPalette.border.opacity(0.6),
                                          lineWidth: selected ? 1.2 : 0.8)
                    )
            )
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(online
              ? store.tr("点击在左侧面板查看 \(dev.host)；条形为 10 分钟占空（核执行 / ACL / 锁浪费 / 空闲）",
                         "Show \(dev.host) in the panels on the left; the bar is the 10-minute duty (exec / ACL / waste / free)")
              : (dev.lastError ?? store.tr("\(dev.host) 遥测流未连接", "\(dev.host) telemetry stream not connected")))
    }
}

/// The 10-minute duty split: kernel execution, ACL host work, lock waste, free.
struct BtopDieDutyStrip: View {
    let duty: DieDuty10m
    let height: CGFloat

    var body: some View {
        GeometryReader { geo in
            let w = max(1, geo.size.width)
            HStack(spacing: 1) {
                Rectangle().fill(BtopPalette.cyan).frame(width: max(duty.npuExecPct > 0 ? 3 : 0, w * (duty.npuExecPct / 100)))
                Rectangle().fill(BtopPalette.amber).frame(width: max(0, w * (duty.aclHostPct / 100)))
                Rectangle().fill(BtopPalette.coral).frame(width: max(0, w * (duty.lockWastePct / 100)))
                Rectangle().fill(BtopPalette.emerald.opacity(0.28)).frame(maxWidth: .infinity)
            }
            .clipShape(Capsule())
        }
        .frame(height: height)
    }
}
