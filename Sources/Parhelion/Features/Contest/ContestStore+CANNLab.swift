import Foundation

extension ContestStore {
    func reloadCANNLabStatus(includeQuota: Bool = true) async {
        cannlabStatusGeneration &+= 1
        let generation = cannlabStatusGeneration
        isLoadingCANNLab = true
        defer { if generation == cannlabStatusGeneration { isLoadingCANNLab = false } }
        do {
            let st = try await repository.fetchCANNLabStatus(includeQuota: includeQuota)
            guard generation == cannlabStatusGeneration else { return }
            let previousConnections = Set(cannlabStatus?.polls.filter { $0.connectResult?.ok == true }.map(\.id) ?? [])
            let didConnect = st.polls.contains { $0.connectResult?.ok == true && !previousConnections.contains($0.id) }
            let poolChanged = st.cpuPool.map { $0 != cpuPool } ?? false
            cpuPool = st.cpuPool ?? cpuPool
            cannlabStatus = st
            cannlabError = nil
            let hasPolling = st.polls.contains { $0.state == "polling" }
            let hasPendingLogin = st.accounts.contains {
                let ls = $0.loginSession?.status ?? ""
                return ls == "waiting_browser" || ls == "waiting_manual" || ls == "starting"
            }
            if hasPolling || hasPendingLogin {
                ensureCANNLabRefreshTimer()
            } else {
                stopCANNLabRefreshTimer()
            }
            if didConnect || st.activeHost != activeSSHHost || st.pool != sshPool || poolChanged {
                await refreshCANNLabSSHHosts()
            }
        } catch {
            guard generation == cannlabStatusGeneration else { return }
            cannlabError = error.localizedDescription
        }
    }

    private func refreshCANNLabSSHHosts() async {
        let previous = activeSSHHost
        await reloadSSHHosts()
        if previous != activeSSHHost {
            stopTelemetryStream()
            hotStore.clearForHostSwitch()
            await daemonClient.configure(host: activeSSHHost, interval: nil)
            startTelemetryStream()
        }
        await refreshNpu(silent: true)
    }

