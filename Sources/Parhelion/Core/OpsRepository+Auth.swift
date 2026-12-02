import Foundation

extension OpsRepository {
    func fetchCaptcha() async throws -> (String, String)? {
        let data = try await client.execute(["auth", "judge-captcha", "--json"], timeout: 20.0, allowNonZeroExit: true)
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              (obj["ok"] as? Bool) == true,
              let cid = obj["captcha_id"] as? String,
              let path = obj["svg_path"] as? String else { return nil }
        return (cid, path)
    }

    func loginJudge(
        account: String,
        password: String,
        captchaId: String,
        captchaCode: String,
        accountId: String = "primary",
        label: String = "",
        rememberPassword: Bool = false
    ) async throws -> (Bool, String) {
        var args = ["auth", "judge-login", "--account", account, "--account-id", accountId, "--json"]
        if !label.isEmpty {
            args += ["--label", label]
        }
        if !captchaId.isEmpty && !captchaCode.isEmpty {
            args += ["--captcha-id", captchaId, "--captcha-code", captchaCode]
        }
        if rememberPassword { args.append("--remember-password") }
        let data = try await client.execute(args, stdinString: password, timeout: 45.0, allowNonZeroExit: true)
        if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            let ok = (obj["ok"] as? Bool) ?? false
            guard ok else { return (false, obj["error"] as? String ?? "Login failed") }
            if obj["password_saved"] as? Bool == false {
                return (true, "Signed in. Keychain could not save the password.")
            }
            return (true, "Signed in (\(obj["user_id"] as? String ?? "OK"))")
        }
        return (false, "Invalid response")
    }

    func refreshJudgeAccount(id: String?, force: Bool = true) async throws -> (Bool, String) {
        var args = ["auth", "judge-refresh", "--json"]
        if let id {
            args += ["--account-id", id]
        } else {
            args.append("--all")
        }
        if force { args.append("--force") }
        let data = try await client.execute(args, timeout: id == nil ? 360.0 : 55.0, allowNonZeroExit: true)
        guard let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return (false, "Invalid response")
        }
        guard obj["ok"] as? Bool == true else {
            let error = obj["error"] as? String
            return (false, error == "no_saved_password" ? "No saved password. Sign in manually." : error ?? "Refresh failed")
        }
        if id != nil {
            return (true, obj["skipped"] as? Bool == true ? "Session is still current." : "Session refreshed.")
        }
        let refreshed = (obj["refreshed"] as? [String])?.count ?? 0
        let failed = (obj["failed"] as? [[String: Any]])?.count ?? 0
        if failed > 0 {
            return (false, "Refreshed \(refreshed) session(s). \(failed) require manual sign-in.")
        }
        return (true, "Refreshed \(refreshed) session(s).")
    }

    func forgetJudgePassword(id: String) async throws -> (Bool, String) {
        let data = try await client.execute(
            ["auth", "judge-forget", "--account-id", id, "--json"], timeout: 15.0, allowNonZeroExit: true
        )
        guard let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              obj["ok"] as? Bool == true else { return (false, "Could not forget the Judge password.") }
        return (true, "Saved password removed.")
    }

    func importJudgeSession(filePath: String, label: String) async throws -> (Bool, String) {
        var args = ["auth", "judge-import", filePath, "--json"]
        if !label.isEmpty { args += ["--label", label] }
        let data = try await client.execute(args, timeout: 10.0, allowNonZeroExit: true)
        if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            let ok = (obj["ok"] as? Bool) ?? false
            return (ok, ok ? "Imported (\(obj["user_id"] as? String ?? "OK"))" : (obj["error"] as? String ?? "Import failed"))
        }
        return (false, "Invalid response")
    }

    func setCaptain(id: String, workspace: String) async throws {
        _ = try await client.execute(["auth", "judge-captain", id, "--workspace", workspace, "--json"])
    }

    func toggleJudgeAccount(id: String, enabled: Bool) async throws {
        _ = try await client.execute(["auth", "judge-toggle", id, "--enabled", enabled ? "1" : "0", "--json"])
    }

    func removeJudgeAccount(id: String) async throws {
        _ = try await client.execute(["auth", "judge-remove", id, "--json"])
    }

    func logoutJudge() async throws {
        _ = try await client.execute(["auth", "judge-logout", "--json"])
    }

    func loginGitCode(token: String) async throws -> (Bool, String) {
        let data = try await client.execute(["auth", "gitcode-login", "--json"], stdinString: token, timeout: 20.0, allowNonZeroExit: true)
        if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any], (obj["ok"] as? Bool) == true {
            return (true, "GitCode token verified & saved")
        }
        return (false, "GitCode authentication failed")
    }
}
