import AppKit
import SwiftUI

/// Width of the conversation column, so long lines stay readable in a wide window.
private let column: CGFloat = 720

/// One conversation: what you typed or said, what SUAR planned and ran, and what it answered.
struct Chat: View {
    @Bindable var store: Store
    private static let end = "end"
    private static let ideas = [
        "What can you do for me?", "How much free space does this Mac have?",
        "What files are in this folder?", "Play a song on YouTube Music",
    ]

    var body: some View {
        if store.thread.isEmpty && store.head == nil && store.approvals.isEmpty {
            empty
        } else {
            VStack(spacing: 0) {
                transcript
                if store.session["held_transcript"].string != nil { heard }
                Composer(store: store).frame(maxWidth: column).padding(.bottom, 12).padding(.horizontal, 16)
            }
        }
    }

    private var empty: some View {
        VStack(spacing: 18) {
            Spacer()
            Text("What can I help with?").font(.largeTitle.weight(.semibold))
            if store.session["held_transcript"].string != nil { heard }
            Composer(store: store)
            VStack(spacing: 8) {
                ForEach(Self.ideas, id: \.self) { idea in
                    Button { store.draft = idea; store.submit() } label: {
                        Text(idea).font(.callout).padding(.horizontal, 14).padding(.vertical, 7)
                            .contentShape(.capsule).overlay(Capsule().strokeBorder(.quaternary))
                    }
                    .buttonStyle(.plain)
                }
            }
            Spacer()
            Spacer()
        }
        .frame(maxWidth: column).padding(.horizontal, 24).frame(maxWidth: .infinity)
    }

    private var transcript: some View {
        ScrollViewReader { proxy in
            ScrollView {
                VStack(alignment: .leading, spacing: 22) {
                    ForEach(store.thread, id: \.["task_id"]) { TurnView(store: store, turn: $0) }
                    // Approvals from other chats and schedules must not stay out of sight.
                    ForEach(elsewhere) { ApprovalCard(store: store, approval: $0) }
                    Color.clear.frame(height: 1).id(Self.end)
                }
                .frame(maxWidth: column, alignment: .leading)
                .padding(.horizontal, 16).padding(.vertical, 12).frame(maxWidth: .infinity)
            }
            .defaultScrollAnchor(.bottom)
            .onChange(of: store.thread) { proxy.scrollTo(Self.end, anchor: .bottom) }
        }
    }

    private var elsewhere: [Approval] {
        let shown = Set(store.thread.compactMap { $0["task_id"].string })
        return store.approvals.filter { !shown.contains($0.taskID) }
    }

    /// What the microphone heard, held back until you send it.
    private var heard: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("Heard. Correct it if needed, then send.").font(.subheadline)
            TextField("What was heard", text: $store.heard, axis: .vertical).lineLimit(1...4).textFieldStyle(.roundedBorder)
            HStack {
                Button("Discard") { store.discardHeard() }
                Spacer()
                Button("Send") { store.sendHeard() }.buttonStyle(.borderedProminent)
                    .disabled(store.heard.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
        }
        .padding(12).background(.red.opacity(0.08), in: .rect(cornerRadius: 12))
        .frame(maxWidth: column).padding(.horizontal, 16).padding(.bottom, 8)
    }
}

struct TurnView: View {
    @Bindable var store: Store
    let turn: JSON

