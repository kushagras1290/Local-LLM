import SwiftUI

struct RootView: View {
    @Bindable var store: Store

    var body: some View {
        HStack(spacing: 0) {
            if store.sidebar {
                Sidebar(store: store)
                Divider()
            }
            VStack(spacing: 0) {
                TopBar(store: store)
                if store.listening || store.openingMicrophone {
                    VoiceBanner(store: store)
                }
                content.frame(maxWidth: .infinity, maxHeight: .infinity)
                if let problem = store.problem {
                    banner(problem, symbol: "exclamationmark.triangle") { store.problem = nil }
                }
                if let notice = store.notice {
                    banner(notice, symbol: "info.circle") { store.notice = nil }
                }
            }
        }
        .frame(minWidth: 640, maxWidth: .infinity, minHeight: 520, maxHeight: .infinity)
        .background(Color(nsColor: .windowBackgroundColor))
        .confirmationDialog("Stop everything?", isPresented: $store.confirmStop) {
            Button("Stop everything", role: .destructive) { store.stopEverything() }
        } message: {
            Text("Every open task is cancelled and SUAR exits. Finished work is not undone.")
        }
        .confirmationDialog("Delete this chat?", isPresented: Binding(
            get: { store.deleting != nil }, set: { if !$0 { store.deleting = nil } }
        ), presenting: store.deleting) { task in
            Button("Delete", role: .destructive) { store.delete(task) }
        } message: { task in
            Text(verbatim: "The chat ending with “\(task.objective)” and its record are removed for good. Backups made earlier keep a copy.")
        }
    }

    @ViewBuilder private var content: some View {
        switch store.link {
        case .offline(let why): Offline(store: store, why: why)
        case .connecting: ProgressView("Connecting")
        case .online:
            if let reason = store.diagnostic {
                ContentUnavailableView("SUAR needs attention", systemImage: "stethoscope", description: Text(reason))
            } else if store.selected != nil {
                TaskDetail(store: store)
            } else if store.showActivity {
                Activity(store: store)
            } else {
                Chat(store: store)
            }
        }
    }

    private func banner(_ text: String, symbol: String, dismiss: @escaping () -> Void) -> some View {
        HStack(alignment: .firstTextBaseline) {
            Label(text, systemImage: symbol).font(.callout)
            Spacer()
            Button("Dismiss", action: dismiss).buttonStyle(.link)
        }
        .padding(10).background(.quaternary.opacity(0.5))
    }
}

struct TopBar: View {
    @Bindable var store: Store

    var body: some View {
        HStack(spacing: 8) {
            Button("Show or hide the sidebar", systemImage: "sidebar.left") { store.sidebar.toggle() }
                .buttonStyle(IconButton()).keyboardShortcut("s", modifiers: [.command, .shift])
            if !store.sidebar {
                Button("New chat", systemImage: "square.and.pencil") { store.openChat(nil) }.buttonStyle(IconButton())
            }
            Text(store.showActivity && store.selected == nil ? store.tab.rawValue : "SUAR").font(.headline)
            Text(status).font(.callout).foregroundStyle(.secondary)
            Spacer()
        }
        .padding(.horizontal, 10).padding(.vertical, 6)
    }

    private var status: String {
        guard store.link == .online else { return "" }
        if store.held { return "On hold" }
        if store.attention { return "Waiting for you" }
        return store.working ? "Working" : "Ready"
    }
}

/// Icon buttons with a hit area the size you would expect, not just the glyph.
struct IconButton: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label.labelStyle(.iconOnly).font(.system(size: 15))
            .frame(width: 30, height: 28).contentShape(.rect)
            .background(configuration.isPressed ? Color.primary.opacity(0.12) : .clear, in: .rect(cornerRadius: 6))
    }
}

struct SidebarRow: View {
    let title: String
    let symbol: String
    var selected = false
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 8) {
                Image(systemName: symbol).frame(width: 18)
                Text(verbatim: title).lineLimit(1)
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 8).padding(.vertical, 6).contentShape(.rect)
            .background(selected ? Color.primary.opacity(0.1) : .clear, in: .rect(cornerRadius: 8))
        }
        .buttonStyle(.plain)
    }
}

/// New chat, past chats, and the other areas of the app.
struct Sidebar: View {
    @Bindable var store: Store

