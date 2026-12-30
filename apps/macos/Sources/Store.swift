import AppKit
import AVFoundation
import SwiftUI
import UserNotifications

struct TaskRow: Identifiable, Hashable {
    let id: String
    let state: String
    let objective: String
    let mode: String
    let follows: String?

    init(_ json: JSON) {
        id = json["task_id"].string ?? ""
        state = json["state"].string ?? "UNKNOWN"
        objective = json["objective"].string ?? ""
        mode = json["mode"].string ?? ""
        follows = json["follows"].string
    }

    static let terminal: Set<String> = ["SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"]
    var isFinished: Bool { Self.terminal.contains(state) }

    var label: String {
        switch state {
        case "QUEUED", "PLANNING": "Starting"
        case "RUNNING": "Working"
        case "VERIFYING": "Checking the result"
        case "WAITING_APPROVAL": "Needs your approval"
        case "WAITING_USER": "Has a question"
        case "INTERRUPTED", "RETRY_WAIT": "Resuming"
        case "SUCCEEDED": "Done"
        case "PARTIAL": "Partly done"
        case "FAILED": "Failed"
        case "CANCELLED": "Cancelled"
        default: state
        }
    }

    var symbol: String {
        switch state {
        case "SUCCEEDED": "checkmark.circle.fill"
        case "PARTIAL": "exclamationmark.circle.fill"
        case "FAILED": "xmark.circle.fill"
        case "CANCELLED": "minus.circle"
        case "WAITING_APPROVAL": "hand.raised.fill"
        case "WAITING_USER": "questionmark.circle.fill"
        default: "circle.dotted"
        }
    }

    var tint: Color {
        switch state {
        case "SUCCEEDED": .green
        case "FAILED": .red
        case "PARTIAL", "WAITING_APPROVAL", "WAITING_USER": .orange
        default: .secondary
        }
    }
}

struct Approval: Identifiable, Hashable {
    let raw: JSON
    var id: String { raw["approval_id"].string ?? "" }
    var taskID: String { raw["task_id"].string ?? "" }
    var preview: JSON { raw["preview"] }
    var summary: String { preview["summary"].string ?? "Approve this action" }

    /// Everything the supervisor bound to this approval, most decisive first. Only empty values are left out.
    var fields: [(name: String, value: String)] {
        guard case .object(let all) = preview else { return [] }
        let order = ["warning", "to", "phone", "argv", "script", "url", "method", "path", "source", "destination", "cwd", "content", "old", "new"]
        let rest = all.keys.filter { !order.contains($0) && !["summary", "reasons", "always"].contains($0) }.sorted()
        return (order + rest).compactMap { key in
            guard let value = all[key], value != .null, value != .int(0), value.text != "" else { return nil }
            if key == "argv" { return ("command", value.array.map { Self.quoted($0.text) }.joined(separator: " ")) }
            return (Self.names[key] ?? key.replacingOccurrences(of: "_", with: " "), value.text)
        }
    }

    var reasons: [String] { preview["reasons"].array.map { Self.explanations[$0.text] ?? $0.text } }

    private static let names = ["cwd": "in folder", "executable": "program", "outside_roots": "outside folder"]
    private static let explanations = [
        "EFFECT_IRREVERSIBLE": "This cannot be undone.",
        "EFFECT_EXTERNAL": "This reaches outside your Mac.",
        "EFFECT_UNKNOWN": "SUAR cannot tell what this will do.",
        "EFFECT_REVERSIBLE": "This folder is read-only for SUAR.",
        "OUTSIDE_SCOPE": "This touches files outside the folder.",
        "SENSITIVE_PATH": "This touches credentials or git settings.",
        "DEPENDENCY_CHANGE": "This changes the project's dependencies.",
        "GLOBAL_INSTALL": "This installs software for your whole account.",
        "HOST_OUTSIDE_SCOPE": "This site is not on the allowed list.",
        "SEARCH_LEAVES_ALLOWED_HOSTS": "The search words go to search services outside the allowed sites.",
        "OPENS_YOUR_BROWSER": "It opens a page in your browser and sends the song name to YouTube.",
        "LEAVES_SANDBOX": "This starts something outside SUAR's sandbox. SUAR cannot limit or stop it.",
        "CHOSEN_AFTER_READING_CONTENT": "SUAR chose this after reading files, output or web pages. Check it is what you asked for.",
    ]

