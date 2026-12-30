// A recorded desktop, selected with SUAR_DESKTOP_FIXTURE. The supervisor never sets that
// variable: it starts the helper with a fixed environment. Tests use it to run every command,
// including the refusals, through the real binary without any macOS permission.
//
// Every command and every action is appended to the fixture's journal, which is how the tests
// show what was and was not done.

import Foundation

let fixtureEnvironment = "SUAR_DESKTOP_FIXTURE"

@MainActor
final class Journal {
    private let path: String?

    init(path: String?) {
        self.path = path
    }

    func append(_ event: [String: Any]) {
        guard let path else { return }
        var line = encode(event)
        line.append(0x0a)
        // Plain append: Foundation's file creation goes through a temporary directory that the
        // sandbox does not let the helper write.
        guard let stream = fopen(path, "a") else { return }
        defer { fclose(stream) }
        _ = line.withUnsafeBytes { fwrite($0.baseAddress, 1, $0.count, stream) }
    }
}

@MainActor
final class FixtureNode: UINode {
    private let fields: [String: Any]
    private let journal: Journal
    private var current: String?
    private lazy var kept: [FixtureNode] = (fields["children"] as? [[String: Any]] ?? []).map {
        FixtureNode($0, journal: journal)
    }

    init(_ fields: [String: Any], journal: Journal) {
        self.fields = fields
        self.journal = journal
        if let number = fields["value"] as? NSNumber {
            current = number.stringValue
        }
        if let text = fields["value"] as? String {
            current = text
        }
    }

    private func text(_ key: String) -> String {
        fields[key] as? String ?? ""
    }

    private func flag(_ key: String, default fallback: Bool) -> Bool {
        (fields[key] as? NSNumber)?.boolValue ?? fallback
    }

    func facts() -> NodeFacts {
        var facts = NodeFacts()
        facts.role = text("role")
        facts.subrole = text("subrole")
        facts.title = text("title")
        facts.description = text("description")
        facts.identifier = text("identifier")
        facts.placeholder = text("placeholder")
        facts.enabled = flag("enabled", default: true)
        facts.focused = flag("focused", default: false)
        if let frame = fields["frame"] as? [NSNumber], frame.count == 4 {
            facts.frame = CGRect(
                x: frame[0].doubleValue, y: frame[1].doubleValue, width: frame[2].doubleValue,
                height: frame[3].doubleValue)
        }
        return facts
    }

    func value(maxLength: Int) -> String? {
        if isSecure(facts()) {
            // A recorded password is only here to prove that nothing asks for it.
            journal.append(["event": "secure_value_read", "title": text("title")])
        }
        return current.map { clipped($0, maxLength) }
    }

    func children(limit: Int) -> (nodes: [any UINode], more: Bool) {
        (Array(kept.prefix(limit)), kept.count > limit)
    }

    func actions() -> [String] {
        fields["actions"] as? [String] ?? (interactiveRoles.contains(text("role")) ? ["AXPress"] : [])
    }

    func valueSettable() -> Bool {
        flag("settable", default: textRoles.contains(text("role")))
    }

    private func result(_ key: String) -> ActionOutcome {
        switch text(key) {
        case "refused": return .refused("fixture")
        case "uncertain": return .uncertain("fixture")
        default: return .done
        }
    }

    func press() -> ActionOutcome {
        let outcome = result("press_result")
        journal.append(["event": "press", "role": text("role"), "title": text("title")])
        if case .done = outcome, let next = fields["value_after_press"] as? String {
            current = next
        }
        return outcome
    }

    func setValue(_ text: String) -> ActionOutcome {
        let outcome = result("set_result")
        journal.append([
            "event": "set_value", "role": self.text("role"), "title": self.text("title"),
            "secure": isSecure(facts()), "length": text.count,
        ])
        if case .done = outcome {
            current = fields["value_after_set"] as? String ?? text
        }
        return outcome
    }
}

@MainActor
final class FixtureDesktop: Desktop {
    private let fields: [String: Any]
    private let journal: Journal
    private var windowCache: [Int32: [WindowRecord]] = [:]
    private var menuCache: [Int32: FixtureNode] = [:]

    init(path: String) throws {
        guard let data = FileManager.default.contents(atPath: path),
            let parsed = try? JSONSerialization.jsonObject(with: data),
            let fields = parsed as? [String: Any]
        else {
            throw HelperError.invalid("the fixture is not a JSON object")
        }
        self.fields = fields
        journal = Journal(path: fields["journal"] as? String)
    }

    private var apps: [[String: Any]] {
        fields["apps"] as? [[String: Any]] ?? []
    }

    private func granted(_ name: String) -> Bool {
        ((fields["permissions"] as? [String: Any])?[name] as? NSNumber)?.boolValue ?? false
    }

    func permissions() -> Permissions {
        Permissions(
            accessibility: granted("accessibility"),
            allApplications: (fields["permissions"] as? [String: Any])?["all_applications"]
                .flatMap { ($0 as? NSNumber)?.boolValue },
            screenRecording: granted("screen_recording"))
    }

