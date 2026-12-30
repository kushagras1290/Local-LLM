import AppKit
import SwiftUI

/// `SUAR --self-test DIR`: talks to the real supervisor and renders the screens to PNG files.
@MainActor
enum SelfTest {
    static func run() async -> Never {
        let directory = URL(fileURLWithPath: CommandLine.arguments.last ?? ".")
        let store = Store()
        let loop = Task { await store.run() }
        for _ in 0..<50 where store.link != .online { try? await Task.sleep(for: .milliseconds(100)) }
        guard store.link == .online else { print("FAIL offline"); exit(1) }
        try? await Task.sleep(for: .milliseconds(500))
        render(store, "home", directory)
        if let task = store.approvals.first?.taskID ?? store.tasks.first?.id {
            store.selected = task
            try? await Task.sleep(for: .milliseconds(700))
            render(store, "task", directory)
        }
        if let latest = store.chats.first {
            store.openChat(latest.id)
            try? await Task.sleep(for: .milliseconds(900))
            render(store, "chat", directory)
        }
        print("OK turns=\(store.thread.count) tasks=\(store.tasks.count) approvals=\(store.approvals.count) scopes=\(store.scopes.count) state=\(store.state)")
        await activity(store, directory)
        if CommandLine.arguments.contains("--deny-first"), let approval = store.approvals.first {
            store.respond(approval, allow: false)
            try? await Task.sleep(for: .seconds(1))
            print("DENIED approvals=\(store.approvals.count) problem=\(store.problem ?? "none")")
        }
        loop.cancel()
        exit(0)
    }

    private static func activity(_ store: Store, _ directory: URL) async {
        store.openActivity()
        for _ in 0..<600 where store.health == .null { try? await Task.sleep(for: .milliseconds(100)) }
        try? await Task.sleep(for: .milliseconds(500))
        for tab in ActivityTab.allCases {
            store.tab = tab
            render(store, "activity-\(tab.rawValue.lowercased())", directory)
        }
        let checks = store.health["checks"].array.count
        print("ACTIVITY checks=\(checks) healthy=\(store.health["healthy"].text) schedules=\(store.schedules.count)"
              + " suggested=\(store.suggested.count) memories=\(store.memories.count) skills=\(store.skills.count)"
              + " voice=\(store.session["state"].text) problem=\(store.problem ?? "none")")
        if CommandLine.arguments.contains("--exercise") { await exercise(store, directory) }
        // Layout only: these states are made up here. No voice session is started.
        store.preview(thread: [.object([
            "task_id": .string("t-preview-1"), "state": .string("SUCCEEDED"),
            "objective": .string("What is in notes.txt?"), "reply": .string("It lists three things to buy: milk, rice and tea."),
            "steps": .array([.object([
                "step": .int(1), "tool": .string("files.read"), "state": .string("SUCCEEDED"),
                "args": .object(["path": .string("/Users/me/demo/notes.txt")]),
                "plan": .string("The owner asks about a file in the folder, so read it first."),
                "result": .string("{\"text\": \"milk, rice, tea\"}"),
            ])]),
        ]), .object([
            "task_id": .string("t-preview-2"), "state": .string("RUNNING"),
            "objective": .string("Add bread to it"), "steps": .array([]),
        ])])
        store.showActivity = false
        render(store, "preview-chat", directory)
        store.openActivity(.schedules)
        let problems = (1...5).map { number in
            JSON.object(["check": .string("preview_check_\(number)"), "status": .string("PROBLEM"),
                         "detail": .string("A made-up problem, long enough to wrap onto a second line of the window.")])
        }
        store.preview(session: .object([
            "state": .string("CONFIRMING"), "microphone": .string("OPEN"), "device": .string("Preview device"),
            "scope_id": .string(store.scope), "mode": .string("instant"), "speak": .bool(false),
            "partial": .string(""), "held_transcript": .string("List the files that changed today."),
        ]), health: .object(["healthy": .bool(false), "checks": .array(problems)]))
        render(store, "preview-listening", directory)
        store.showActivity = false
        render(store, "preview-listening-home", directory)
    }

    /// Sends every Activity command to a throwaway supervisor, to prove the parameters are accepted.
    private static func exercise(_ store: Store, _ directory: URL) async {
        guard ProcessInfo.processInfo.environment["SUAR_HOME"] != nil else {
            print("FAIL --exercise changes data and needs SUAR_HOME")
            exit(1)
        }
        func report(_ step: String) async {
            try? await Task.sleep(for: .seconds(1))
            print("\(step): problem=\(store.problem ?? "none") notice=\(store.notice ?? "none") schedules="
                  + store.schedules.map(\.status).joined(separator: ",")
                  + " suggested=\(store.suggested.count) memories=\(store.memories.count) skills="
                  + store.skills.map(\.state).joined(separator: ","))
            store.problem = nil
        }
        if let schedule = store.schedules.first {
            store.pause(schedule.id)
            await report("PAUSE")
            store.tab = .schedules
            render(store, "paused", directory)
            store.resume(schedule.id)
            await report("RESUME")
            store.remove(schedule.removal)
            await report("DELETE SCHEDULE")
        }
        if let memory = store.suggested.first {
            store.confirm(memory.id)
            await report("CONFIRM MEMORY")
        }
        if let memory = store.memories.first {
            store.remove(memory.removal)
            await report("DELETE MEMORY")
        }
        if let skill = store.skills.first(where: { $0.state != "REVOKED" }) {
            store.remove(skill.removal)
            await report("REVOKE SKILL")
            store.tab = .skills
            render(store, "revoked", directory)
        }
        // With no session these change nothing; the answers show the requests are understood.
        store.stopListening()
        await report("VOICE STOP")
        store.stopTalking()
        await report("VOICE BARGE IN")
        store.discardHeard()
        await report("VOICE DISCARD")
        store.heard = "corrected"
        store.sendHeard()
        await report("VOICE CONFIRM")
        store.notice = nil
    }

    private static func render(_ store: Store, _ name: String, _ directory: URL) {
        for (suffix, look) in [("light", NSAppearance.Name.aqua), ("dark", .darkAqua)] {
            let view = NSHostingView(rootView: RootView(store: store))
            let window = NSWindow(contentRect: .init(x: 0, y: 0, width: 960, height: 680), styleMask: [.borderless], backing: .buffered, defer: false)
            window.appearance = NSAppearance(named: look)
            window.contentView = view
            view.layoutSubtreeIfNeeded()
            RunLoop.main.run(until: .now + 0.2)
            guard let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { continue }
            view.cacheDisplay(in: view.bounds, to: bitmap)
            try? bitmap.representation(using: .png, properties: [:])?
                .write(to: directory.appendingPathComponent("\(name)-\(suffix).png"))
        }
    }
}
