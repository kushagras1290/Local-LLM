// The commands. Each one checks permission and session state before it touches anything, and
// identifies its target again from the live system instead of trusting what it was told.

import Foundation

let maxValueCharacters = 10_000
let maxMenuDepth = 6
let maxWindowsListed = 50

@MainActor
func guardApp(_ bundleID: String, _ request: Request, acting: Bool) throws {
    let extra = Set(try request.strings("protected"))
    if listed(bundleID, protectedApps) || listed(bundleID, extra) {
        throw HelperError(
            code: "PROTECTED_APP",
            message: "\(bundleID) holds credentials or grants authority; SUAR never touches it")
    }
    if acting && listed(bundleID, untouchableApps) {
        throw HelperError(
            code: "PROTECTED_APP", message: "SUAR reads System Settings but never changes it")
    }
    if acting && listed(bundleID, commandApps) {
        throw HelperError(
            code: "WOULD_EXECUTE", message: "SUAR never types or chooses anything in \(bundleID)")
    }
    if let allowed = try request.optionalStrings("allowed"), !allowed.contains(bundleID) {
        throw HelperError(
            code: "APP_NOT_ALLOWED", message: "\(bundleID) is not in the owner's list of applications")
    }
}

@MainActor
func statusCommand(_ desktop: any Desktop, fixture: Bool) -> [String: Any] {
    let granted = desktop.permissions()
    let session = desktop.session()
    let version = ProcessInfo.processInfo.operatingSystemVersion
    return [
        "contract": contractVersion,
        "fixture": fixture,
        "helper": [
            "identifier": helperIdentifier, "path": Bundle.main.executablePath ?? "",
        ],
        "os_version": "\(version.majorVersion).\(version.minorVersion).\(version.patchVersion)",
        "per_application_access": perApplicationAccess(),
        "session": ["gui": session.gui, "locked": session.locked],
        "permissions": [
            "accessibility": [
                "granted": granted.accessibility,
                "all_applications": granted.allApplications.map { $0 as Any } ?? NSNull(),
                "pane": perApplicationAccess() ? overridePane : accessibilityPane,
                "settings_url": accessibilityURL,
            ],
            "screen_recording": [
                "granted": granted.screenRecording, "pane": screenRecordingPane,
                "settings_url": screenRecordingURL,
            ],
        ],
    ]
}

@MainActor
func appsCommand(_ desktop: any Desktop) -> [String: Any] {
    let apps = desktop.runningApps().filter { $0.policy == "regular" || $0.active }
    return [
        "apps": apps.sorted { $0.name.lowercased() < $1.name.lowercased() }.map { $0.json() },
        "frontmost": apps.first { $0.active }?.bundleID as Any? ?? NSNull(),
    ]
}

@MainActor
func locateCommand(_ desktop: any Desktop, _ request: Request) throws -> [String: Any] {
    let bundleID = try request.string("bundle_id")
    guard let location = desktop.locate(bundleID: bundleID) else {
        throw HelperError(code: "APP_NOT_FOUND", message: "no application is installed as \(bundleID)")
    }
    var body = location.json()
    body["running"] = desktop.runningApps().filter { $0.bundleID == bundleID }.map { Int($0.pid) }
    return body
}

@MainActor
func openCommand(_ desktop: any Desktop, _ request: Request) async throws -> [String: Any] {
    try desktop.requireSession()
    let bundleID = try request.string("bundle_id")
    let files = try request.strings("files")
    try guardApp(bundleID, request, acting: false)
    if !files.isEmpty && (listed(bundleID, untouchableApps) || listed(bundleID, commandApps)) {
        throw HelperError(code: "PROTECTED_APP", message: "no file is handed to \(bundleID)")
    }
    guard let location = desktop.locate(bundleID: bundleID) else {
        throw HelperError(code: "APP_NOT_FOUND", message: "no application is installed as \(bundleID)")
    }
    var urls: [URL] = []
    for file in files {
        guard file.hasPrefix("/"), FileManager.default.fileExists(atPath: file) else {
            throw HelperError(code: "FILE_NOT_FOUND", message: "a file to open does not exist")
        }
        urls.append(URL(fileURLWithPath: file))
    }
    let link = try request.optionalString("url")
    if let link {
        guard let url = URL(string: link), let scheme = url.scheme?.lowercased(),
            scheme == "http" || scheme == "https", url.host != nil
        else {
            throw HelperError.invalid("url must be an http or https address")
        }
        urls.append(url)
    }
    let wait = try request.int("launch_wait_ms", default: 3000, in: 0...15000)
    let wasRunning = desktop.runningApps().contains { $0.bundleID == bundleID }
    let pid = try await desktop.open(location, urls: urls)
    let deadline = Date().addingTimeInterval(Double(wait) / 1000)
    guard let app = await awaitLaunch(desktop, pid: pid, until: deadline), app.bundleID == bundleID
    else {
        throw HelperError(
            code: "LAUNCH_UNCONFIRMED",
            message: "macOS accepted the request but the application was not seen running",
            performed: .unknown)
    }
    let canObserve = desktop.permissions().accessibility && desktop.accessibilityAllowed(for: bundleID)
    var documents: [[String: Any]] = []
    for file in files {
        var observed = "unverified"
        if canObserve {
            observed = "no"
            while true {
                if desktop.documentWindow(of: app, url: URL(fileURLWithPath: file)) {
                    observed = "yes"
                    break
                }
                if Date() > deadline { break }
                try? await Task.sleep(nanoseconds: launchPollStep)
            }
        }
        documents.append(["path": file, "observed": observed])
    }
    var body: [String: Any] = [
        "app": app.json(), "location": location.json(), "was_running": wasRunning,
        "documents": documents,
    ]
    if let link {
        body["url"] = link
    }
    return body
}

