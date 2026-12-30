// What the commands need from the machine. `LiveDesktop` answers from macOS; `FixtureDesktop`
// answers from a recorded file so the contract can be exercised without any permission.

import CoreGraphics
import Foundation

struct AppRecord {
    let bundleID: String
    let name: String
    let pid: Int32
    /// Launch time in milliseconds since 1970. Together with the pid it survives pid reuse.
    let startedMs: Int
    let active: Bool
    let hidden: Bool
    let policy: String

    func json() -> [String: Any] {
        [
            "bundle_id": bundleID, "name": name, "pid": Int(pid), "started_ms": startedMs,
            "active": active, "hidden": hidden, "policy": policy,
        ]
    }
}

struct WindowRecord {
    let node: any UINode
    let facts: NodeFacts
    let main: Bool
    let focused: Bool
    let minimized: Bool
}

struct AppLocation {
    let bundleID: String
    let name: String
    let path: String
    let version: String

    func json() -> [String: Any] {
        ["bundle_id": bundleID, "name": name, "path": path, "version": version]
    }
}

struct Permissions {
    let accessibility: Bool
    /// nil before macOS 27.3, where access is not granted per application.
    let allApplications: Bool?
    let screenRecording: Bool
}

enum CaptureTarget {
    case window(app: AppRecord, title: String?)
    case display(id: UInt32?)
}

struct Frame {
    let width: Int
    let height: Int
    let scale: Double
    let capturedAt: Date
    let source: [String: Any]
    let excluded: [String]
    let image: CGImage
}

@MainActor
protocol Desktop {
    func permissions() -> Permissions
    func accessibilityAllowed(for bundleID: String) -> Bool
    func session() -> (gui: Bool, locked: Bool)
    func runningApps() -> [AppRecord]
    func windows(of app: AppRecord) throws -> [WindowRecord]
    func menuBar(of app: AppRecord) throws -> (any UINode)?
    func locate(bundleID: String) -> AppLocation?
    func open(_ location: AppLocation, urls: [URL]) async throws -> Int32
    func documentWindow(of app: AppRecord, url: URL) -> Bool
    func capture(_ target: CaptureTarget, exclude: Set<String>, maxDimension: Int) async throws
        -> Frame
    func requestPermission(_ name: String) -> Bool
    /// A line in the fixture's journal; nothing on a live desktop.
    func note(_ event: [String: Any])
}

/// Applications whose windows hold credentials or grant authority. Never observed, captured or
/// acted on, whatever the request says. The supervisor may add to this list, never shorten it.
let protectedApps: Set<String> = [
    "com.apple.SecurityAgent", "com.apple.LocalAuthentication.UIAgent",
    "com.apple.UserNotificationCenter", "com.apple.coreservices.uiagent", "com.apple.loginwindow",
    "com.apple.accessibility.universalAccessAuthWarn", "com.apple.AuthenticationServicesCore.AuthenticationServicesAgent",
    "com.apple.keychainaccess", "com.apple.Passwords", "com.apple.Passwords.MenuBarExtra",
    "com.1password.1password", "com.agilebits.onepassword7", "com.agilebits.onepassword-osx",
    "com.bitwarden.desktop", "com.lastpass.LastPass", "com.dashlane.Dashlane",
    "com.dashlane.dashlanephonefinal", "org.keepassxc.keepassxc", "in.sinew.Enpass-Desktop",
    "me.proton.pass.electron", "com.nordpass.macos.NordPass", "com.callpod.keepermac.lite",
    "com.markmcguill.strongbox.mac", "com.outercorner.Secrets", "com.apple.ScreenSharing",
    // SUAR's own app shows the approval buttons.
    "com.suar.mac", "com.suar.helper.desktop",
]
/// What is typed or chosen in one of these runs as a command, so nothing is ever acted on there.
let commandApps: Set<String> = [
    "com.apple.Terminal", "com.googlecode.iterm2", "dev.warp.Warp-Stable", "net.kovidgoyal.kitty",
    "org.alacritty", "com.mitchellh.ghostty", "com.github.wez.wezterm", "co.zeit.hyper",
    "com.apple.ScriptEditor2", "com.apple.Automator", "com.apple.shortcuts",
]
/// Readable, but never acted on: every pane can change what this Mac allows.
let untouchableApps: Set<String> = ["com.apple.systempreferences", "com.apple.SystemSettings"]
let systemDialogSubrole = "AXSystemDialog"

let accessibilityPane = "System Settings > Privacy & Security > Accessibility"
let overridePane = "System Settings > Privacy & Security > System & App Protection Override"
let screenRecordingPane = "System Settings > Privacy & Security > Screen & System Audio Recording"
let accessibilityURL = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
let screenRecordingURL = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"

/// LaunchServices ignores the case of a bundle id, so every list is matched that way too.
func listed(_ bundleID: String, _ names: Set<String>) -> Bool {
    let folded = bundleID.lowercased()
    return names.contains { $0.lowercased() == folded }
}

func perApplicationAccess() -> Bool {
    if #available(macOS 27.3, *) {
        return true
    }
    return false
}

func permissionError(_ permission: String, target: String? = nil) -> HelperError {
    var details = ["permission": permission, "grant_to": Bundle.main.executablePath ?? helperIdentifier]
    let message: String
    if permission == "accessibility" {
        details["pane"] = perApplicationAccess() ? overridePane : accessibilityPane
        details["settings_url"] = accessibilityURL
        if let target {
            details["target"] = target
            message = "Accessibility access to \(target) is not granted"
        } else {
            message = "Accessibility access is not granted"
        }
    } else {
        details["pane"] = screenRecordingPane
        details["settings_url"] = screenRecordingURL
        message = "Screen Recording access is not granted"
    }
    return HelperError(code: "PERMISSION_REQUIRED", message: message, details: details)
}

extension Desktop {
    /// Refuses unless the owner is logged in at an unlocked screen.
    func requireSession() throws {
        let state = session()
        guard state.gui else {
            throw HelperError(code: "NO_GUI_SESSION", message: "no desktop session is available")
        }
        guard !state.locked else {
            throw HelperError(code: "SESSION_LOCKED", message: "the screen is locked")
        }
    }

    func requireAccessibility(for bundleID: String) throws {
        guard permissions().accessibility else {
            throw permissionError("accessibility")
        }
        guard accessibilityAllowed(for: bundleID) else {
            throw permissionError("accessibility", target: bundleID)
        }
    }

    /// The one running application the request names, checked against pid reuse.
    func resolveApp(bundleID: String?, pid: Int?, startedMs: Int?) throws -> AppRecord {
        let apps = runningApps()
        var matches: [AppRecord]
        if let bundleID {
            matches = apps.filter { $0.bundleID == bundleID }
        } else {
            matches = apps.filter { $0.active }
        }
        if let pid {
            matches = matches.filter { Int($0.pid) == pid }
        }
        guard let app = matches.first else {
            throw HelperError(
                code: pid == nil ? "APP_NOT_RUNNING" : "APP_CHANGED",
                message: "the application is not running\(pid == nil ? "" : " as the process that was observed")")
        }
        guard matches.count == 1 else {
            throw HelperError(
                code: "AMBIGUOUS_APP", message: "more than one instance of the application is running",
                details: ["pids": matches.map { String($0.pid) }.joined(separator: ",")])
        }
        if let startedMs, startedMs != app.startedMs {
            throw HelperError(code: "APP_CHANGED", message: "the application was restarted")
        }
        return app
    }
}