    private var chatting: Bool { !store.showActivity && store.selected == nil }

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            SidebarRow(title: "New chat", symbol: "square.and.pencil") { store.openChat(nil) }
                .keyboardShortcut("n", modifiers: .command)
            Text(store.showArchived ? "Archived" : "Chats").font(.caption).foregroundStyle(.secondary)
                .padding(.horizontal, 8).padding(.top, 10)
            ScrollView {
                VStack(spacing: 2) {
                    ForEach(store.chats) { task in
                        HStack(spacing: 2) {
                            SidebarRow(title: task.objective, symbol: task.isFinished ? "bubble.left" : task.symbol,
                                       selected: chatting && store.thread.contains { $0["task_id"].string == task.id }) {
                                store.openChat(task.id)
                            }
                            Menu { TaskActions(store: store, task: task) } label: {
                                Image(systemName: "ellipsis").frame(width: 24, height: 24).contentShape(.rect)
                            }
                            .menuStyle(.button).buttonStyle(.borderless).menuIndicator(.hidden).fixedSize()
                            .accessibilityLabel("Archive or delete")
                        }
                        .contextMenu { TaskActions(store: store, task: task) }
                    }
                }
            }
            SidebarRow(title: store.showArchived ? "Back to chats" : "Archived chats", symbol: "archivebox") { store.toggleArchived() }
            Divider().padding(.vertical, 4)
            ForEach(ActivityTab.allCases, id: \.self) { tab in
                SidebarRow(title: tab == .memory && waiting > 0 ? "\(tab.rawValue) (\(waiting))" : tab.rawValue,
                           symbol: tab == .schedules ? "calendar" : tab == .memory ? "brain" : "wand.and.stars",
                           selected: store.showActivity && store.tab == tab) { store.openActivity(tab) }
            }
            Menu {
                Toggle("Show plans and tools", isOn: $store.showSteps)
                Toggle("Notify me", isOn: Binding(get: { store.notify }, set: { store.setNotifications($0) }))
                if store.held { Button("Resume held work") { store.releaseHold() } }
                Divider()
                Button("Stop everything…", role: .destructive) { store.confirmStop = true }.disabled(store.link != .online)
                Button("Quit this app") { store.quit() }
            } label: {
                Label("Settings", systemImage: "gearshape")
            }
            .menuStyle(.borderlessButton).padding(.horizontal, 8).padding(.top, 4)
        }
        .padding(8).frame(width: 220).frame(maxHeight: .infinity)
        .background(Color(nsColor: .underPageBackgroundColor).opacity(0.5))
    }

    private var waiting: Int { store.features["memory"]["awaiting_confirmation"].int ?? 0 }
}

struct Offline: View {
    let store: Store
    let why: String
    var body: some View {
        ContentUnavailableView {
            Label("SUAR is off", systemImage: "moon.zzz")
        } description: { Text(why) } actions: {
            Button("Start SUAR") { store.startService() }.buttonStyle(.borderedProminent)
        }
    }
}

struct TaskActions: View {
    let store: Store
    let task: TaskRow

    var body: some View {
        Button(store.showArchived ? "Unarchive" : "Archive") { store.archive(task, !store.showArchived) }
        Button("Delete…", role: .destructive) { store.deleting = task }
    }
}

struct AddFolder: View {
    @Bindable var store: Store

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Let SUAR use a folder").font(.headline)
            Toggle("Edit files without asking", isOn: $store.grantWrite)
            Toggle("Search and read the web", isOn: $store.grantNetwork)
            Text("It asks before deleting, sending, installing or leaving the folder. After reading something, it asks before every change.")
                .font(.caption).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
            Button("Choose folder…") {
                store.adding = false
                let panel = NSOpenPanel()
                panel.canChooseDirectories = true
                panel.canChooseFiles = false
                panel.prompt = "Allow"
                NSApp.activate()
                if panel.runModal() == .OK, let url = panel.url { store.grant(folder: url, write: store.grantWrite, network: store.grantNetwork) }
            }
            .buttonStyle(.borderedProminent)
        }
        .padding(14).frame(width: 280)
    }
}

struct ApprovalCard: View {
    let store: Store
    let approval: Approval

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Label(approval.summary, systemImage: "hand.raised.fill").font(.headline)
            ForEach(approval.reasons, id: \.self) { Text(verbatim: $0).fixedSize(horizontal: false, vertical: true) }
            Grid(alignment: .topLeading, horizontalSpacing: 10, verticalSpacing: 4) {
                ForEach(approval.fields, id: \.name) { field in
                    GridRow {
                        Text(field.name).foregroundStyle(.secondary)
                        Text(verbatim: field.value).textSelection(.enabled)
                            .font(["command", "path", "in folder", "content", "url", "script", "old", "new"].contains(field.name) ? .callout.monospaced() : .callout)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
            }
            .font(.callout)
            HStack {
                Button("Deny") { store.respond(approval, allow: false) }
                Spacer()
                if approval.preview["always"] == .bool(true) {
                    Button("Always allow") { store.respond(approval, allow: true, always: true) }
                        .help("Stop asking for this kind of change in this folder. Undo with: suar always --forget")
                }
                Button("Allow once") { store.respond(approval, allow: true) }.buttonStyle(.borderedProminent)
            }
        }
        .padding(12)
        .background(.orange.opacity(0.1), in: .rect(cornerRadius: 8))
        .accessibilityElement(children: .contain)
    }
}