func windowJSON(_ window: WindowRecord, index: Int) -> [String: Any] {
    var body: [String: Any] = [
        "index": index, "title": window.facts.title, "role": window.facts.role,
        "subrole": window.facts.subrole, "identifier": window.facts.identifier,
        "main": window.main, "focused": window.focused, "minimized": window.minimized,
    ]
    if let frame = window.facts.frame {
        body["frame"] = rectangle(frame)
    }
    return body
}

func chooseWindow(_ windows: [WindowRecord], _ selector: Request?) throws -> Int {
    guard !windows.isEmpty else {
        throw HelperError(code: "WINDOW_NOT_FOUND", message: "the application has no window")
    }
    guard let selector else {
        return windows.firstIndex { $0.focused } ?? windows.firstIndex { $0.main }
            ?? windows.firstIndex { !$0.minimized } ?? 0
    }
    if let index = try selector.optionalInt("index") {
        guard windows.indices.contains(index) else {
            throw HelperError(code: "WINDOW_NOT_FOUND", message: "the application has no such window")
        }
        return index
    }
    let title = try selector.string("title")
    let matches = windows.indices.filter { windows[$0].facts.title == title }
    guard let index = matches.first else {
        throw HelperError(code: "WINDOW_NOT_FOUND", message: "the application has no such window")
    }
    guard matches.count == 1 else {
        throw HelperError(code: "AMBIGUOUS_WINDOW", message: "more than one window has that title")
    }
    return index
}

@MainActor
func treeCommand(_ desktop: any Desktop, _ request: Request) throws -> [String: Any] {
    try desktop.requireSession()
    guard desktop.permissions().accessibility else {
        throw permissionError("accessibility")
    }
    let app = try desktop.resolveApp(
        bundleID: try request.optionalString("bundle_id"), pid: try request.optionalInt("pid"),
        startedMs: nil)
    try guardApp(app.bundleID, request, acting: false)
    try desktop.requireAccessibility(for: app.bundleID)
    let walker = Walker(limits: try WalkLimits(request))
    var body: [String: Any] = ["app": app.json()]
    if try request.optionalString("part") == "menu" {
        guard let bar = try desktop.menuBar(of: app) else {
            throw HelperError(code: "MENU_NOT_FOUND", message: "the application has no menu bar")
        }
        body["part"] = "menu"
        let revision = walker.run(root: bar, rootFacts: bar.facts())
        return body.merging(walker.json(revision: revision)) { _, new in new }
    }
    let windows = try desktop.windows(of: app)
    let index = try chooseWindow(windows, try request.optionalObject("window"))
    let window = windows[index]
    body["part"] = "window"
    body["window"] = windowJSON(window, index: index)
    body["windows"] = windows.prefix(maxWindowsListed).enumerated().map {
        windowJSON($0.element, index: $0.offset)
    }
    let revision = walker.run(root: window.node, rootFacts: window.facts)
    return body.merging(walker.json(revision: revision)) { _, new in new }
}

/// The one window that still has the identity that was observed.
func sameWindow(_ windows: [WindowRecord], _ identity: Request) throws -> WindowRecord? {
    let title = try identity.string("title")
    let role = try identity.string("role")
    let subrole = try identity.string("subrole")
    let identifier = try identity.string("identifier")
    let matches = windows.filter {
        $0.facts.title == title && $0.facts.role == role && $0.facts.subrole == subrole
            && $0.facts.identifier == identifier
    }
    guard matches.count <= 1 else {
        throw HelperError(
            code: "AMBIGUOUS_WINDOW", message: "more than one window matches what was observed")
    }
    return matches.first
}