    func accessibilityAllowed(for bundleID: String) -> Bool {
        guard granted("accessibility") else { return false }
        let denied = (fields["permissions"] as? [String: Any])?["denied_targets"] as? [String]
        return !(denied ?? []).contains(bundleID)
    }

    func session() -> (gui: Bool, locked: Bool) {
        (true, (fields["locked"] as? NSNumber)?.boolValue ?? false)
    }

    private func record(_ app: [String: Any]) -> AppRecord? {
        guard let bundleID = app["bundle_id"] as? String, let pid = app["pid"] as? NSNumber else {
            return nil
        }
        return AppRecord(
            bundleID: bundleID, name: app["name"] as? String ?? bundleID, pid: pid.int32Value,
            startedMs: (app["started_ms"] as? NSNumber)?.intValue ?? 0,
            active: (app["active"] as? NSNumber)?.boolValue ?? false,
            hidden: (app["hidden"] as? NSNumber)?.boolValue ?? false,
            policy: app["policy"] as? String ?? "regular")
    }

    func runningApps() -> [AppRecord] {
        apps.compactMap { record($0) }
    }

    private func raw(_ app: AppRecord) -> [String: Any] {
        apps.first { ($0["pid"] as? NSNumber)?.int32Value == app.pid } ?? [:]
    }

    func windows(of app: AppRecord) throws -> [WindowRecord] {
        if let cached = windowCache[app.pid] {
            return cached
        }
        let windows = (raw(app)["windows"] as? [[String: Any]] ?? []).map { window in
            let node = FixtureNode(window, journal: journal)
            func flag(_ key: String) -> Bool { (window[key] as? NSNumber)?.boolValue ?? false }
            return WindowRecord(
                node: node, facts: node.facts(), main: flag("main"), focused: flag("focused"),
                minimized: flag("minimized"))
        }
        windowCache[app.pid] = windows
        return windows
    }

    func menuBar(of app: AppRecord) throws -> (any UINode)? {
        if let cached = menuCache[app.pid] {
            return cached
        }
        guard let menu = raw(app)["menu"] as? [String: Any] else { return nil }
        let node = FixtureNode(menu, journal: journal)
        menuCache[app.pid] = node
        return node
    }

    func locate(bundleID: String) -> AppLocation? {
        guard let known = (fields["installed"] as? [String: Any])?[bundleID] as? [String: Any]
        else {
            return nil
        }
        return AppLocation(
            bundleID: bundleID, name: known["name"] as? String ?? bundleID,
            path: known["path"] as? String ?? "", version: known["version"] as? String ?? "")
    }

    func open(_ location: AppLocation, urls: [URL]) async throws -> Int32 {
        journal.append([
            "event": "open", "bundle_id": location.bundleID,
            "urls": urls.map { $0.absoluteString },
        ])
        let known = (fields["installed"] as? [String: Any])?[location.bundleID] as? [String: Any]
        if (known?["launch_fails"] as? NSNumber)?.boolValue ?? false {
            throw HelperError(
                code: "LAUNCH_FAILED", message: "macOS could not open the application",
                performed: .unknown)
        }
        if let running = runningApps().first(where: { $0.bundleID == location.bundleID }) {
            return running.pid
        }
        return (known?["pid"] as? NSNumber)?.int32Value ?? -1
    }

    func documentWindow(of app: AppRecord, url: URL) -> Bool {
        (raw(app)["documents"] as? [String] ?? []).contains(url.path)
    }

    func capture(_ target: CaptureTarget, exclude: Set<String>, maxDimension: Int) async throws
        -> Frame
    {
        guard granted("screen_recording") else {
            throw permissionError("screen_recording")
        }
        var source: [String: Any]
        var excluded: [String] = []
        switch target {
        case .window(let app, let title):
            source = [
                "kind": "window", "window_id": 1, "title": title ?? "", "bundle_id": app.bundleID,
                "pid": Int(app.pid),
            ]
        case .display(let id):
            source = ["kind": "display", "display_id": Int(id ?? 1)]
            excluded = runningApps().map { $0.bundleID }.filter { exclude.contains($0) }.sorted()
        }
        journal.append(["event": "capture", "source": source, "excluded": excluded])
        guard let path = fields["frame_image"] as? String else {
            throw HelperError(code: "CAPTURE_FAILED", message: "the fixture has no frame")
        }
        let image = try readImage(URL(fileURLWithPath: path))
        let scale = (fields["frame_scale"] as? NSNumber)?.doubleValue ?? 2.0
        if let frame = fields["frame_points"] as? [NSNumber], frame.count == 4 {
            source["frame_points"] = frame.map { $0.intValue }
        }
        return Frame(
            width: image.width, height: image.height, scale: scale, capturedAt: Date(),
            source: source, excluded: excluded, image: image)
    }

    func requestPermission(_ name: String) -> Bool {
        journal.append(["event": "prompt", "permission": name])
        return granted(name)
    }

    func note(_ event: [String: Any]) {
        journal.append(event)
    }
}