    private var row: TaskRow { TaskRow(turn) }
    private var steps: [JSON] { turn["steps"].array }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Spacer(minLength: 40)
                Text(verbatim: row.objective).textSelection(.enabled)
                    .padding(.horizontal, 14).padding(.vertical, 9)
                    .background(Color.primary.opacity(0.08), in: .rect(cornerRadius: 18))
            }
            if store.showSteps {
                ForEach(steps, id: \.["step"]) { StepView(store: store, key: "\(row.id)/\($0["step"].text)", step: $0) }
                if let plan = turn["final_plan"].string, turn["reply"].string != nil { PlanText(title: "Answer plan", plan: plan) }
            } else if !steps.isEmpty {
                Text(verbatim: "Used: " + steps.map { $0["tool"].text }.joined(separator: ", "))
                    .font(.caption).foregroundStyle(.secondary)
            }
            ForEach(store.approvals.filter { $0.taskID == row.id }) { ApprovalCard(store: store, approval: $0) }
            if let question = turn["question"].string { asked(question) }
            if let reply = turn["reply"].string {
                answered(reply)
            } else if !row.isFinished && !row.state.hasPrefix("WAITING") {
                working
            }
        }
    }

    private var working: some View {
        HStack(spacing: 8) {
            ProgressView().controlSize(.small)
            Text(verbatim: row.state == "QUEUED" ? "Waiting its turn" : "Planning step \(steps.count + 1)…")
                .font(.callout).foregroundStyle(.secondary)
            if store.showSteps, let last = turn["rejected"].array.last?.string {
                Text(verbatim: "Retrying: \(last)").font(.caption).foregroundStyle(.orange).lineLimit(2)
            }
            Spacer()
            Button("Stop") { store.cancel(row.id) }.controlSize(.small)
        }
    }

    @ViewBuilder private func asked(_ question: String) -> some View {
        let action = question.contains("suar resolve ")
            ? question.components(separatedBy: "suar resolve ").last?.components(separatedBy: " ").first : nil
        VStack(alignment: .leading, spacing: 8) {
            Text(verbatim: action == nil ? question : question.components(separatedBy: ", then run:").first ?? question)
                .textSelection(.enabled)
            if let action {
                HStack {
                    Button("It happened") { store.resolve(action, performed: true) }
                    Button("It did not happen") { store.resolve(action, performed: false) }
                }
            } else {
                Text("Type your answer below.").font(.caption).foregroundStyle(.secondary)
            }
        }
        .padding(10).background(.orange.opacity(0.1), in: .rect(cornerRadius: 12))
    }

    private func answered(_ reply: String) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            if row.state != "SUCCEEDED" { Label(row.label, systemImage: row.symbol).font(.caption).foregroundStyle(row.tint) }
            // Verbatim: a reply may quote a web page, which must not become a disguised link.
            Text(verbatim: reply).textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
            ForEach(turn["sources"].array, id: \.self) { source in
                if let url = source["url"].string.flatMap(URL.init(string:)), url.scheme == "https" || url.scheme == "http" {
                    Link(destination: url) { Text(verbatim: "[\(source["label"].text)] \(source["title"].text)") }
                        .font(.caption).help(url.absoluteString)
                }
            }
            ForEach(turn["unresolved"].array, id: \.self) {
                Text(verbatim: $0.text).font(.caption).foregroundStyle(.orange)
            }
            HStack(spacing: 2) {
                Button(store.speaking ? "Stop reading" : "Read aloud", systemImage: store.speaking ? "stop.fill" : "speaker.wave.2") {
                    store.toggleSpeech(reply)
                }
                .help("Read aloud")
                Button("Copy", systemImage: "doc.on.doc") {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(reply, forType: .string)
                }
                .help("Copy")
                Button("Try again", systemImage: "arrow.clockwise") { store.retry(row.id) }.help("Try again")
                Button("Full report", systemImage: "doc.text.magnifyingglass") { store.selected = row.id }.help("Full report")
                if steps.isEmpty { Text("Nothing was run on your Mac").padding(.leading, 6) }
                Spacer()
            }
            .font(.caption).buttonStyle(IconButton()).foregroundStyle(.secondary)
        }
    }
}

/// The model's reasoning, two lines until it is clicked.
struct PlanText: View {
    let title: String
    let plan: String

    var body: some View {
        Text(verbatim: "\(title): \(plan)").font(.caption).foregroundStyle(.secondary).lineLimit(2)
            .frame(maxWidth: .infinity, alignment: .leading)
    }
}

struct StepView: View {
    let store: Store
    let key: String
    let step: JSON