@MainActor
func actCommand(_ desktop: any Desktop, _ request: Request) async throws -> [String: Any] {
    try desktop.requireSession()
    guard desktop.permissions().accessibility else {
        throw permissionError("accessibility")
    }
    let operation = try request.string("op")
    guard ["press", "set_value", "menu"].contains(operation) else {
        throw HelperError.invalid("op must be press, set_value or menu")
    }
    let target = try request.object("app")
    let app = try desktop.resolveApp(
        bundleID: try target.string("bundle_id"), pid: try target.int("pid"),
        startedMs: try target.int("started_ms"))
    try guardApp(app.bundleID, request, acting: true)
    try desktop.requireAccessibility(for: app.bundleID)
    let settle = UInt64(try request.int("settle_ms", default: 250, in: 0...5000)) * 1_000_000
    if operation == "menu" {
        return try await chooseMenuItem(desktop, app, request, settle: settle)
    }
    let identity = try request.object("window")
    guard let window = try sameWindow(try desktop.windows(of: app), identity) else {
        throw HelperError(code: "WINDOW_CHANGED", message: "the observed window is no longer there")
    }
    guard window.facts.subrole != systemDialogSubrole else {
        throw HelperError(code: "PROTECTED_WINDOW", message: "SUAR never acts on a system dialog")
    }
    let limits = try WalkLimits(request)
    let walker = Walker(limits: limits)
    let revision = walker.run(root: window.node, rootFacts: window.facts)
    guard !walker.timedOut else {
        throw HelperError(code: "TREE_UNSTABLE", message: "the window could not be read in time")
    }
    guard revision == (try request.string("expected_revision")) else {
        throw HelperError(
            code: "STALE_REVISION", message: "the window changed after it was observed",
            details: ["revision": revision])
    }
    let path = try request.string("path")
    guard let element = walker.elements.first(where: { $0.path == path }),
        element.fingerprint == (try request.string("fingerprint")),
        element.chain == (try request.string("chain"))
    else {
        throw HelperError(code: "ELEMENT_CHANGED", message: "the element is no longer where it was")
    }
    guard !element.secure else {
        throw HelperError(code: "SECURE_FIELD", message: "SUAR never types into a password field")
    }
    guard element.facts.enabled else {
        throw HelperError(code: "ELEMENT_DISABLED", message: "the element is disabled")
    }
    var text = ""
    let result: ActionOutcome
    if operation == "press" {
        guard element.actions.contains("AXPress") else {
            throw HelperError(code: "ACTION_UNSUPPORTED", message: "the element cannot be pressed")
        }
        result = element.node.press()
    } else {
        text = try request.string("value")
        guard text.count <= maxValueCharacters else {
            throw HelperError.invalid("value is too long")
        }
        guard element.settable else {
            throw HelperError(code: "NOT_SETTABLE", message: "the element does not accept text")
        }
        result = element.node.setValue(text)
    }
    var body: [String: Any] = [
        "op": operation, "app": app.json(),
        "before": ["revision": revision, "element": element.json()],
    ]
    switch result {
    case .refused(let reason):
        throw HelperError(
            code: "ACTION_REFUSED", message: "the application rejected the request",
            details: ["reason": reason])
    case .uncertain(let reason):
        body["outcome"] = "uncertain"
        body["detail"] = reason
    case .done:
        body["outcome"] = "done"
    }
    try? await Task.sleep(nanoseconds: settle)
    if operation == "set_value" {
        body["value_confirmed"] = element.node.value(maxLength: text.count + 1) == text
    }
    var after: [String: Any] = ["window_present": false]
    if let windows = try? desktop.windows(of: app), let again = try? sameWindow(windows, identity) {
        let second = Walker(limits: limits)
        after["window_present"] = true
        after["revision"] = second.run(root: again.node, rootFacts: again.facts)
        if let same = second.elements.first(where: {
            $0.path == path && $0.fingerprint == element.fingerprint
        }) {
            after["element"] = same.json()
        }
    }
    body["after"] = after
    return body
}