    /// Shell quoting, so spaces inside one argument cannot pass for two arguments.
    private static func quoted(_ text: String) -> String {
        let safe = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_@%+=:,./-")
        if !text.isEmpty, text.unicodeScalars.allSatisfy(safe.contains) { return text }
        return "'" + text.replacingOccurrences(of: "'", with: "'\\''") + "'"
    }
}

struct ScopeRow: Identifiable, Hashable {
    let id: String
    let roots: [String]
    let canWrite: Bool
    let online: Bool

    init?(_ json: JSON) {
        guard let id = json["scope_id"].string, json["revoked_utc"] == .null else { return nil }
        self.id = id
        roots = json["roots"].array.compactMap(\.string)
        canWrite = json["effects"].array.contains(.string("REVERSIBLE"))
        online = json["network"]["enabled"].bool
    }

    var title: String {
        id == "scope-status" ? "No folder" : roots.isEmpty ? id : roots.map { ($0 as NSString).lastPathComponent }.joined(separator: ", ")
    }
}

@MainActor @Observable
final class Store {
    enum Link: Equatable { case connecting, online, offline(String) }

    private(set) var link: Link = .connecting
    private(set) var state = ""
    private(set) var diagnostic: String?
    private(set) var held = false
    private(set) var tasks: [TaskRow] = []
    private(set) var approvals: [Approval] = []
    private(set) var scopes: [ScopeRow] = []
    private(set) var detail: JSON = .null
    private(set) var report: JSON = .null
    // Activity area (Features.swift, Activity.swift).
    private(set) var features: JSON = .null
    private(set) var session: JSON = .null
    private(set) var openingMicrophone = false
    private(set) var schedules: [ScheduleRow] = []
    private(set) var suggested: [MemoryRow] = []
    private(set) var memories: [MemoryRow] = []
    private(set) var moreSuggested = false
    private(set) var moreMemories = false
    private(set) var skills: [SkillRow] = []
    private(set) var lessons: [JSON] = []
    private(set) var health: JSON = .null
    private(set) var checkingHealth = false
    var showActivity = false
    var sidebar = true
    /// Steps the owner has opened, by turn and step number.
    var expanded: Set<String> = []
    /// Changes whenever the message box should take the keyboard.
    private(set) var focusRequest = 0
    var showSteps = true
    /// The latest turn of the chat on screen, and that chat from its first turn.
    private(set) var head: String? { didSet { UserDefaults.standard.set(head, forKey: "chat") } }
    private(set) var thread: [JSON] = []
    private var voiceTask: String?
    var showArchived = false
    var deleting: TaskRow?
    var tab = ActivityTab.schedules
    var removal: Removal?
    var heard = ""
    var notice: String?
    private var stopRequested = false
    private var watchingVoice = false
    var selected: String? { didSet { if selected != oldValue { report = .null; detail = .null; refresh() } } }
    var problem: String?
    var draft = ""
    // View state lives here because @State is a macro whose plugin ships only with full Xcode.
    var confirmStop = false
    var adding = false
    var grantWrite = false
    var grantNetwork = false
    var reply = ""
    var mode = "thinking"
    var scope: String {
        didSet { UserDefaults.standard.set(scope, forKey: "scope") }
    }
    private(set) var speaking = false
    var notify: Bool { didSet { UserDefaults.standard.set(notify, forKey: "notify") } }

    private var wire: Wire?
    private var refreshing = false
    private var again = false
    private var announced: [String: String] = [:]
    private let voice = AVSpeechSynthesizer()
    private let voiceDelegate = VoiceDelegate()

    init() {
        scope = UserDefaults.standard.string(forKey: "scope") ?? "scope-status"
        notify = UserDefaults.standard.bool(forKey: "notify")
        head = UserDefaults.standard.string(forKey: "chat")
        voice.delegate = voiceDelegate
        voiceDelegate.finished = { [weak self] in self?.speaking = false }
    }

