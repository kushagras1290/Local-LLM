// The real desktop: NSWorkspace for applications, AXUIElement for interface elements.
// Nothing here prompts for a permission; only `requestPermission` does, and only the owner's
// own command reaches it.

import AppKit
import ApplicationServices
import Foundation

let axMessagingTimeoutSeconds: Float = 2.0
let launchPollStep: UInt64 = 100_000_000

/// When the kernel started a process. NSRunningApplication.launchDate is missing for anything
/// that was not started through LaunchServices, and a pid alone can be reused.
func processStartMs(_ pid: Int32) -> Int {
    var info = proc_bsdinfo()
    let size = Int32(MemoryLayout<proc_bsdinfo>.size)
    guard proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, size) == size else { return 0 }
    return Int(info.pbi_start_tvsec) * 1000 + Int(info.pbi_start_tvusec) / 1000
}

func outcome(_ error: AXError) -> ActionOutcome {
    switch error {
    case .success:
        return .done
    case .actionUnsupported, .attributeUnsupported, .invalidUIElement, .illegalArgument,
        .apiDisabled, .notImplemented, .noValue, .parameterizedAttributeUnsupported:
        return .refused("AXError \(error.rawValue)")
    default:
        // cannotComplete and failure are also what a press returns when the application is
        // busy showing the dialog that the press opened.
        return .uncertain("AXError \(error.rawValue)")
    }
}

@MainActor
final class AXNode: UINode {
    let element: AXUIElement

    init(_ element: AXUIElement) {
        self.element = element
    }

    private static let factNames: [String] = [
        kAXRoleAttribute, kAXSubroleAttribute, kAXTitleAttribute, kAXDescriptionAttribute,
        kAXIdentifierAttribute, kAXPlaceholderValueAttribute, kAXEnabledAttribute,
        kAXFocusedAttribute, kAXPositionAttribute, kAXSizeAttribute,
    ]

    func facts() -> NodeFacts {
        var facts = NodeFacts()
        var values: CFArray?
        let error = AXUIElementCopyMultipleAttributeValues(
            element, Self.factNames as CFArray, AXCopyMultipleAttributeOptions(rawValue: 0),
            &values)
        guard error == .success, let items = values as? [AnyObject],
            items.count == Self.factNames.count
        else {
            return facts
        }
        facts.role = items[0] as? String ?? ""
        facts.subrole = items[1] as? String ?? ""
        facts.title = items[2] as? String ?? ""
        facts.description = items[3] as? String ?? ""
        facts.identifier = items[4] as? String ?? ""
        facts.placeholder = items[5] as? String ?? ""
        facts.enabled = (items[6] as? NSNumber)?.boolValue ?? true
        facts.focused = (items[7] as? NSNumber)?.boolValue ?? false
        var origin = CGPoint.zero
        var size = CGSize.zero
        if let position = axValue(items[8]), AXValueGetValue(position, .cgPoint, &origin),
            let extent = axValue(items[9]), AXValueGetValue(extent, .cgSize, &size)
        {
            facts.frame = CGRect(origin: origin, size: size)
        }
        return facts
    }

    private func axValue(_ item: AnyObject) -> AXValue? {
        guard CFGetTypeID(item) == AXValueGetTypeID() else { return nil }
        return (item as! AXValue)
    }

    func attribute(_ name: String) -> AnyObject? {
        var value: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success else {
            return nil
        }
        return value
    }

    func flag(_ name: String) -> Bool {
        (attribute(name) as? NSNumber)?.boolValue ?? false
    }

    func value(maxLength: Int) -> String? {
        guard let value = attribute(kAXValueAttribute) else { return nil }
        if let text = value as? String {
            return clipped(text, maxLength)
        }
        if let text = value as? NSAttributedString {
            return clipped(text.string, maxLength)
        }
        if let number = value as? NSNumber {
            return number.stringValue
        }
        return nil
    }