@MainActor
func chooseMenuItem(
    _ desktop: any Desktop, _ app: AppRecord, _ request: Request, settle: UInt64
) async throws -> [String: Any] {
    let titles = try request.strings("menu_path")
    guard (1...maxMenuDepth).contains(titles.count) else {
        throw HelperError.invalid("menu_path must name one to \(maxMenuDepth) items")
    }
    guard let bar = try desktop.menuBar(of: app) else {
        throw HelperError(code: "MENU_NOT_FOUND", message: "the application has no menu bar")
    }
    var level = bar.children(limit: 200).nodes
    var chosen: (any UINode)?
    for (depth, title) in titles.enumerated() {
        let matches = level.indices.filter { level[$0].facts().title == title }
        guard let index = matches.first else {
            throw HelperError(
                code: "MENU_ITEM_NOT_FOUND", message: "the menu has no item with that exact title",
                details: ["level": String(depth)])
        }
        guard matches.count == 1 else {
            throw HelperError(
                code: "AMBIGUOUS_MENU_ITEM", message: "more than one menu item has that title",
                details: ["level": String(depth)])
        }
        // The first menu is the system's: Log Out, Restart, Shut Down, Force Quit.
        guard depth > 0 || index > 0 else {
            throw HelperError(code: "SYSTEM_MENU", message: "SUAR never uses the Apple menu")
        }
        let item = level[index]
        guard item.facts().enabled else {
            throw HelperError(code: "ELEMENT_DISABLED", message: "the menu item is disabled")
        }
        let submenu = item.children(limit: 5).nodes.first
        if depth == titles.count - 1 {
            // Pressing an item that only opens a submenu chooses nothing.
            guard depth > 0, submenu == nil, item.actions().contains("AXPress") else {
                throw HelperError(code: "ACTION_UNSUPPORTED", message: "that is a menu, not a command")
            }
            chosen = item
        } else {
            guard let submenu else {
                throw HelperError(
                    code: "MENU_ITEM_NOT_FOUND", message: "that menu item has no submenu",
                    details: ["level": String(depth)])
            }
            level = submenu.children(limit: 500).nodes
        }
    }
    guard let chosen else {
        throw HelperError.invalid("menu_path is empty")
    }
    var body: [String: Any] = ["op": "menu", "app": app.json(), "menu_path": titles]
    switch chosen.press() {
    case .refused(let reason):
        throw HelperError(
            code: "ACTION_REFUSED", message: "the application rejected the request",
            details: ["reason": reason])
    case .uncertain(let reason):
        body["outcome"] = "uncertain"
        body["detail"] = reason
    case .done:
        body["outcome"] = "done"
    }
    try? await Task.sleep(nanoseconds: settle)
    if let windows = try? desktop.windows(of: app) {
        body["after"] = ["window_titles": windows.prefix(maxWindowsListed).map { $0.facts.title }]
    }
    return body
}

@MainActor
func captureCommand(_ desktop: any Desktop, _ request: Request) async throws -> [String: Any] {
    try desktop.requireSession()
    guard desktop.permissions().screenRecording else {
        throw permissionError("screen_recording")
    }
    let out = try request.string("out")
    guard out.hasPrefix("/") else {
        throw HelperError.invalid("out must be an absolute path")
    }
    let wanted = try request.object("target")
    let target: CaptureTarget
    switch try wanted.string("kind") {
    case "window":
        let app = try desktop.resolveApp(
            bundleID: try wanted.string("bundle_id"), pid: try wanted.optionalInt("pid"),
            startedMs: nil)
        try guardApp(app.bundleID, request, acting: false)
        target = .window(app: app, title: try wanted.optionalString("title"))
    case "display":
        target = .display(id: try wanted.optionalInt("display_id").map { UInt32(clamping: $0) })
    default:
        throw HelperError.invalid("target.kind must be window or display")
    }
    let exclude = protectedApps.union(try request.strings("protected"))
    let frame = try await desktop.capture(
        target, exclude: exclude,
        maxDimension: try request.int("max_dimension", default: 4096, in: 64...16384))
    try writePNG(frame.image, to: URL(fileURLWithPath: out))
    var body: [String: Any] = [
        "frame": [
            "path": out, "width": frame.width, "height": frame.height, "scale": frame.scale,
            "captured_utc": isoTimestamp(frame.capturedAt), "source": frame.source,
            "excluded": frame.excluded,
        ]
    ]
    if try request.bool("ocr", default: false) {
        body["ocr"] = try recognizeText(frame.image, languages: try request.strings("languages"))
    }
    return body
}

func ocrCommand(_ request: Request) throws -> [String: Any] {
    let image = try readImage(URL(fileURLWithPath: try request.string("image")))
    return try recognizeText(image, languages: try request.strings("languages"))
}