    var attention: Bool { !approvals.isEmpty || tasks.contains { $0.state == "WAITING_USER" } }
    var working: Bool { tasks.contains { !$0.isFinished && !$0.state.hasPrefix("WAITING") } }
    var listening: Bool { (session["state"].string ?? "OFF") != "OFF" }

    // MARK: Connection

    func run() async {
        while !Task.isCancelled {
            do {
                let wire = try await Wire.connect()
                self.wire = wire
                let status = try await wire.call("system.status")
                if status["diagnostic"].string == nil {
                    _ = try await wire.call("events.subscribe", ["after_seq": .int(status["cursor"].int ?? 0)])
                }
                link = .online
                await load()
                for await _ in wire.events { refresh() }
                self.wire = nil
                link = .offline("SUAR stopped.")
            } catch {
                wire = nil
                link = .offline(error.localizedDescription)
            }
            tasks = []; approvals = []; thread = []
            features = .null; session = .null; health = .null; removal = nil
            schedules = []; suggested = []; memories = []; skills = []
            try? await Task.sleep(for: .seconds(3))
        }
    }

    func refresh() {
        guard !refreshing else { again = true; return }
        refreshing = true
        Task {
            repeat { again = false; await load() } while again
            refreshing = false
        }
    }

    private func load() async {
        guard let wire else { return }
        do {
            let status = try await wire.call("system.status")
            state = status["state"].string ?? ""
            diagnostic = status["diagnostic"].string
            held = !status["dispatch_enabled"].bool
            guard diagnostic == nil else { return }
            features = status["features"]
            // First, so that a failure further down never hides an open microphone. Its own failure
            // is reported without hiding the approvals below.
            if features["voice"] != .null {
                do { hear(try await wire.call("voice.status")) } catch { problem = error.localizedDescription }
            }
            let list = try await wire.call("task.list", ["newest_first": .bool(true), "limit": .int(100), "archived": .bool(showArchived)])
            let rows = list["tasks"].array.map(TaskRow.init)
            announce(rows)
            tasks = rows
            approvals = try await wire.call("approval.list")["approvals"].array.map(Approval.init)
            // A folder added again replaces its older permission in the picker.
            var newest: [String: ScopeRow] = [:]
            var order: [String] = []
            for row in try await wire.call("scope.list")["scopes"].array.compactMap(ScopeRow.init) {
                let kind = "\(row.title) \(row.canWrite) \(row.online)"
                if newest[kind] == nil { order.append(kind) }
                newest[kind] = row
            }
            scopes = order.compactMap { newest[$0] }
            if !scopes.contains(where: { $0.id == scope }) { scope = scopes.first?.id ?? "scope-status" }
            try await loadThread(wire)
            if let selected {
                detail = try await wire.call("task.get", ["task_id": .string(selected)])
                report = detail["report_available"].bool
                    ? try await wire.call("task.report", ["task_id": .string(selected)]) : .null
            }
            // Last, so that a failing feature never hides tasks or approvals.
            if showActivity { try await loadActivity(wire) }
        } catch let error as WireError where error.code == "OFFLINE" {
            return
        } catch {
            problem = error.localizedDescription
        }
    }

    private func loadThread(_ wire: Wire) async throws {
        guard let shown = head else { thread = []; return }
        do {
            let turns = try await wire.call("task.thread", ["task_id": .string(shown)])["turns"].array
            if head == shown { thread = turns }
        } catch let error as WireError where error.code == "NOT_FOUND" {
            if head == shown { head = nil; thread = [] }
        }
    }

    // MARK: Chat

    func openChat(_ task: String?) {
        if head != task { thread = [] }
        head = task
        focusRequest += 1
        selected = nil
        showActivity = false
        if listening { send("voice.follow", ["task_id": task.map(JSON.string) ?? .null]) }
        refresh()
    }

    /// The question the latest turn is waiting on, unless it is about an action of unknown outcome.
    var openQuestion: String? {
        guard let text = thread.last?["question"].string, !text.contains("suar resolve ") else { return nil }
        return head
    }