    func children(limit: Int) -> (nodes: [any UINode], more: Bool) {
        var count: CFIndex = 0
        let name = kAXChildrenAttribute as CFString
        guard AXUIElementGetAttributeValueCount(element, name, &count) == .success, count > 0 else {
            return ([], false)
        }
        var values: CFArray?
        guard AXUIElementCopyAttributeValues(element, name, 0, limit, &values) == .success,
            let items = values as? [AnyObject]
        else {
            return ([], false)
        }
        let nodes = items.filter { CFGetTypeID($0) == AXUIElementGetTypeID() }
            .map { AXNode($0 as! AXUIElement) }
        return (nodes, count > limit)
    }

    func actions() -> [String] {
        var names: CFArray?
        guard AXUIElementCopyActionNames(element, &names) == .success else { return [] }
        return names as? [String] ?? []
    }

    func valueSettable() -> Bool {
        var settable: DarwinBoolean = false
        let error = AXUIElementIsAttributeSettable(
            element, kAXValueAttribute as CFString, &settable)
        return error == .success && settable.boolValue
    }

    func press() -> ActionOutcome {
        outcome(AXUIElementPerformAction(element, kAXPressAction as CFString))
    }

    func setValue(_ text: String) -> ActionOutcome {
        outcome(
            AXUIElementSetAttributeValue(element, kAXValueAttribute as CFString, text as CFString))
    }
}