    private var open: Bool { store.expanded.contains(key) }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Button {
                if open { store.expanded.remove(key) } else { store.expanded.insert(key) }
            } label: {
                VStack(alignment: .leading, spacing: 4) {
                    HStack(alignment: .firstTextBaseline, spacing: 6) {
                        Image(systemName: symbol.0).foregroundStyle(symbol.1)
                        Text(verbatim: "\(step["step"].text). \(step["tool"].text)").font(.callout.monospaced().bold())
                        Text(verbatim: note).font(.caption).foregroundStyle(.secondary)
                        Spacer(minLength: 0)
                        Image(systemName: open ? "chevron.up" : "chevron.down").font(.caption).foregroundStyle(.secondary)
                    }
                    if !open {
                        if let plan = step["plan"].string { PlanText(title: "Plan", plan: plan) }
                        Text(verbatim: step["args"].text).font(.caption.monospaced()).foregroundStyle(.secondary).lineLimit(1)
                    }
                }
                .contentShape(.rect)
            }
            .buttonStyle(.plain)
            .accessibilityHint(open ? "Hide details" : "Show plan, arguments and result")
            if open {
                VStack(alignment: .leading, spacing: 6) {
                    if let plan = step["plan"].string { Text(verbatim: "Plan: \(plan)").foregroundStyle(.secondary) }
                    Text(verbatim: "Arguments: \(step["args"].text)").font(.caption.monospaced())
                    if let result = step["result"].string { Text(verbatim: "Result: \(result)").font(.caption.monospaced()) }
                }
                .font(.caption).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .padding(10).background(.quaternary.opacity(0.35), in: .rect(cornerRadius: 10))
    }

    private var symbol: (String, Color) {
        switch step["state"].string {
        case "SUCCEEDED": ("checkmark.circle.fill", .green)
        case "FAILED": ("xmark.circle.fill", .red)
        case "CANCELLED": ("minus.circle", .secondary)
        case "UNKNOWN": ("questionmark.circle.fill", .orange)
        default: ("circle.dotted", .orange)
        }
    }

    private var note: String {
        var parts = [step["state"].text.lowercased().replacingOccurrences(of: "_", with: " ")]
        if step["approved"] == .bool(true) { parts.append("you approved") }
        if let error = step["error"].string { parts.append(error.lowercased()) }
        return parts.joined(separator: ", ")
    }
}

/// Type or talk: both go into the same chat.
struct Composer: View {
    @Bindable var store: Store
    @FocusState private var focused: Bool

    private var talking: Bool { store.listening || store.openingMicrophone }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            TextField(store.openQuestion == nil ? "Message SUAR" : "Your answer", text: $store.draft, axis: .vertical)
                .lineLimit(1...8).textFieldStyle(.plain).font(.body).focused($focused)
                .onSubmit { store.submit() }
            HStack(spacing: 6) {
                Button("Add folder", systemImage: "plus") { store.adding = true }
                    .buttonStyle(IconButton()).help("Let SUAR use another folder")
                    .popover(isPresented: $store.adding) { AddFolder(store: store) }
                Picker("Folder", selection: $store.scope) {
                    ForEach(store.scopes) { scope in
                        Text(verbatim: scope.title + (scope.canWrite ? ", can edit" : "") + (scope.online ? ", web" : "")).tag(scope.id)
                    }
                }
                .labelsHidden().fixedSize().accessibilityLabel("Folder SUAR may use")
                Picker("Effort", selection: $store.mode) {
                    Text("Quick").tag("instant")
                    Text("Careful").tag("thinking")
                    Text("Research").tag("deep_research")
                }
                .labelsHidden().fixedSize().accessibilityLabel("Effort")
                Spacer(minLength: 0)
                Button(talking ? "Stop listening" : "Talk", systemImage: talking ? "mic.slash.fill" : "mic.fill") {
                    if talking { store.stopListening() } else { store.startListening() }
                }
                .buttonStyle(IconButton()).foregroundStyle(talking ? .red : .primary)
                .help(talking ? "Turn the microphone off" : "Turn the microphone on until you turn it off")
                Button { store.submit() } label: {
                    Image(systemName: "arrow.up").font(.system(size: 15, weight: .bold))
                        .foregroundStyle(Color(nsColor: .windowBackgroundColor))
                        .frame(width: 30, height: 30).background(Color.primary.opacity(blank ? 0.25 : 1), in: .circle)
                        .contentShape(.circle)
                }
                .buttonStyle(.plain).disabled(blank).accessibilityLabel("Send")
            }
            .controlSize(.small)
        }
        .padding(12)
        .background(Color.primary.opacity(0.06), in: .rect(cornerRadius: 22))
        .overlay(RoundedRectangle(cornerRadius: 22).stroke(.quaternary))
        .onAppear { focused = true }
        .onChange(of: store.focusRequest) { focused = true }
    }

    private var blank: Bool { store.draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
}