    /// The newest turn of every conversation: the ones no other listed task follows.
    var chats: [TaskRow] {
        let continued = Set(tasks.compactMap(\.follows))
        return tasks.filter { !continued.contains($0.id) }
    }

    /// Runs the same step on every turn of the conversation that ends at `task`.
    private func withChat(_ task: String, _ body: @escaping ([JSON]) -> Void) {
        send("task.thread", ["task_id": .string(task)]) { result in
            body(result["turns"].array.map { $0["task_id"] })
        }
    }

    private func loadActivity(_ wire: Wire) async throws {
        if features["schedule"] != .null {
            schedules = try await wire.call("schedule.list")["schedules"].array.map(ScheduleRow.init)
        }
        if features["memory"] != .null {
            let waiting = try await wire.call("memory.list", ["state": .string("suggested")])
            suggested = waiting["memories"].array.map(MemoryRow.init)
            moreSuggested = waiting["next_before"] != .null
            let kept = try await wire.call("memory.list", ["state": .string("active")])
            memories = kept["memories"].array.map(MemoryRow.init)
            moreMemories = kept["next_before"] != .null
        }
        lessons = try await wire.call("lesson.list")["lessons"].array
        if features["skills"] != .null {
            skills = try await wire.call("skill.list")["skills"].array.map(SkillRow.init)
        }
    }

    // MARK: Activity

    func openActivity(_ tab: ActivityTab? = nil) {
        if let tab { self.tab = tab }
        selected = nil
        showActivity = true
        refresh()
        checkHealth()
    }

    /// The doctor can take a while, so it has a connection of its own and holds nothing else up.
    func checkHealth() {
        guard !checkingHealth else { return }
        checkingHealth = true
        Task {
            do { health = try await Wire.once("system.doctor") } catch { problem = error.localizedDescription }
            checkingHealth = false
        }
    }

    /// Only ever called from the Start listening button. The supervisor answers one request at a time
    /// per connection and opening the microphone can take long, so Stop must not wait behind it.
    func startListening() {
        guard !openingMicrophone else { return }
        openingMicrophone = true
        stopRequested = false
        Task {
            do {
                var params: [String: JSON] = [
                    "consent": .bool(true), "scope_id": .string(scope),
                    "mode": .string(mode), "speak": .bool(true),
                ]
                if let head { params["follows"] = .string(head) }
                voiceTask = head
                _ = try await Wire.once("voice.start", params)
                problem = nil
                // A Stop that arrived before the session existed had nothing to end.
                if stopRequested { stopListening() }
            } catch {
                problem = error.localizedDescription
            }
            openingMicrophone = false
            refresh()
        }
    }

    func stopListening() {
        stopRequested = openingMicrophone
        send("voice.stop", [:])
    }

    func stopTalking() { send("voice.barge_in", [:]) }
    func discardHeard() { send("voice.discard", [:]) }
    func sendHeard() {
        let unchanged = heard == session["held_transcript"].string
        send("voice.confirm", unchanged ? [:] : ["text": .string(heard)])
    }

    /// Words heard so far change without an event, so an open session is also read every second.
    private func hear(_ status: JSON) {
        let held = status["held_transcript"].string
        if held != session["held_transcript"].string { heard = held ?? "" }
        session = status
        // A spoken request becomes the next turn of the chat on screen.
        if let spoken = status["last_task"].string, spoken != voiceTask {
            voiceTask = spoken
            head = spoken
            refresh()
        }
        guard listening, !watchingVoice else { return }
        watchingVoice = true
        Task {
            while listening, let wire {
                try? await Task.sleep(for: .seconds(1))
                guard let next = try? await wire.call("voice.status") else { break }
                hear(next)
            }
            watchingVoice = false
        }
    }

    func forget(_ lesson: String) { send("lesson.delete", ["lesson_id": .string(lesson)]) }
    func pause(_ schedule: String) { send("schedule.pause", ["schedule": .string(schedule)]) }
    func resume(_ schedule: String) { send("schedule.resume", ["schedule": .string(schedule)]) }
    func confirm(_ memory: String) { send("memory.confirm", ["memory_id": .string(memory)]) }