struct TaskDetail: View {
    @Bindable var store: Store

    private var row: TaskRow { TaskRow(store.detail) }
    private var uncertain: JSON? {
        store.report["actions"].array.first { $0["state"].string == "UNKNOWN" }
    }

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 14) {
                if store.detail == .null {
                    ProgressView().frame(maxWidth: .infinity)
                } else {
                    Button("Back to chat") { store.selected = nil }.buttonStyle(.link)
                    Text(verbatim: row.objective).font(.title3).textSelection(.enabled)
                    Label(row.label, systemImage: row.symbol).foregroundStyle(row.tint)
                    ForEach(store.approvals.filter { $0.taskID == row.id }) { ApprovalCard(store: store, approval: $0) }
                    question
                    if store.report != .null { reportBody } else if !row.isFinished {
                        Button("Cancel task") { store.cancel(row.id) }
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading).padding(14)
        }
    }

    @ViewBuilder private var question: some View {
        if let text = store.detail["question"].string {
            let action = text.contains("suar resolve ")
                ? text.components(separatedBy: "suar resolve ").last?.components(separatedBy: " ").first : nil
            VStack(alignment: .leading, spacing: 8) {
                Text(verbatim: action == nil ? text : text.components(separatedBy: ", then run:").first ?? text)
                if let action {
                    HStack {
                        Button("It happened") { store.resolve(action, performed: true) }
                        Button("It did not happen") { store.resolve(action, performed: false) }
                    }
                } else {
                    TextField("Your answer", text: $store.reply).textFieldStyle(.roundedBorder)
                        .onSubmit { store.answer(row.id, store.reply); store.reply = "" }
                }
            }
            .padding(12).background(.orange.opacity(0.1), in: .rect(cornerRadius: 8))
        }
    }

    @ViewBuilder private var reportBody: some View {
        let summary = store.report["summary"].string ?? ""
        Text(verbatim: summary).textSelection(.enabled)
        HStack {
            Button(store.speaking ? "Stop" : "Read aloud", systemImage: store.speaking ? "stop.fill" : "speaker.wave.2") {
                store.toggleSpeech(summary)
            }
            Button("Run again", systemImage: "arrow.clockwise") { store.retry(row.id) }
            ShareLink(item: summary)
        }
        .controlSize(.small)
        section("Sources", store.report["sources"].array) { source in
            if let url = source["url"].string.flatMap(URL.init(string:)), url.scheme == "https" || url.scheme == "http" {
                Link(destination: url) { Text(verbatim: "[\(source["label"].text)] \(source["title"].text)") }.help(url.absoluteString)
            }
        }
        section("Not resolved", store.report["unresolved"].array) { Text(verbatim: $0.text) }
        section("Limits", store.report["limitations"].array) { Text(verbatim: $0.text) }
        section("Checks", store.report["checks"].array) { check in
            Text(verbatim: "\(check["status"].text): \(check["id"].text)" + (check["reason"].string.map { ", \($0)" } ?? ""))
        }
        section("Steps", store.report["actions"].array) { action in
            Text(verbatim: "\(action["step"].text). \(action["tool"].text) \(action["args"].text)").lineLimit(3)
                .font(.callout.monospaced()).textSelection(.enabled)
        }
        section("Files", store.report["artifacts"].array) { file in
            Button("Save \(file["purpose"].text)…") {
                store.artifact(file["id"].text, named: file["purpose"].text.replacingOccurrences(of: "/", with: "-") + ".txt")
            }
        }
    }

    @ViewBuilder private func section(_ title: String, _ items: [JSON], @ViewBuilder row: @escaping (JSON) -> some View) -> some View {
        if !items.isEmpty {
            VStack(alignment: .leading, spacing: 4) {
                Text(title).font(.subheadline).foregroundStyle(.secondary)
                ForEach(Array(items.enumerated()), id: \.offset) { row($0.element).font(.callout) }
            }
        }
    }
}