@MainActor
final class LiveDesktop: Desktop {
    func permissions() -> Permissions {
        var all: Bool?
        if #available(macOS 27.3, *) {
            let options = [
                kAXTrustedCheckOptionTargetBundleIdentifier as String:
                    kAXTrustedCheckTargetAllApplications
            ]
            all = AXIsProcessTrustedWithOptions(options as CFDictionary)
        }
        return Permissions(
            accessibility: AXIsProcessTrusted(), allApplications: all,
            screenRecording: CGPreflightScreenCaptureAccess())
    }

    func accessibilityAllowed(for bundleID: String) -> Bool {
        if #available(macOS 27.3, *) {
            let options = [kAXTrustedCheckOptionTargetBundleIdentifier as String: bundleID]
            return AXIsProcessTrustedWithOptions(options as CFDictionary)
        }
        return AXIsProcessTrusted()
    }

    func session() -> (gui: Bool, locked: Bool) {
        guard let state = CGSessionCopyCurrentDictionary() as? [String: Any] else {
            return (false, false)
        }
        let console = (state["kCGSSessionOnConsoleKey"] as? NSNumber)?.boolValue ?? false
        let locked = (state["CGSSessionScreenIsLocked"] as? NSNumber)?.boolValue ?? false
        return (console, locked)
    }

    private func record(_ app: NSRunningApplication) -> AppRecord? {
        guard let bundleID = app.bundleIdentifier, !app.isTerminated else { return nil }
        let policy: String
        switch app.activationPolicy {
        case .regular: policy = "regular"
        case .accessory: policy = "accessory"
        default: policy = "background"
        }
        let started = processStartMs(app.processIdentifier)
        return AppRecord(
            bundleID: bundleID, name: app.localizedName ?? bundleID, pid: app.processIdentifier,
            startedMs: started, active: app.isActive, hidden: app.isHidden, policy: policy)
    }

    func runningApps() -> [AppRecord] {
        NSWorkspace.shared.runningApplications.compactMap { record($0) }
    }

    private func applicationElement(_ app: AppRecord) throws -> AXNode {
        let element = AXUIElementCreateApplication(app.pid)
        AXUIElementSetMessagingTimeout(element, axMessagingTimeoutSeconds)
        var role: CFTypeRef?
        let error = AXUIElementCopyAttributeValue(element, kAXRoleAttribute as CFString, &role)
        if error == .apiDisabled {
            throw permissionError("accessibility", target: app.bundleID)
        }
        if error == .cannotComplete || error == .invalidUIElement {
            throw HelperError(
                code: "APP_UNRESPONSIVE", message: "the application did not answer",
                details: ["ax_error": String(error.rawValue)])
        }
        return AXNode(element)
    }

    func windows(of app: AppRecord) throws -> [WindowRecord] {
        let application = try applicationElement(app)
        guard let items = application.attribute(kAXWindowsAttribute) as? [AnyObject] else {
            return []
        }
        return items.filter { CFGetTypeID($0) == AXUIElementGetTypeID() }.map { item in
            let node = AXNode(item as! AXUIElement)
            return WindowRecord(
                node: node, facts: node.facts(), main: node.flag(kAXMainAttribute),
                focused: node.flag(kAXFocusedAttribute),
                minimized: node.flag(kAXMinimizedAttribute))
        }
    }

    func menuBar(of app: AppRecord) throws -> (any UINode)? {
        let application = try applicationElement(app)
        guard let bar = application.attribute(kAXMenuBarAttribute),
            CFGetTypeID(bar) == AXUIElementGetTypeID()
        else {
            return nil
        }
        return AXNode(bar as! AXUIElement)
    }

    func locate(bundleID: String) -> AppLocation? {
        guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID),
            let bundle = Bundle(url: url)
        else {
            return nil
        }
        let info = bundle.infoDictionary ?? [:]
        let name =
            info["CFBundleDisplayName"] as? String ?? info["CFBundleName"] as? String
            ?? url.deletingPathExtension().lastPathComponent
        return AppLocation(
            bundleID: bundleID, name: name, path: url.path,
            version: info["CFBundleShortVersionString"] as? String ?? "")
    }

    func open(_ location: AppLocation, urls: [URL]) async throws -> Int32 {
        let configuration = NSWorkspace.OpenConfiguration()
        configuration.activates = true
        configuration.addsToRecentItems = false
        // A launch that needs the owner (translocation, first-run consent) fails instead of
        // putting up a dialog that nobody asked for.
        configuration.promptsUserIfNeeded = false
        let application = URL(fileURLWithPath: location.path)
        do {
            if urls.isEmpty {
                return try await NSWorkspace.shared.openApplication(
                    at: application, configuration: configuration
                ).processIdentifier
            }
            return try await NSWorkspace.shared.open(
                urls, withApplicationAt: application, configuration: configuration
            ).processIdentifier
        } catch {
            // The request reached LaunchServices; whether the application started is not known.
            throw HelperError(
                code: "LAUNCH_FAILED", message: "macOS could not open the application",
                performed: .unknown, details: ["reason": error.localizedDescription])
        }
    }

    func documentWindow(of app: AppRecord, url: URL) -> Bool {
        guard let windows = try? windows(of: app) else { return false }
        return windows.contains { window in
            guard let node = window.node as? AXNode,
                let document = node.attribute(kAXDocumentAttribute) as? String,
                let shown = URL(string: document)
            else {
                return false
            }
            return shown.standardizedFileURL.path == url.standardizedFileURL.path
        }
    }

    func capture(_ target: CaptureTarget, exclude: Set<String>, maxDimension: Int) async throws
        -> Frame
    {
        try await captureFrame(target, exclude: exclude, maxDimension: maxDimension)
    }

    func requestPermission(_ name: String) -> Bool {
        if name == "screen_recording" {
            return CGRequestScreenCaptureAccess()
        }
        // The documented key; the imported constant is a mutable global that Swift 6 rejects.
        let options = ["AXTrustedCheckOptionPrompt": true]
        return AXIsProcessTrustedWithOptions(options as CFDictionary)
    }

    func note(_ event: [String: Any]) {}
}

/// Waits for a process to appear among the running applications.
@MainActor
func awaitLaunch(_ desktop: any Desktop, pid: Int32, until deadline: Date) async -> AppRecord? {
    while true {
        if let app = desktop.runningApps().first(where: { $0.pid == pid }) {
            return app
        }
        if Date() > deadline {
            return nil
        }
        try? await Task.sleep(nanoseconds: launchPollStep)
    }
}