    /// Runs a removal the owner has just confirmed, and repeats what the supervisor says is left over.
    func remove(_ removal: Removal) {
        send(removal.method, removal.params) { [weak self] result in
            if removal.method == "memory.delete" {
                let older = result["older_copies"]
                let kept = !older["holding"].array.isEmpty || !older["unreadable"].array.isEmpty
                if kept || !result["log_emptied"].bool { self?.notice = result["note"].string }
            } else if removal.method == "skill.revoke" {
                self?.notice = "Revoked. Running processes stopped: \(result["stopped_processes"].text)."
                    + " Recorded uses: \(result["uses"].array.count)."
            }
        }
    }

    /// The app is the listening indicator, so it closes the microphone before it goes away.
    func quit() {
        Task {
            if listening || openingMicrophone { _ = try? await wire?.call("voice.stop") }
            NSApp.terminate(nil)
        }
    }

    // MARK: Commands

    private func send(_ method: String, _ params: [String: JSON], then: ((JSON) -> Void)? = nil, failed: (() -> Void)? = nil) {
        Task {
            do {
                guard let wire else { throw WireError.offline }
                let result = try await wire.call(method, params)
                problem = nil
                then?(result)
            } catch {
                problem = error.localizedDescription
                failed?()
            }
            refresh()
        }
    }

    /// Sends the typed message as the next turn, or as the answer to an open question.
    func submit() {
        let text = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        if let task = openQuestion {
            draft = ""
            return answer(task, text)
        }
        var params: [String: JSON] = [
            "client_key": .string(UUID().uuidString), "objective": .string(text),
            "mode": .string(mode), "scope_id": .string(scope), "chat": .bool(true),
        ]
        if let head { params["follows"] = .string(head) }
        draft = ""
        // Only what you type is learned from, never a voice transcript or a reply.
        send("lesson.learn", ["text": .string(text)]) { [weak self] result in
            if let learned = result["learned"].string { self?.notice = "Noted for next time: “\(learned)”. Delete it under Memory." }
        }
        send("task.submit", params) { [weak self] result in
            self?.openChat(result["task_id"].string)
        } failed: { [weak self] in
            self?.draft = text
        }
    }

    /// Sends back exactly the hash and nonce that were on screen, so a changed action is refused.
    func respond(_ approval: Approval, allow: Bool, always: Bool = false) {
        send("approval.respond", [
            "approval_id": .string(approval.id), "decision": .string(allow ? "ALLOW" : "DENY"),
            "always": .bool(always),
            "nonce": approval.raw["nonce"], "action_hash": approval.raw["action_hash"],
        ])
    }

    func toggleArchived() {
        showArchived.toggle()
        refresh()
    }

    func archive(_ task: TaskRow, _ archived: Bool) {
        withChat(task.id) { [weak self] ids in
            for id in ids { self?.send("task.archive", ["task_id": id, "archived": .bool(archived)]) }
        }
    }

    /// Asks what would be removed, then removes exactly that.
    func delete(_ task: TaskRow) {
        withChat(task.id) { [weak self] ids in
            let selector = JSON.object(["tasks": .array(ids)])
            self?.send("privacy.plan", ["selector": selector]) { plan in
                self?.send("privacy.purge", ["selector": selector, "token": plan["token"]])
            }
        }
    }

    func cancel(_ task: String) { send("task.cancel", ["task_id": .string(task)]) }
    func answer(_ task: String, _ text: String) { send("task.answer", ["task_id": .string(task), "text": .string(text)]) }
    func resolve(_ action: String, performed: Bool) {
        send("action.resolve", ["action_id": .string(action), "performed": .bool(performed)])
    }
    func retry(_ task: String) {
        send("task.retry", ["task_id": .string(task), "client_key": .string(UUID().uuidString)]) { [weak self] in
            self?.openChat($0["task_id"].string)
        }
    }
    func revoke(_ scope: String) { send("scope.revoke", ["scope_id": .string(scope)]) }
    func releaseHold() { send("system.release_hold", [:]) }
    func stopEverything() { send("system.stop", [:]) }