    func ensureCANNLabRefreshTimer() {
        guard cannlabPollTimer == nil else { return }
        cannlabPollTimer = Timer.scheduledTimer(withTimeInterval: 3.0, repeats: true) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let self, !self.isLoadingCANNLab else { return }
                await self.reloadCANNLabStatus(includeQuota: false)
            }
        }
    }

    func stopCANNLabRefreshTimer() {
        cannlabPollTimer?.invalidate()
        cannlabPollTimer = nil
    }

    func addCANNLabAccount(id: String, label: String) async -> String? {
        do {
            let res = try await repository.addCANNLabAccount(id: id, label: label)
            if (res["ok"] as? Bool) == true {
                await reloadCANNLabStatus(includeQuota: false)
                return (res["account"] as? [String: Any])?["id"] as? String
            }
            cannlabError = Self.extractCANNLabError(res)
        } catch {
            cannlabError = error.localizedDescription
        }
        return nil
    }

    func removeCANNLabAccount(_ accountId: String) async {
        do {
            let res = try await repository.removeCANNLabAccount(id: accountId)
            if (res["ok"] as? Bool) != true {
                cannlabError = Self.extractCANNLabError(res)
            }
            await reloadCANNLabStatus()
            await reloadSSHHosts()
        } catch {
            cannlabError = error.localizedDescription
        }
    }

    func logoutCANNLabAccount(_ accountId: String) async {
        do {
            let res = try await repository.logoutCANNLabAccount(id: accountId)
            if (res["ok"] as? Bool) != true {
                cannlabError = Self.extractCANNLabError(res)
            }
            await reloadCANNLabStatus()
        } catch {
            cannlabError = error.localizedDescription
        }
    }

    func setCANNLabWebToken(accountId: String, token: String) async -> Bool {
        do {
            let res = try await repository.setCANNLabWebToken(accountId: accountId, token: token)
            await reloadCANNLabStatus(includeQuota: true)
            if (res["ok"] as? Bool) == true {
                return true
            }
            cannlabError = Self.extractCANNLabError(res)
        } catch {
            cannlabError = error.localizedDescription
        }
        return false
    }

    func startCANNLabEnvs(accountId: String, envIds: [String]) async {
        for eid in envIds { cannlabBusyEnvs.insert(eid) }
        defer { for eid in envIds { cannlabBusyEnvs.remove(eid) } }
        cannlabError = nil
        do {
            let res = try await repository.startCANNLabEnvironments(accountId: accountId, envIds: envIds, wait: true)
            if (res["ok"] as? Bool) != true {
                cannlabError = Self.extractCANNLabStartError(res)
            } else {
                bannerMessage = tr("CANNLab 服务器已启动", "CANNLab server started")
            }
            await reloadCANNLabStatus(includeQuota: false)
        } catch {
            cannlabError = error.localizedDescription
        }
    }

    func stopCANNLabEnvs(accountId: String, envIds: [String]) async {
        for eid in envIds { cannlabBusyEnvs.insert(eid) }
        defer { for eid in envIds { cannlabBusyEnvs.remove(eid) } }
        cannlabError = nil
        do {
            let res = try await repository.stopCANNLabEnvironments(accountId: accountId, envIds: envIds, wait: true)
            await refreshCANNLabSSHHosts()
            await reloadCANNLabStatus(includeQuota: false)
            if (res["ok"] as? Bool) != true {
                cannlabError = Self.extractCANNLabError(res)
            } else {
                bannerMessage = tr("CANNLab 服务器已停止（停止后不再消耗卡时）", "CANNLab server stopped")
            }
        } catch {
            cannlabError = error.localizedDescription
        }
    }

    func recoverCANNLabEnv(accountId: String, envId: String) async {
        cannlabBusyEnvs.insert(envId)
        defer { cannlabBusyEnvs.remove(envId) }
        cannlabError = nil
        do {
            let res = try await repository.recoverCANNLabEnvironment(accountId: accountId, envId: envId)
            if (res["ok"] as? Bool) != true {
                cannlabError = Self.extractCANNLabError(res)
            } else {
                bannerMessage = tr("已重启恢复 EXCEPTION 服务器", "Recovered EXCEPTION server")
            }
            await reloadCANNLabStatus(includeQuota: false)
        } catch {
            cannlabError = error.localizedDescription
        }
    }

    func connectCANNLabEnv(
        accountId: String,
        envId: String,
        alias: String = "",
        localPort: Int = 0,
        activate: Bool = false,
        pool: Bool = false,
        cpuPool: Bool = false,
        forceNpuBind: Bool = false
    ) async {
        cannlabBusyEnvs.insert(envId)
        defer { cannlabBusyEnvs.remove(envId) }
        cannlabError = nil
        do {
            let res = try await repository.connectCANNLabEnvironment(
                accountId: accountId,
                envId: envId,
                alias: alias,
                localPort: localPort,
                activate: activate,
                pool: pool,
                cpuPool: cpuPool,
                forceNpuBind: forceNpuBind,
                startIfStopped: false
            )
            if (res["ok"] as? Bool) == true {
                let usedAlias = (res["alias"] as? String) ?? alias
                let port = (res["local_port"] as? Int) ?? localPort
                bannerMessage = tr("隧道已连接: \(usedAlias) (127.0.0.1:\(port))", "Tunnel connected: \(usedAlias) (127.0.0.1:\(port))")
                await refreshCANNLabSSHHosts()
                await reloadCANNLabStatus(includeQuota: false)
                if let warning = res["warning"] as? String { bannerMessage = warning }
            } else {
                cannlabError = Self.extractCANNLabError(res)
            }
        } catch {
            cannlabError = error.localizedDescription
        }
    }

    func disconnectCANNLabEnv(accountId: String, envId: String) async {
        cannlabBusyEnvs.insert(envId)
        defer { cannlabBusyEnvs.remove(envId) }
        do {
            let res = try await repository.disconnectCANNLabEnvironment(accountId: accountId, envId: envId)
            await refreshCANNLabSSHHosts()
            await reloadCANNLabStatus(includeQuota: false)
            if res["ok"] as? Bool != true { cannlabError = Self.extractCANNLabError(res) }
        } catch {
            cannlabError = error.localizedDescription
        }
    }

    func startCANNLabPoll(
        accountId: String,
        envId: String,
        envName: String,
        intervalSec: Int,
        maxAttempts: Int,
        timeoutSec: Int,
        autoConnect: Bool,
        alias: String,
        localPort: Int,
        activate: Bool,
        pool: Bool,
        cpuPool: Bool = false,
        forceNpuBind: Bool = false
    ) async {
        cannlabError = nil
        do {
            let res = try await repository.startCANNLabPoll(
                accountId: accountId,
                envId: envId,
                envName: envName,
                intervalSec: intervalSec,
                maxAttempts: maxAttempts,
                timeoutSec: timeoutSec,
                autoConnect: autoConnect,
                alias: alias,
                localPort: localPort,
                activate: activate,
                pool: pool,
                cpuPool: cpuPool,
                forceNpuBind: forceNpuBind
            )
            if (res["ok"] as? Bool) == true {
                bannerMessage = tr("已开启轮询抢卡: \(envName)（每 \(intervalSec)s 重试）", "Polling start active for \(envName) (every \(intervalSec)s)")
                ensureCANNLabRefreshTimer()
            } else {
                cannlabError = Self.extractCANNLabError(res)
            }
            await reloadCANNLabStatus(includeQuota: false)
        } catch {
            cannlabError = error.localizedDescription
        }
    }

    func stopCANNLabPoll(_ jobId: String) async {
        do {
            _ = try await repository.stopCANNLabPoll(jobId: jobId)
            await reloadCANNLabStatus(includeQuota: false)
        } catch {
            cannlabError = error.localizedDescription
        }
    }

    static func extractCANNLabError(_ obj: [String: Any]) -> String {
        if let err = obj["error"] as? [String: Any] {
            let msg = (err["message"] as? String) ?? (err["detail"] as? String) ?? ""
            let hint = (obj["hint"] as? String) ?? ""
            if !hint.isEmpty && !msg.contains(hint) {
                return msg.isEmpty ? hint : "\(msg) · \(hint)"
            }
            if !msg.isEmpty { return msg }
        }
        if let msg = obj["error"] as? String, !msg.isEmpty { return msg }
        return (obj["hint"] as? String) ?? "CANNLab 操作失败"
    }

    static func extractCANNLabStartError(_ obj: [String: Any]) -> String {
        if let results = obj["results"] as? [[String: Any]] {
            let msgs = results.compactMap { r -> String? in
                guard (r["ok"] as? Bool) != true else { return nil }
                let eid = (r["env_id"] as? String)?.prefix(8) ?? ""
                return "[\(eid)] \(extractCANNLabError(r))"
            }
            if !msgs.isEmpty { return msgs.joined(separator: "\n") }
        }
        return extractCANNLabError(obj)
    }
}