    func grant(folder: URL, write: Bool, network: Bool) {
        let reads: [JSON] = ["system.status", "files.list", "files.read", "shell.exec"].map(JSON.string)
        let writes: [JSON] = ["files.write", "files.patch", "files.move", "files.trash", "shell.script"].map(JSON.string)
        let math: [JSON] = ["math.calculate", "apps.installed", "apps.open", "whatsapp.draft", "contacts.find", "whatsapp.send"].map(JSON.string)
        let web: [JSON] = ["web.search", "web.fetch", "music.play"].map(JSON.string)
        let stem = folder.lastPathComponent.unicodeScalars
            .map { CharacterSet.alphanumerics.contains($0) && $0.isASCII ? String($0) : "-" }.joined().prefix(40)
        let id = "\(stem.first?.isLetter == true ? "" : "f")\(stem)-\(UUID().uuidString.prefix(6).lowercased())"
        send("scope.create", ["scope": .object([
            "scope_id": .string(id), "roots": .array([.string(folder.path)]),
            "effects": .array(write ? [.string("READ"), .string("REVERSIBLE")] : [.string("READ")]),
            "capabilities": .array(reads + math + (write ? writes : []) + (network ? web : [])),
            "network": .object(["enabled": .bool(network)]),
        ])]) { [weak self] _ in self?.scope = id }
    }

    func startService() {
        guard let root = Bundle.main.object(forInfoDictionaryKey: "SUARProject") as? String else { return }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: root + "/.venv/bin/suar")
        process.arguments = ["service", "start"]
        do {
            try process.run()
            link = .connecting
        } catch {
            problem = "Could not start SUAR from \(root)."
        }
    }

    func artifact(_ id: String, named name: String) {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = name
        guard panel.runModal() == .OK, let target = panel.url else { return }
        Task {
            do {
                guard let wire else { throw WireError.offline }
                var data = Data(), size = 1
                while data.count < size {
                    let part = try await wire.call("artifact.open", ["artifact_id": .string(id), "offset": .int(data.count)])
                    size = part["size"].int ?? 0
                    guard let bytes = Data(base64Encoded: part["base64"].string ?? ""), !bytes.isEmpty else { break }
                    data.append(bytes)
                }
                try data.write(to: target, options: .atomic)
            } catch {
                problem = error.localizedDescription
            }
        }
    }

    /// Used by the self-test to draw the listening screens without opening a microphone.
    func preview(session: JSON, health: JSON) {
        self.health = health
        self.session = session
        heard = session["held_transcript"].string ?? ""
    }

    /// Used by the self-test to draw a conversation without running one.
    func preview(thread: [JSON]) {
        self.thread = thread
        selected = nil
        showActivity = false
    }

    // MARK: Speech and notifications

    func toggleSpeech(_ text: String) {
        if speaking { voice.stopSpeaking(at: .immediate); speaking = false; return }
        voice.speak(AVSpeechUtterance(string: text))
        speaking = true
    }

    /// macOS asks for permission only when the owner turns this on.
    func setNotifications(_ on: Bool) {
        guard on else { notify = false; return }
        Task {
            let allowed = (try? await UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound])) ?? false
            notify = allowed
            if !allowed { problem = "Notifications are off for SUAR in System Settings." }
        }
    }

    /// State only. The objective and result stay inside the app (B39).
    private func announce(_ rows: [TaskRow]) {
        let first = announced.isEmpty
        for row in rows where announced[row.id] != row.state {
            announced[row.id] = row.state
            guard notify, !first, row.isFinished || row.state.hasPrefix("WAITING") else { continue }
            let content = UNMutableNotificationContent()
            content.title = "SUAR"
            content.body = "A task: \(row.label.lowercased())."
            content.userInfo = ["task": row.id]
            UNUserNotificationCenter.current().add(UNNotificationRequest(identifier: row.id, content: content, trigger: nil))
        }
    }
}

final class VoiceDelegate: NSObject, AVSpeechSynthesizerDelegate {
    @MainActor var finished: (() -> Void)?
    nonisolated func speechSynthesizer(_ s: AVSpeechSynthesizer, didFinish u: AVSpeechUtterance) {
        Task { @MainActor in self.finished?() }
    }
}
